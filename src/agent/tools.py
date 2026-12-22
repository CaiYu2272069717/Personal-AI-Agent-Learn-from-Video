"""Agent 工具注册表

所有 Agent 可调用的工具定义与实现。
"""

import asyncio
import json
import locale
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Callable
from dataclasses import dataclass

from ..config import (
    get_config,
    WORKDIR,
    BASE_DIR,
    get_agent_workdir,
    resolve_agent_path,
    resolve_existing_agent_path,
)
from .snapshots import capture_project_state, record_file_before, record_project_changes

logger = logging.getLogger(__name__)


def _decode_process_output(raw) -> str:
    """解码子进程输出。

    Windows 本地编码是 GBK，而子进程（特别是继承了 PYTHONIOENCODING=utf-8 的
    python）往往输出 UTF-8。若交由 subprocess 的 text=True 按本地编码解码，非法字节
    会在读取线程里抛 UnicodeDecodeError，而 stdout 静默变成 None：模型只能看到一个
    “成功但无输出”的结果，于是反复换写法重试。这里统一取字节自行解码。
    """
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    for encoding in ("utf-8", locale.getpreferredencoding(False) or "utf-8"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _kill_process_tree(process: subprocess.Popen) -> None:
    """杀掉 shell 及其全部子进程。

    Windows 下 subprocess.run(timeout=...) 只杀 cmd.exe，不杀它拉起的 python/node
    等子进程；子进程握着 stdout/stderr 管道，导致后续 communicate() 永久阻塞。
    taskkill /T 按进程树终止，POSIX 用 killpg。
    """
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            timeout=10,
        )
    else:
        try:
            import signal
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()


def infer_explicit_tool_name(user_message: str) -> Optional[str]:
    """从用户明确的动作词推断首轮工具。

    只处理高置信度、直接指向单一工具的请求；普通问题返回 None，
    继续交给模型自主选择，避免把路由器变成僵化的关键词分类器。
    """
    text = (user_message or "").strip().lower()
    if not text:
        return None

    # 高危/写入动作优先，避免被“读取/查看”类词覆盖。
    if any(word in text for word in ("写入", "写文件", "创建文件", "新建文件")):
        return "write_file"
    if any(word in text for word in ("编辑文件", "修改文件", "替换文件内容")):
        return "edit_file"
    if any(word in text for word in ("执行命令", "运行命令", "执行 python", "运行 python", "shell 命令")):
        return "run_command"

    # 明确的图片识别/沙箱请求。
    if any(word in text for word in ("ocr", "识别图片", "图片中的文字", "图片文字")) or (
        "识别" in text and any(ext in text for ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"))
    ):
        return "ocr_image"
    if any(word in text for word in ("python 沙箱", "受限 python", "沙箱中", "用沙箱计算", "沙箱计算")):
        return "run_python_sandbox"

    # 知识库操作必须优先于通用联网搜索。
    if any(word in text for word in ("知识库条目", "知识库中搜索", "搜索知识库", "检索知识库", "知识库内容")):
        if any(word in text for word in ("读取", "获取", "完整内容")) or ("条目" in text and any(char.isdigit() for char in text)):
            return "get_item"
        return "search_knowledge"

    # 指定本地文件/目录工具。
    if (
        any(word in text for word in ("列出目录", "列出文件夹", "目录内容", "文件夹内容"))
        or ("列出" in text and "目录" in text)
    ):
        return "list_dir"
    if (
        any(word in text for word in ("读取文件", "查看文件", "打开文件"))
        or (any(word in text for word in ("读取", "查看", "打开")) and any(ext in text for ext in (".md", ".txt", ".json", ".py", ".html", ".css", ".js")))
    ):
        return "read_file"
    if (
        "glob" in text
        or (any(word in text for word in ("找出", "搜索所有")) and any(word in text for word in ("文件", "markdown", ".md", "*.")))
    ):
        return "glob_files"

    # URL 抓取优先于通用搜索；否则明确的“搜索官网”请求路由 web_search。
    has_url = "http://" in text or "https://" in text
    if has_url and any(word in text for word in ("抓取", "网页正文", "概括网页", "读取网页", "打开网页")):
        return "web_fetch"
    if any(word in text for word in ("联网搜索", "网络搜索", "网上搜索", "实时搜索")) or (
        "搜索" in text and any(word in text for word in ("官网", "官方网站", "官方站点"))
    ):
        return "web_search"

    return None


def infer_explicit_tool_call(user_message: str) -> Optional[tuple[str, Dict[str, Any]]]:
    """解析可确定参数的显式工具请求。

    这是模型 tool_choice 的确定性兜底：仅当用户已经给出足够参数时返回，
    不猜测缺失参数，也不执行开放式任务。
    """
    text = (user_message or "").strip()
    tool_name = infer_explicit_tool_name(text)
    if not tool_name:
        return None

    lower = text.lower()
    path_match = re.search(
        r"(?:[a-zA-Z]:[\\/][^\s，。；;]+|(?:workspace|temp|output|library|prompts|static|templates|src|docs)[\\/][^\s，。；;]+)",
        text,
    )
    url_match = re.search(r"https?://[^\s，。；;]+", text)

    if tool_name == "web_search":
        query = re.sub(r"^(?:请)?(?:联网|网络|网上|实时)?搜索\s*", "", text, flags=re.IGNORECASE)
        query = re.sub(r"并(?:给出|注明|保留).*$", "", query).strip(" ，。")
        return tool_name, {"query": query or text}
    if tool_name == "web_fetch" and url_match:
        return tool_name, {"url": url_match.group(0)}
    if tool_name == "search_knowledge":
        query = re.sub(r"^.*?(?:搜索|检索)", "", text).replace("知识库中", "").replace("知识库", "")
        query = re.sub(r"[，,].*$", "", query).strip(" ，。")
        return tool_name, {"query": query or text}
    if tool_name == "get_item":
        item_match = re.search(r"条目\s*(?:id\s*[:：#]?\s*)?(\d+)", lower, re.IGNORECASE)
        if item_match:
            return tool_name, {"item_id": int(item_match.group(1))}
    if tool_name == "list_dir":
        dir_match = re.search(r"列出\s+([^\s，。；;]+)\s*目录", text)
        if dir_match:
            return tool_name, {"path": dir_match.group(1)}
        if path_match:
            return tool_name, {"path": path_match.group(0).rstrip("。")}
    if tool_name == "read_file" and path_match:
        return tool_name, {"path": path_match.group(0).rstrip("。")}
    if tool_name == "glob_files":
        root = "workspace" if "workspace" in lower else "."
        pattern = "*.md" if ("markdown" in lower or "md 文件" in lower) else "*"
        return tool_name, {"path": root, "pattern": pattern}
    if tool_name == "run_python_sandbox":
        range_match = re.search(r"(\d+)\s*到\s*(\d+).*?和", text)
        if range_match:
            start, end = map(int, range_match.groups())
            return tool_name, {"code": f"print(sum(range({start}, {end + 1})))"}
    if tool_name == "write_file" and path_match:
        content_match = re.search(r"把\s+(.+?)\s+写入", text)
        if content_match:
            return tool_name, {"path": path_match.group(0).rstrip("。"), "content": content_match.group(1).strip()}
    if tool_name == "run_command":
        command = re.sub(r"^(?:请)?(?:执行|运行)命令\s*", "", text).strip(" 。")
        if command:
            return tool_name, {"command": command}
    if tool_name == "ocr_image" and path_match:
        return tool_name, {"path_or_url": path_match.group(0).rstrip("。")}
    return None


@dataclass
class ToolDef:
    """工具定义"""
    name: str
    description: str
    parameters: Dict[str, Any]  # JSON Schema
    risk_level: str = "safe"  # safe / low / medium / high
    handler: Optional[Callable] = None


class ToolRegistry:
    """工具注册表（本地工具 + MCP 远程工具 + Skill 工具）"""

    def __init__(self):
        self._tools: Dict[str, ToolDef] = {}
        self._mcp_manager = None  # MCPManager 实例
        self._skill_manager = None  # SkillManager 实例
        self._mcp_tool_defs: List[Dict[str, Any]] = []
        self._skill_tool_defs: List[Dict[str, Any]] = []
        self._todos_by_conv: Dict[int, List[Dict[str, str]]] = {}
        self._subagent_runner: Optional[Callable] = None
        self._register_builtin_tools()

    def set_subagent_runner(self, runner: Callable):
        """注入子智能体执行器（由 AgentCore 提供）"""
        self._subagent_runner = runner

    def get_todos(self, conversation_id: int) -> List[Dict[str, str]]:
        return list(self._todos_by_conv.get(conversation_id, []))

    def list_readonly_tools(self) -> List[Dict[str, Any]]:
        """返回仅含只读/安全工具的 schema 列表（供子智能体无阻塞并行调研使用）"""
        readonly_names = {
            "search_knowledge", "get_item", "web_search", "web_fetch",
            "read_file", "list_dir", "glob_files", "run_python_sandbox", "ocr_image",
        }
        result = []
        for name, tool in self._tools.items():
            if name in readonly_names:
                result.append({
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                })
        return result

    def set_mcp_manager(self, mcp_manager):
        """注入 MCP 管理器并注册远程工具定义"""
        from .mcp_client import MCPManager
        self._mcp_manager = mcp_manager
        # 将 MCP 工具转为 function calling 格式
        self._mcp_tool_defs = []
        for tool in mcp_manager.get_all_tools():
            self._mcp_tool_defs.append({
                "type": "function",
                "function": {
                    "name": tool.full_name,
                    "description": f"[MCP:{tool.server_name}] {tool.description}",
                    "parameters": tool.input_schema,
                }
            })
        logger.info(f"已注册 {len(self._mcp_tool_defs)} 个 MCP 工具")

    def set_skill_manager(self, skill_manager):
        """注入 Skill 管理器并注册 Skill 工具定义"""
        from .skill_loader import SkillManager
        self._skill_manager = skill_manager
        self._skill_tool_defs = skill_manager.get_all_tool_defs()
        logger.info(f"已注册 {len(self._skill_tool_defs)} 个 Skill 工具")

    def register(self, tool_def: ToolDef):
        """注册工具"""
        self._tools[tool_def.name] = tool_def

    def get_tool(self, name: str) -> Optional[ToolDef]:
        """获取工具定义（本地工具）"""
        return self._tools.get(name)

    def list_tools(self) -> List[Dict[str, Any]]:
        """列出所有工具（本地 + MCP + Skill，用于 function calling schema）"""
        result = []
        # 本地工具
        for tool in self._tools.values():
            result.append({
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
            })
        # MCP 工具
        result.extend(self._mcp_tool_defs)
        # Skill 工具
        result.extend(self._skill_tool_defs)
        return result

    def is_mcp_tool(self, name: str) -> bool:
        return name.startswith("mcp__")

    def is_skill_tool(self, name: str) -> bool:
        return name.startswith("skill__")

    async def execute(
        self,
        name: str,
        arguments: Dict[str, Any],
        conversation_id: int = 0,
        user_message_id: int = 0,
    ) -> str:
        """执行工具（自动路由到本地/MCP/Skill）"""
        # MCP 远程工具
        if self.is_mcp_tool(name):
            if not self._mcp_manager:
                return json.dumps({"error": "MCP 管理器未初始化"}, ensure_ascii=False)
            return await self._mcp_manager.call_tool(name, arguments)

        # Skill 工具
        if self.is_skill_tool(name):
            if not self._skill_manager:
                return json.dumps({"error": "Skill 管理器未初始化"}, ensure_ascii=False)
            return await self._skill_manager.call_tool(name, arguments)

        # 本地工具
        tool = self._tools.get(name)
        if not tool:
            return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)
        if not tool.handler:
            return json.dumps({"error": f"工具 {name} 无处理函数"}, ensure_ascii=False)

        arguments, arg_error = self._normalise_arguments(tool, arguments)
        if arg_error:
            return arg_error

        try:
            # 精确记录文件工具；shell 命令通过项目前后状态差异捕获未知改动。
            # 快照路径需与工具实际写入路径一致（相对路径以 Agent 工作目录解析），
            # 否则回退时找不到真正被改动的文件。
            if name in {"write_file", "edit_file"} and arguments.get("path"):
                await record_file_before(
                    conversation_id, user_message_id, resolve_agent_path(arguments["path"])
                )
            command_state = None
            if name == "run_command" and conversation_id and user_message_id:
                command_state = await capture_project_state()
            if name == "update_todos":
                result = await tool.handler(**arguments, _conversation_id=conversation_id)
            else:
                result = await tool.handler(**arguments)
            if command_state is not None:
                await record_project_changes(
                    conversation_id, user_message_id, command_state
                )
            if isinstance(result, str):
                return result
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as e:
            return json.dumps(
                {"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False
            )

    @staticmethod
    def _normalise_arguments(tool: ToolDef, arguments: Dict[str, Any]):
        """校验并清理模型传来的参数。

        模型经常多传一个自造字段或漏传必填项。直接 handler(**arguments) 会抛出
        模糊的 TypeError，模型看不出该怎么改，往往就卡在同一个错误上反复重试。
        这里丢弃多余参数，并在缺少必填项时直接告知完整参数名单。
        """
        if not isinstance(arguments, dict):
            return {}, json.dumps(
                {"error": f"工具 {tool.name} 的参数必须是 JSON 对象"}, ensure_ascii=False
            )
        schema = tool.parameters if isinstance(tool.parameters, dict) else {}
        properties = schema.get("properties")
        if not isinstance(properties, dict) or not properties:
            return arguments, ""

        cleaned = {key: value for key, value in arguments.items() if key in properties}
        missing = [
            key for key in (schema.get("required") or [])
            if key not in cleaned or cleaned[key] is None
        ]
        if missing:
            return cleaned, json.dumps({
                "error": (
                    f"调用 {tool.name} 缺少必填参数: {', '.join(missing)}"
                ),
                "expected_parameters": sorted(properties),
            }, ensure_ascii=False)
        return cleaned, ""

    def _register_builtin_tools(self):
        """注册内置工具"""

        # --- search_knowledge ---
        self.register(ToolDef(
            name="search_knowledge",
            description="检索知识库（向量+关键词混合搜索）",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词或问题"},
                    "top_k": {"type": "integer", "description": "返回结果数量", "default": 5},
                },
                "required": ["query"],
            },
            risk_level="safe",
            handler=self._tool_search_knowledge,
        ))

        # --- get_item ---
        self.register(ToolDef(
            name="get_item",
            description="获取知识库中某条目的完整内容",
            parameters={
                "type": "object",
                "properties": {
                    "item_id": {"type": "integer", "description": "条目 ID"},
                },
                "required": ["item_id"],
            },
            risk_level="safe",
            handler=self._tool_get_item,
        ))

        # --- run_pipeline ---
        self.register(ToolDef(
            name="run_pipeline",
            description="调用系统流水线处理一条新链接（下载/转录/总结）",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "视频/文章链接"},
                    "template": {"type": "string", "description": "总结模板", "default": "knowledge"},
                },
                "required": ["url"],
            },
            risk_level="safe",
            handler=self._tool_run_pipeline,
        ))

        # --- web_search ---
        self.register(ToolDef(
            name="web_search",
            description='联网搜索引擎查询（类似 Google/Bing 搜索）。当用户要求「搜索」、「查找」、「查一下」网络信息，或需要实时网络数据、最新资讯时，必须使用此工具。返回结果列表（每条含标题、URL、摘要）。本环境的搜索能力由此工具提供，没有其他内置搜索。',
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                },
                "required": ["query"],
            },
            risk_level="safe",
            handler=self._tool_web_search,
        ))

        # --- search (别名，兼容 GLM 等模型的内置 search 工具) ---
        self.register(ToolDef(
            name="search",
            description='联网搜索（web_search 别名）。搜索实时网络信息。',
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                },
                "required": ["query"],
            },
            risk_level="safe",
            handler=self._tool_web_search,
        ))

        # --- web_fetch ---
        self.register(ToolDef(
            name="web_fetch",
            description="抓取网页正文转 Markdown",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "网页 URL"},
                },
                "required": ["url"],
            },
            risk_level="safe",
            handler=self._tool_web_fetch,
        ))

        # --- read_file ---
        self.register(ToolDef(
            name="read_file",
            description="读取本地文件内容",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                },
                "required": ["path"],
            },
            risk_level="low",
            handler=self._tool_read_file,
        ))

        # --- list_dir ---
        self.register(ToolDef(
            name="list_dir",
            description="列出目录内容",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径"},
                },
                "required": ["path"],
            },
            risk_level="low",
            handler=self._tool_list_dir,
        ))

        # --- glob_files ---
        self.register(ToolDef(
            name="glob_files",
            description="按模式搜索文件",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "glob 模式，如 *.py"},
                    "path": {"type": "string", "description": "搜索根目录", "default": "."},
                },
                "required": ["pattern"],
            },
            risk_level="low",
            handler=self._tool_glob_files,
        ))

        # --- write_file ---
        self.register(ToolDef(
            name="write_file",
            description="写入/创建文件",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "content": {"type": "string", "description": "文件内容"},
                },
                "required": ["path", "content"],
            },
            risk_level="medium",
            handler=self._tool_write_file,
        ))

        # --- edit_file ---
        self.register(ToolDef(
            name="edit_file",
            description="精确替换文件中的内容片段",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "old_text": {"type": "string", "description": "要替换的原文"},
                    "new_text": {"type": "string", "description": "替换后的新文"},
                },
                "required": ["path", "old_text", "new_text"],
            },
            risk_level="medium",
            handler=self._tool_edit_file,
        ))

        # --- run_command ---
        self.register(ToolDef(
            name="run_command",
            description=(
                "执行 shell 命令（当前系统上的默认 shell）。必须是单行命令；"
                "多步骤请用 && 连接，或先用 write_file 写成脚本再执行。"
                "Windows 上 shell 是 cmd.exe，不支持多行命令串。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的单行命令，不可包含换行",
                    },
                    "timeout": {"type": "integer", "description": "超时秒数", "default": 60},
                },
                "required": ["command"],
            },
            risk_level="high",
            handler=self._tool_run_command,
        ))

        # --- run_python_sandbox ---
        self.register(ToolDef(
            name="run_python_sandbox",
            description="在受限沙箱中执行 Python 代码，适合计算、文本与 JSON 数据处理；禁止文件、网络、进程和动态导入",
            parameters={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "要执行的 Python 代码"},
                    "timeout": {"type": "integer", "description": "超时秒数（1-15）", "default": 8},
                },
                "required": ["code"],
            },
            risk_level="low",
            handler=self._tool_run_python_sandbox,
        ))

        # --- ocr_image ---
        self.register(ToolDef(
            name="ocr_image",
            description="识别图片中的文字（当 LLM 不支持视觉时使用）",
            parameters={
                "type": "object",
                "properties": {
                    "path_or_url": {"type": "string", "description": "图片本地路径或 URL"},
                },
                "required": ["path_or_url"],
            },
            risk_level="safe",
            handler=self._tool_ocr_image,
        ))

        # --- add_mcp_server ---
        self.register(ToolDef(
            name="add_mcp_server",
            description="向 mcp_config.json 注册 MCP 服务器并立即热连接，无需重启",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "服务器名"},
                    "command": {"type": "string", "description": "启动命令"},
                    "args": {"type": "array", "items": {"type": "string"}, "description": "参数列表"},
                    "env": {"type": "object", "description": "环境变量（可选）"},
                },
                "required": ["name", "command", "args"],
            },
            risk_level="medium",
            handler=self._tool_add_mcp_server,
        ))

        # --- update_todos ---
        self.register(ToolDef(
            name="update_todos",
            description="维护当前复杂多步任务的执行清单（实时展示进度给用户）。每项含 id、content 和 status（pending/in_progress/completed）。",
            parameters={
                "type": "object",
                "properties": {
                    "todos": {
                        "type": "array",
                        "description": "完整的任务步骤列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "content": {"type": "string"},
                                "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                            },
                            "required": ["content", "status"],
                        },
                    },
                },
                "required": ["todos"],
            },
            risk_level="safe",
            handler=self._tool_update_todos,
        ))

        # --- spawn_subagent ---
        self.register(ToolDef(
            name="spawn_subagent",
            description="派发独立子智能体并行执行只读调研/检索/代码阅读任务，返回结构化摘要。可传 agent_id 调用用户自定义的子智能体，或留空使用内置通用调研子智能体（可在同一轮并发派发多个）。",
            parameters={
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "清晰、自包含的子任务说明"},
                    "agent_id": {"type": "string", "description": "可选：调用指定 ID 的自定义子智能体（留空使用内置通用调研子智能体）", "default": ""},
                    "role": {"type": "string", "description": "子智能体角色定位，如 知识库调研员 / 代码分析员", "default": "调研子智能体"},
                    "max_rounds": {"type": "integer", "description": "最大工具调用轮数（1-20）", "default": 8},
                },
                "required": ["task"],
            },
            risk_level="safe",
            handler=self._tool_spawn_subagent,
        ))

    # === 工具实现 ===

    async def _tool_search_knowledge(self, query: str, top_k: int = 5) -> str:
        from ..knowledge.db import KnowledgeDB
        from ..knowledge.embeddings import EmbeddingClient

        results = []

        # FTS5 检索
        kb = KnowledgeDB()
        fts_results = await kb.search_fts(query, limit=top_k)
        for item in fts_results:
            results.append({
                "id": item['id'], "title": item['title'],
                "source": item['source'], "snippet": (item.get('summary_md') or '')[:200],
                "method": "keyword",
            })

        # 向量检索（如果配置了 embedding）
        try:
            emb = EmbeddingClient()
            vec_results = await emb.search_similar(query, top_k=top_k)
            for vr in vec_results:
                # 去重
                if not any(r['id'] == vr['item_id'] for r in results):
                    results.append({
                        "id": vr['item_id'], "title": vr['title'],
                        "snippet": vr['text'][:200],
                        "score": round(vr['score'], 3),
                        "method": "semantic",
                    })
        except Exception:
            pass  # 嵌入未配置时退化为仅关键词

        return json.dumps(results[:top_k], ensure_ascii=False)

    async def _tool_get_item(self, item_id: int) -> str:
        from ..knowledge.db import KnowledgeDB
        kb = KnowledgeDB()
        item = await kb.get_item(item_id)
        if not item:
            return json.dumps({"error": "条目不存在"}, ensure_ascii=False)
        return json.dumps(item, ensure_ascii=False, default=str)

    async def _tool_run_pipeline(self, url: str, template: str = "knowledge") -> str:
        from ..pipeline import get_pipeline
        pipeline = get_pipeline()
        task_id = await pipeline.submit(input_text=url, template=template)
        return json.dumps({"status": "submitted", "task_id": task_id}, ensure_ascii=False)

    async def _tool_web_search(self, query: str) -> str:
        from .web_tools import web_search
        return await web_search(query)

    async def _tool_web_fetch(self, url: str) -> str:
        from .web_tools import web_fetch
        return await web_fetch(url)

    async def _tool_read_file(self, path: str) -> str:
        p = resolve_existing_agent_path(path)
        if not p.exists():
            return json.dumps({"error": f"文件不存在: {path}"}, ensure_ascii=False)
        try:
            content = p.read_text(encoding='utf-8')
            if len(content) > 10000:
                content = content[:10000] + "\n... (截断，文件过长)"
            return content
        except UnicodeDecodeError:
            return json.dumps({"error": "非文本文件，无法读取"}, ensure_ascii=False)

    async def _tool_list_dir(self, path: str) -> str:
        p = resolve_existing_agent_path(path)
        if not p.exists() or not p.is_dir():
            return json.dumps({"error": f"目录不存在: {path}"}, ensure_ascii=False)
        items = []
        for item in sorted(p.iterdir()):
            items.append({
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": item.stat().st_size if item.is_file() else 0,
            })
        return json.dumps(items[:100], ensure_ascii=False)

    async def _tool_glob_files(self, pattern: str, path: str = ".") -> str:
        p = resolve_existing_agent_path(path)
        if not p.exists():
            return json.dumps({"error": f"路径不存在: {path}"}, ensure_ascii=False)
        # 模型常传 "src/agent/**/*.py" 这类带目录的模式。rglob 会把整个模式当成
        # 相对每个子目录再匹配一次，结果往往为空；带分隔符时改用 glob 直接匹配。
        normalised = pattern.replace("\\", "/").lstrip("/")
        matcher = p.glob if "/" in normalised else p.rglob
        try:
            files = [str(f) for f in matcher(normalised)][:50]
        except (ValueError, OSError) as exc:
            return json.dumps({"error": f"无效的匹配模式 {pattern}: {exc}"}, ensure_ascii=False)
        if not files and "/" in normalised:
            # 比如 "**/agent/*.py" 在错误根目录下会空，退一步只用最后一段文件名模式递归。
            tail = normalised.rsplit("/", 1)[-1]
            if tail and tail != normalised:
                files = [str(f) for f in p.rglob(tail)][:50]
        return json.dumps(files, ensure_ascii=False)

    async def _tool_write_file(self, path: str, content: str) -> str:
        p = resolve_agent_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
        return json.dumps({"status": "ok", "path": str(p), "size": len(content)}, ensure_ascii=False)

    async def _tool_edit_file(self, path: str, old_text: str, new_text: str) -> str:
        # edit_file 不会新建文件，回退到项目根不会写出意外路径。
        p = resolve_existing_agent_path(path)
        if not p.exists():
            return json.dumps({"error": f"文件不存在: {path}"}, ensure_ascii=False)
        content = p.read_text(encoding='utf-8')
        if old_text not in content:
            return json.dumps({"error": "未找到要替换的内容"}, ensure_ascii=False)
        new_content = content.replace(old_text, new_text, 1)
        p.write_text(new_content, encoding='utf-8')
        return json.dumps({"status": "ok", "path": str(p)}, ensure_ascii=False)

    async def _tool_run_command(self, command: str, timeout: int = 60) -> str:
        if os.name == "nt" and "\n" in (command or "").strip():
            # cmd.exe 按行解析，多行命串只会执行第一行，剩下的静默丢弃，返回的是
            # returncode=0 加空输出。与其让模型反复猜，不如直接给出可执行的替代方案。
            return json.dumps({
                "error": (
                    "Windows 下 run_command 不支持多行命令（cmd.exe 只会执行第一行）。"
                    "请改用以下任一方式：1) 单行命令，多条用 && 连接；"
                    "2) 先用 write_file 写成 .py/.ps1/.bat 脚本，再执行该脚本；"
                    "3) 纯计算或数据处理改用 run_python_sandbox。"
                ),
            }, ensure_ascii=False)
        process = None
        try:
            popen_kwargs = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "cwd": str(get_agent_workdir()),
                "shell": True,
            }
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True
            process = subprocess.Popen(command, **popen_kwargs)
            stdout, stderr = await asyncio.to_thread(process.communicate, timeout=timeout)
            output = _decode_process_output(stdout)[-3000:]
            error = _decode_process_output(stderr)[-1000:]
            return json.dumps({
                "returncode": process.returncode,
                "stdout": output,
                "stderr": error,
                **(
                    {"note": "命令正常退出但无任何输出；如需结果请确认命令确实会打印到 stdout"}
                    if not output and not error else {}
                ),
            }, ensure_ascii=False)
        except subprocess.TimeoutExpired:
            _kill_process_tree(process)
            # 杀掉进程树后管道会被释放，再读一次已产生的输出；读不到就放弃。
            try:
                stdout, stderr = await asyncio.wait_for(
                    asyncio.to_thread(process.communicate), timeout=10
                )
            except Exception:
                stdout, stderr = b"", b""
            return json.dumps({
                "error": f"命令超时（{timeout}s），已终止整个进程树",
                "returncode": process.returncode,
                "stdout": _decode_process_output(stdout)[-3000:],
                "stderr": _decode_process_output(stderr)[-1000:],
            }, ensure_ascii=False)
        except Exception as e:
            if process is not None:
                _kill_process_tree(process)
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    async def _tool_run_python_sandbox(self, code: str, timeout: int = 8) -> str:
        """在独立解释器中运行经过 AST 校验的 Python 代码。"""
        timeout = max(1, min(int(timeout), 15))
        runner = Path(__file__).with_name("sandbox_runner.py")
        env = {
            key: value for key, value in os.environ.items()
            if not any(secret in key.upper() for secret in ("KEY", "TOKEN", "PASSWORD", "SECRET"))
        }
        env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        try:
            with tempfile.TemporaryDirectory(prefix="lfv-sandbox-") as temp_dir:
                result = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-X", "utf8", "-I", "-S", str(runner)],
                    input=code,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    cwd=temp_dir,
                    env=env,
                )
            return json.dumps({
                "returncode": result.returncode,
                "stdout": (result.stdout or "")[-6000:],
                "stderr": (result.stderr or "")[-2000:],
                "sandbox": "restricted-python",
            }, ensure_ascii=False)
        except subprocess.TimeoutExpired:
            return json.dumps({"error": f"沙箱执行超时（{timeout}s）"}, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    async def _tool_ocr_image(self, path_or_url: str) -> str:
        from ..ocr import ocr_image
        text = await ocr_image(path_or_url)
        return text

    async def _tool_add_mcp_server(self, name: str, command: str, args: list, env: dict = None) -> str:
        """注册 MCP 服务器到配置文件并热连接。"""
        from ..config import BASE_DIR
        config_path = BASE_DIR / "mcp_config.json"
        server_conf = {"command": command, "args": args, "transport": "stdio", "env": env or {}}

        # 写入配置文件（保留已有服务器）
        try:
            if config_path.exists():
                with open(config_path, "r", encoding="utf-8") as f:
                    config_data = json.load(f)
            else:
                config_data = {"mcpServers": {}}
            config_data.setdefault("mcpServers", {})[name] = server_conf
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(config_data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            return json.dumps({"error": f"写入 mcp_config.json 失败: {e}"}, ensure_ascii=False)

        # 热连接
        if not self._mcp_manager:
            return json.dumps({"error": "MCP 管理器未初始化，请重启应用后重试"}, ensure_ascii=False)
        try:
            success = await self._mcp_manager.connect_server(name, server_conf)
        except Exception as e:
            return json.dumps({"error": f"连接 MCP 服务器失败: {e}"}, ensure_ascii=False)
        if not success:
            return json.dumps({"error": f"MCP 服务器 {name} 连接失败，请检查命令和参数"}, ensure_ascii=False)

        # 刷新工具注册表
        self.set_mcp_manager(self._mcp_manager)
        tools = [t.name for t in self._mcp_manager.get_all_tools() if t.server_name == name]
        return json.dumps({
            "status": "ok",
            "server": name,
            "tools": tools,
            "message": f"MCP 服务器 {name} 已连接，发现 {len(tools)} 个工具",
        }, ensure_ascii=False)

    async def _tool_update_todos(self, todos: list, _conversation_id: int = 0) -> str:
        valid_statuses = {"pending", "in_progress", "completed"}
        normalized = []
        for i, item in enumerate(todos or []):
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            status = str(item.get("status") or "pending").strip().lower()
            if status not in valid_statuses:
                status = "pending"
            normalized.append({
                "id": str(item.get("id") or f"t{i+1}"),
                "content": content,
                "status": status,
            })
        self._todos_by_conv[_conversation_id] = normalized
        done_cnt = sum(1 for t in normalized if t["status"] == "completed")
        return json.dumps({
            "status": "ok",
            "todos": normalized,
            "summary": f"已更新任务清单：已完成 {done_cnt}/{len(normalized)} 项",
        }, ensure_ascii=False)

    async def _tool_spawn_subagent(self, task: str, role: str = "调研子智能体", max_rounds: int = 15, agent_id: str = "") -> str:
        if not self._subagent_runner:
            return json.dumps({"error": "子智能体执行器未初始化"}, ensure_ascii=False)
        rounds = max(1, min(int(max_rounds or 15), 50))
        return await self._subagent_runner(task=task, role=role or "调研子智能体", max_rounds=rounds, agent_id=(agent_id or "").strip())
