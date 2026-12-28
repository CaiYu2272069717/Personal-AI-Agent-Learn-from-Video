"""Agent 核心：tool-call 循环 + 权限确认 + SSE 流式输出"""

import json
import re
import time
import asyncio
from typing import AsyncGenerator, Optional, List, Dict, Any
from dataclasses import dataclass, field

from openai import AsyncOpenAI

from ..config import get_config, get_agent_workdir, BASE_DIR
from ..llm_client import (
    stream_llm_chat,
    complete_llm_chat,
    normalize_api_type,
    normalize_base_url,
    normalize_custom_headers,
)
from .tools import ToolRegistry, infer_explicit_tool_call, infer_explicit_tool_name
from .permissions import PermissionManager
from .memory import load_memory
from ..database import Database
from .skill_loader import SkillManager


# 默认上下文窗口保留 token 上限（可在前端滑块或设置中动态调整）。
MAX_CONTEXT_TOKENS = 64000
# 触发 LLM 自动上下文压缩（Compaction）的比例阈值
COMPACT_TRIGGER_RATIO = 0.78
COMPACT_TRIGGER_TOKENS = int(MAX_CONTEXT_TOKENS * COMPACT_TRIGGER_RATIO)

_VISION_MODEL_RE = re.compile(
    r"(vl|vision|gpt-4o|gpt-4\.1|gpt-5|gpt-6|claude-3|claude-4|gemini|kimi|qwen3|glm-4v|glm-5|minimax-m)",
    re.IGNORECASE,
)
_IMAGE_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _model_supports_vision(model_name: str, explicit_flag: bool = False) -> bool:
    return bool(explicit_flag or _VISION_MODEL_RE.search(model_name or ""))


def _extract_referenced_images(text: str) -> list[tuple[str, Any]]:
    """提取用户消息中引用的工作区图片（@path.png），返回 [(rel_path, Path), ...]（最多 4 张）。"""
    if not text or "@" not in text:
        return []
    workdir = get_agent_workdir()
    refs = re.findall(r"@([^\s@]+?\.(?:png|jpe?g|webp|gif))(?=\s|$|[，。；;,])", text, flags=re.IGNORECASE)
    if not refs:
        return []
    found = []
    seen = set()
    for rel in refs:
        if rel in seen or len(found) >= 4:
            continue
        seen.add(rel)
        candidate = (workdir / rel).resolve(strict=False)
        try:
            candidate.relative_to(workdir)
        except ValueError:
            continue
        if candidate.is_file():
            found.append((rel, candidate))
    return found


def _build_user_message_content(text: str, config) -> Any:
    """检测用户消息中引用的工作区图片（@path.png），视觉模型自动以 image_url 多模态块传入。"""
    import base64

    if not text or "@" not in text:
        return text
    if getattr(config, "provider_id", ""):
        can_vision = bool(getattr(config, "supports_vision", False))
    else:
        can_vision = _model_supports_vision(getattr(config, "model", ""), getattr(config, "supports_vision", False))
    if not can_vision:
        return text

    found = _extract_referenced_images(text)
    if not found:
        return text

    image_parts = []
    for _, candidate in found:
        try:
            raw = candidate.read_bytes()
        except OSError:
            continue
        if len(raw) > 6 * 1024 * 1024:
            continue
        mime = _IMAGE_EXT_MIME.get(candidate.suffix.lower(), "image/png")
        b64 = base64.b64encode(raw).decode("ascii")
        image_parts.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}"},
        })

    if not image_parts:
        return text
    return [{"type": "text", "text": text}] + image_parts


async def _enrich_images_with_ocr(text: str) -> tuple[str, int]:
    """非视觉模型兜底：调用已配置的 OCR 视觉模型提取/描述引用图片内容，合并到提示词后发给 Agent LLM。"""
    found = _extract_referenced_images(text)
    if not found:
        return text, 0

    from ..ocr import ocr_image

    descriptions = []
    for rel, candidate in found:
        try:
            desc = (await ocr_image(str(candidate)) or "").strip()
        except Exception:
            desc = ""
        if not desc:
            continue
        if desc.startswith("{") and '"error"' in desc:
            continue
        descriptions.append(f"- 图片 `@{rel}` 内容解析：\n{desc}")

    if not descriptions:
        return text, 0
    merged = (
        f"{text}\n\n"
        "[系统提示：当前主模型不支持原生图片输入，已自动调用 OCR 视觉模型解析上述图片内容，请结合以下解析结果回答用户]\n"
        + "\n\n".join(descriptions)
    )
    return merged, len(descriptions)


def _strip_vision_images(messages: list) -> list:
    """把多模态消息降级为纯文本（当模型或代理不支持 image_url 时自动回退）。"""
    cleaned = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            texts = [part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"]
            new_msg = dict(msg)
            new_msg["content"] = "\n".join(t for t in texts if t)
            cleaned.append(new_msg)
        else:
            cleaned.append(msg)
    return cleaned

# 某些模型（如 GLM）会调用自己内置的工具名而非用户注册的工具名。
# 这里做一层映射，将模型内置别名路由到我们已注册的工具。
_MAP_BUILTIN_TOOLS = {
    "search": "web_search",         # GLM 内置搜索 → 我们的 web_search
    "web_browser": "web_fetch",     # 某些模型的浏览器 → web_fetch
    "code_interpreter": "run_python_sandbox",  # 代码解释器 → 沙箱
}

# 多步骤任务的序列标记。命中时不强制首轮工具，否则“读 A 后写 B”这类请求
# 会被锁在 write_file 上，在还没读到内容时就写出错的结果。
_SEQUENCE_MARKERS = (
    "然后", "接着", "之后", "随后", "最后", "再把", "再将", "再用", "先读", "先把",
    "并保存", "并写入", "并读取", "并验证", "并检查", "再告诉", "再报告", "依次",
)


def _looks_multi_step(text: str) -> bool:
    lowered = (text or "").strip()
    if any(marker in lowered for marker in _SEQUENCE_MARKERS):
        return True
    # 形如 “1. … 2. …” 的清单式请求也是多步骤。
    return len(re.findall(r"(?:^|\n)\s*\d+[.、)]\s*\S", lowered)) >= 2


# 匹配模型输出中的引用标记：
# 英文方括号: [turn0search0], [turn1search2result0], [turn0source0], [turn1fetch0], [search_result_1], [ref1]
# 中文方括号: 【turn0search1】【turn1fetch0】【4†source】【0:1†source】
_CITATION_PATTERN = re.compile(
    r'\[turn\d+search\d+(?:result\d+)?\]'
    r'|\[turn\d+source\d+\]'
    r'|\[turn\d+fetch\d+\]'
    r'|\[search_result_\d+\]'
    r'|\[ref\d+\]'
    r'|\u3010turn\d+search\d+(?:result\d+)?\u3011'
    r'|\u3010turn\d+source\d+\u3011'
    r'|\u3010turn\d+fetch\d+\u3011'
    r'|\u3010[^\u3011]*?\u2020[^\u3011]*?\u3011'
)


def _clean_citations(text: str) -> str:
    """清除模型输出中的原始引用标记"""
    if not text:
        return text
    return _CITATION_PATTERN.sub('', text)


class _StreamCitationFilter:
    """流式引用标记过滤器
    
    处理跨 chunk 的引用标记。缓冲可能不完整的标记，
    确保完整标记被清除，不完整内容延迟输出。
    """
    def __init__(self):
        self._buffer = ""
    
    def feed(self, delta: str) -> str:
        """输入增量文本，返回可安全输出的清理后文本"""
        self._buffer += delta
        
        # 查找最后一个可能未闭合的 [ 或 【
        last_bracket = self._buffer.rfind('[')
        last_cn_bracket = self._buffer.rfind('\u3010')
        cut_pos = max(last_bracket, last_cn_bracket)
        
        if cut_pos >= 0:
            # 检查该括号是否已闭合
            after = self._buffer[cut_pos:]
            if ('[' in after and ']' not in after) or ('\u3010' in after and '\u3011' not in after):
                # 未闭合 - 保留在缓冲区
                output = self._buffer[:cut_pos]
                self._buffer = self._buffer[cut_pos:]
            else:
                # 已闭合 - 全部输出
                output = self._buffer
                self._buffer = ""
        else:
            output = self._buffer
            self._buffer = ""
        
        return _clean_citations(output)
    
    def flush(self) -> str:
        """刷新缓冲区中的剩余内容"""
        output = _clean_citations(self._buffer)
        self._buffer = ""
        return output


_TOKEN_ENCODER = None
_TOKEN_ENCODER_LOADED = False


def _get_token_encoder():
    """惰性加载 tiktoken 编码器；下载或导入失败时回退到启发式估算。"""
    global _TOKEN_ENCODER, _TOKEN_ENCODER_LOADED
    if not _TOKEN_ENCODER_LOADED:
        _TOKEN_ENCODER_LOADED = True
        try:
            import tiktoken
            _TOKEN_ENCODER = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _TOKEN_ENCODER = None
    return _TOKEN_ENCODER


def _estimate_tokens(text: str) -> int:
    """优先用 tiktoken 精确计数；不可用时回退到字符启发式。"""
    if not text:
        return 0
    encoder = _get_token_encoder()
    if encoder is not None:
        try:
            return len(encoder.encode(text))
        except Exception:
            pass
    cn_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    other_chars = len(text) - cn_chars
    return int(cn_chars * 0.7 + other_chars / 3.5)


def _message_tokens(msg: dict) -> int:
    """单条消息的 token 开销，含多模态文本块与 tool_calls 参数。"""
    content = msg.get("content", "") or ""
    if isinstance(content, str):
        tokens = _estimate_tokens(content)
    elif isinstance(content, list):
        tokens = 0
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                tokens += _estimate_tokens(part.get("text", ""))
            elif part.get("type") == "image_url":
                tokens += 280  # 单张图片保守估算
    else:
        tokens = 0
    for call in msg.get("tool_calls") or []:
        arguments = ((call or {}).get("function") or {}).get("arguments") or ""
        tokens += _estimate_tokens(arguments) if isinstance(arguments, str) else 0
    return tokens


MAX_TOOL_RESULT_CHARS = 10000


def _cap_tool_result(result: str, max_chars: int = MAX_TOOL_RESULT_CHARS) -> str:
    """限制送入模型上下文的工具结果长度，避免单个工具吃光预算。"""
    if not isinstance(result, str) or len(result) <= max_chars:
        return result
    return result[:max_chars] + f"\n... (工具结果过长，已截断，原始长度 {len(result)} 字符)"


def _truncate_history(messages: list, max_tokens: int) -> list:
    """截断历史消息以控制上下文窗口大小。

    保留 system prompt、第一条用户消息（任务锚点）与最近消息。多步工具任务
    中最早的用户消息包含原始目标，优先丢弃它会直接导致模型"忘记自己要干嘛"。
    切点不能落在 assistant.tool_calls 与对应 tool 结果之间，否则上游会因
    tool_call_id 对不上而整体报错（实测为 TOOL_USE_RESULT_MISMATCH）。
    """
    if len(messages) <= 2:
        return messages

    system = messages[0]  # system prompt 始终保留
    rest = messages[1:]

    anchor_idx = next((i for i, m in enumerate(rest) if m.get("role") == "user"), -1)
    anchor = rest[anchor_idx] if anchor_idx >= 0 else None

    total = _message_tokens(system) if isinstance(system, dict) else 0
    if anchor is not None:
        total += _message_tokens(anchor)

    # 从最新往旧填充预算；到达锚点即停，锚点之前的消息可安全丢弃。
    window_start = len(rest)
    for i in range(len(rest) - 1, -1, -1):
        if i == anchor_idx:
            window_start = i
            break
        tokens = _message_tokens(rest[i])
        if total + tokens > max_tokens:
            break
        total += tokens
        window_start = i
    else:
        window_start = 0

    window_start = _shift_past_orphan_tool_results(rest, window_start)
    if window_start >= len(rest):
        # 宁可超出预算，也不能把最后一轮对话全删掉。
        window_start = _shift_past_orphan_tool_results(rest, max(0, len(rest) - 1))

    kept = rest[window_start:]
    dropped = window_start
    if anchor is not None and anchor_idx < window_start:
        # 预算在到达锚点前就耗尽：把锚点单独保留，避免任务目标被截掉。
        kept = [anchor] + kept
        dropped = window_start - 1

    truncated = [system] + kept
    if dropped > 0:
        truncated.insert(1, {
            "role": "system",
            "content": f"[注意：早期 {dropped} 条消息已被截断以控制上下文长度]",
        })
    return truncated


def _shift_past_orphan_tool_results(rest: list, keep_from: int) -> int:
    """把切点往后移，直到第一条保留消息不再是孤立的 tool 结果。"""
    while keep_from < len(rest) and rest[keep_from].get("role") == "tool":
        keep_from += 1
    return keep_from


@dataclass
class AgentMessage:
    """Agent 消息"""
    role: str
    content: str = ""
    tool_calls: list = field(default_factory=list)
    tool_call_id: str = ""
    name: str = ""


class AgentCore:
    """Agent 核心引擎"""

    def __init__(self):
        self.tool_registry = ToolRegistry()
        self.permission_mgr = PermissionManager()
        self._skill_manager = None  # SkillManager 实例
        self._pending_confirmations: Dict[str, asyncio.Future] = {}
        self.tool_registry.set_subagent_runner(self.run_subagent)

    def set_skill_manager(self, skill_manager):
        """注入 Skill 管理器，用于自动匹配 Skill 上下文"""
        self._skill_manager = skill_manager

    def resolve_confirmation(self, call_id: str, approved: bool) -> bool:
        """响应一个等待中的工具确认。"""
        import logging
        logger = logging.getLogger(__name__)
        logger.info(f"resolve_confirmation called: call_id={call_id!r}, pending={list(self._pending_confirmations.keys())}")

        waiter = self._pending_confirmations.get(call_id)
        if waiter and not waiter.done():
            waiter.set_result(approved)
            return True

        # 兜底：仅当 call_id 对不上、且当前**只有一个**待确认请求时才代为解决，
        # 用于兼容部分模型生成与流式阶段不一致的 call_id。存在多个并发待确认时
        # 绝不猜测目标，避免把用户对 A 的决定错误地套用到 B 上。
        active = [(k, w) for k, w in self._pending_confirmations.items() if not w.done()]
        if len(active) == 1:
            logger.info(f"call_id mismatch, resolving sole pending: {active[0][0]}")
            active[0][1].set_result(approved)
            return True
        if len(active) > 1:
            logger.warning(
                f"confirm ambiguous: call_id={call_id!r} not found and "
                f"{len(active)} confirmations pending; refusing to guess"
            )
        else:
            logger.warning(f"confirm failed: call_id={call_id!r} not found in pending")
        return False

    def auto_approve_all_pending(self):
        """当用户开启完全访问时，自动批准所有待确认的工具请求。"""
        import logging
        logger = logging.getLogger(__name__)
        active = [(k, w) for k, w in self._pending_confirmations.items() if not w.done()]
        if active:
            logger.info(f"full access enabled, auto-approving {len(active)} pending confirmations")
        for call_id, waiter in active:
            try:
                waiter.set_result(True)
            except Exception:
                pass

    def _get_max_context_tokens(self) -> int:
        cfg = get_config().agent_llm
        raw = getattr(cfg, "max_context_tokens", None) or MAX_CONTEXT_TOKENS
        return max(16000, min(int(raw), 1000000))

    def _get_client(self) -> AsyncOpenAI:
        """获取 Agent LLM 客户端（自动补全 /v1 并注入自定义请求头）"""
        config = get_config().agent_llm
        api_type = normalize_api_type(getattr(config, "api_type", "openai-chat"))
        return AsyncOpenAI(
            base_url=normalize_base_url(config.base_url, api_type),
            api_key=config.api_key or "empty",
            default_headers=normalize_custom_headers(getattr(config, "custom_headers", {})) or None,
        )

    def compute_context_breakdown(self, messages: List[Dict[str, Any]], user_message: str = "") -> Dict[str, Any]:
        """按 5 类拆解当前会话上下文占用（系统提示词 / 工具及子智能体 / 对话消息 / 连接器及MCP / 技能）。"""
        max_tokens = self._get_max_context_tokens()
        tools = self.tool_registry.list_tools()
        builtin_tools = []
        mcp_tools = []
        for t in tools:
            fname = ((t or {}).get("function") or {}).get("name") or ""
            if fname.startswith("mcp__"):
                mcp_tools.append(t)
            else:
                builtin_tools.append(t)

        subagents_note = self._build_subagents_prompt_note()
        tools_tokens = _estimate_tokens(json.dumps(builtin_tools, ensure_ascii=False)) if builtin_tools else 0
        tools_tokens += _estimate_tokens(subagents_note)
        mcp_tokens = _estimate_tokens(json.dumps(mcp_tools, ensure_ascii=False)) if mcp_tools else 0

        skill_tokens = 0
        if self._skill_manager:
            if user_message:
                slash_skill, _ = self._parse_slash_command(user_message)
                if slash_skill:
                    sk = self._skill_manager.get_skill(slash_skill)
                    if sk:
                        skill_tokens = _estimate_tokens(self._skill_manager.build_skill_context([sk]))
                else:
                    matched = self._skill_manager.match_skills(user_message)
                    if matched:
                        skill_tokens = _estimate_tokens(self._skill_manager.build_skill_context(matched))
            if skill_tokens == 0:
                try:
                    all_skills = self._skill_manager.list_skills() or []
                    if all_skills:
                        catalog_text = "\n".join(
                            f"{getattr(s, 'name', '')}: {getattr(s, 'description', '')}" for s in all_skills
                        )
                        skill_tokens = _estimate_tokens(catalog_text)
                except Exception:
                    skill_tokens = 0

        sys_total = 0
        msg_tokens = 0
        for m in messages:
            t = _message_tokens(m)
            if m.get("role") == "system":
                sys_total += t
            else:
                msg_tokens += t
        if sys_total == 0:
            sys_total = _estimate_tokens(self._build_system_prompt(user_message))
        system_tokens = max(0, sys_total - _estimate_tokens(subagents_note))

        used_tokens = system_tokens + tools_tokens + msg_tokens + mcp_tokens + skill_tokens
        pct = round(min(100.0, (used_tokens / max_tokens) * 100.0), 1) if max_tokens > 0 else 0.0

        def _pct(val: int) -> float:
            return round((val / max_tokens) * 100.0, 1) if max_tokens > 0 else 0.0

        return {
            "used_tokens": used_tokens,
            "max_tokens": max_tokens,
            "percent": pct,
            "breakdown": {
                "system_prompt": {"tokens": system_tokens, "percent": _pct(system_tokens)},
                "tools_subagents": {"tokens": tools_tokens, "percent": _pct(tools_tokens)},
                "messages": {"tokens": msg_tokens, "percent": _pct(msg_tokens)},
                "mcp": {"tokens": mcp_tokens, "percent": _pct(mcp_tokens)},
                "skills": {"tokens": skill_tokens, "percent": _pct(skill_tokens)},
            },
        }

    async def get_conversation_context_usage(self, conversation_id: int = 0) -> Dict[str, Any]:
        """读取指定会话历史并计算上下文用量拆解与基础统计。"""
        history: List[Dict[str, Any]] = []
        user_turns = 0
        if conversation_id:
            async with Database() as db:
                cursor = await db.execute(
                    "SELECT role, content, tool_calls_json, tool_call_id FROM messages WHERE conversation_id = ? ORDER BY id",
                    (conversation_id,),
                )
                for role, content, tool_calls_json, tool_call_id in await cursor.fetchall():
                    if role == "user":
                        user_turns += 1
                    if role == "assistant" and tool_calls_json:
                        try:
                            tcs = json.loads(tool_calls_json)
                        except json.JSONDecodeError:
                            tcs = []
                        history.append({"role": "assistant", "content": content or None, "tool_calls": tcs})
                    elif role == "tool":
                        history.append({"role": "tool", "tool_call_id": tool_call_id, "content": content})
                    else:
                        history.append({"role": role, "content": content})
        msgs = [{"role": "system", "content": self._build_system_prompt("")}] + history
        data = self.compute_context_breakdown(msgs, "")
        data["turns"] = user_turns
        return data

    def _parse_slash_command(self, user_message: str) -> tuple:
        """解析 /skill-name 斜杠命令前缀
        
        Returns:
            (skill_name_or_none, actual_message)
        """
        import re
        match = re.match(r"^/([a-zA-Z0-9_-]+)\s*(.*)", user_message, re.DOTALL)
        if match and self._skill_manager:
            skill_name = match.group(1)
            skill = self._skill_manager.get_skill(skill_name)
            if skill:
                return skill_name, match.group(2).strip() or user_message
        return None, user_message

    def _build_system_prompt(self, user_message: str = "") -> str:
        """构建系统提示词（含记忆注入 + 自动匹配 Skill 上下文）"""
        memory = load_memory()

        # 自动匹配 Skill 并注入指令
        skill_context = ""
        if self._skill_manager and user_message:
            # 优先识别 /skill-name 斜杠命令
            slash_skill, _ = self._parse_slash_command(user_message)
            if slash_skill:
                skill = self._skill_manager.get_skill(slash_skill)
                if skill:
                    skill_context = self._skill_manager.build_skill_context([skill])
            else:
                matched = self._skill_manager.match_skills(user_message)
                if matched:
                    skill_context = self._skill_manager.build_skill_context(matched)

        permission_note = (
            "用户已开启「允许完全访问」，中/高危工具可直接调用，无需再次确认。"
            if get_config().agent_permission.full_access
            else "中/高危操作需等待用户确认。"
        )

        workdir = get_agent_workdir()
        workdir_note = (
            f"你当前的工作目录（当前目录 / cwd）是：`{workdir}`。\n"
            f"- 文件工具（read_file/write_file/edit_file/list_dir/glob_files）与 run_command 都以此目录为基准。\n"
            f"- 传入相对路径（如 `note.txt`、`sub/a.md`）会被解析到该工作目录下；需要访问别处时请使用绝对路径。\n"
            f"- 项目代码根目录是：`{BASE_DIR}`。读取类工具在工作目录下找不到目标时会自动回退到这个根目录，"
            f"因此 `src/...`、`tests/...` 这类仓库内路径可以直接读；但写入与编辑始终以工作目录为基准。\n"
            f"- 当用户说“当前目录”“这里”“工作目录”时，即指上面这个路径。"
        )

        return f"""{memory}{skill_context}

---

## 运行环境
{workdir_note}

## 当前可用工具
你可以使用以下工具来完成任务。使用 function calling 来调用工具。
工具列表已通过 tools 参数提供。

**工具使用须知（重要）**:
- 联网搜索必须调用 `web_search` 工具，不要假设环境缺少搜索能力，也不要用模型先验知识代替实时搜索
- 抓取网页正文必须调用 `web_fetch` 工具
- 知识库检索必须调用 `search_knowledge` 或 `get_item` 工具
- 安装 MCP 服务器时，查清启动命令后调用 `add_mcp_server` 工具完成注册和连接；不要只改 mcp_config.json 后就宣称完成，必须确认工具已连接
- 当用户要求执行某个动作（写入/编辑/命令）时，应直接调用对应工具，不要仅在文本中描述意图
- 工具返回错误时，先根据错误修正参数或换用合适工具；不要把“尝试过”当成“已完成”
- 后续步骤依赖前一步结果时，必须读取真实工具结果后再继续，不要猜测文件内容、命令输出或条目 ID
- 复杂多步骤任务可调用 `update_todos` 维护任务清单实时展示进度；多主题并行调研或跨文件深度阅读可调用 `spawn_subagent` 派发只读子智能体{self._build_subagents_prompt_note()}

## 工作原则
- 开始前先在内部明确用户要得到的最终结果；多步骤任务要持续执行到结果完成或出现无法自行解决的明确阻塞
- 能通过现有工具发现的信息不要反问用户；只有缺少必要且无法自行获取的输入时才提问
- 修改文件或执行操作后，使用合适的读取、检查或测试工具验证结果，再向用户报告完成
- 不重复调用参数完全相同且已经失败的工具；应调整方法，并如实说明仍未解决的阻塞
- 回答基于知识库内容时，必须标注来源，格式如：`来源：条目《标题》(ID: N)` 或 `条目 ID: N`
- 联网搜索结果须标注来源 URL，格式如：`来源：https://...`
- 抓取网页内容后须在回答中保留来源 URL
- 不确定就说不知道，不编造
- {permission_note}

## 输出规范
- 当用户要求"步骤"、"方法"、"流程"、"方案"等多要点内容时，使用数字编号（1. 2. 3.）或"第一/第二/第三"明确组织
- 回答应充分展开，避免过简；纯文本回答时不要调用任何工具
"""

    async def chat(
        self,
        user_message: str,
        conversation_id: int,
        history: Optional[List[Dict]] = None,
        user_message_id: int = 0,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Agent 对话（流式输出）

        Yields:
            可持久化的结构化事件
        """
        config = get_config().agent_llm
        api_type = normalize_api_type(getattr(config, "api_type", "openai-chat"))
        custom_headers = normalize_custom_headers(getattr(config, "custom_headers", {}))
        max_ctx = self._get_max_context_tokens()
        compact_trigger = int(max_ctx * COMPACT_TRIGGER_RATIO)

        # 解析 /skill-name 前缀，将实际消息（去掉前缀）发给模型
        _, actual_message = self._parse_slash_command(user_message)

        # 构建消息历史（含 Skill 上下文注入）
        messages = [{"role": "system", "content": self._build_system_prompt(user_message)}]

        if history:
            messages.extend(history)

        user_content = _build_user_message_content(actual_message, config)
        if isinstance(user_content, str) and _extract_referenced_images(actual_message):
            yield {"type": "status", "status": "ocr", "label": "正在用 OCR 模型解析图片"}
            user_content, _ = await _enrich_images_with_ocr(actual_message)
        messages.append({"role": "user", "content": user_content})

        # 上下文窗口管理：超阈值优先 LLM 自动压缩摘要，失败回退安全截断
        if sum(_message_tokens(m) for m in messages) > compact_trigger:
            yield {"type": "status", "status": "compacting", "label": "正在压缩对话上下文"}
            messages = await self._compact_history(None, config, messages, max_tokens=max_ctx)
        else:
            messages = _truncate_history(messages, max_ctx)

        tools = self.tool_registry.list_tools()
        multi_step = _looks_multi_step(user_message)
        explicit_tool = None if multi_step else infer_explicit_tool_name(user_message)
        explicit_call = None if multi_step else infer_explicit_tool_call(user_message)

        # 统计本轮遥测（轮次、步数、tok/s、累计 token、缓存命中率）
        turns_count = sum(1 for m in messages if m.get("role") == "user")
        steps_count = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_cached_tokens = 0
        total_gen_elapsed = 0.0

        def _build_usage_event() -> Dict[str, Any]:
            ctx = self.compute_context_breakdown(messages, user_message)
            tok_per_sec = round(total_completion_tokens / total_gen_elapsed, 1) if total_gen_elapsed > 0.05 and total_completion_tokens > 0 else 0.0
            cache_hit_rate = round((total_cached_tokens / total_prompt_tokens) * 100.0, 1) if total_prompt_tokens > 0 else 0.0
            return {
                "type": "usage",
                "turns": turns_count,
                "steps": steps_count,
                "tok_per_sec": tok_per_sec,
                "prompt_tokens": total_prompt_tokens,
                "completion_tokens": total_completion_tokens,
                "total_tokens": total_prompt_tokens + total_completion_tokens,
                "cached_tokens": total_cached_tokens,
                "cache_hit_rate": cache_hit_rate,
                "context": ctx,
            }

        # Tool-call 循环（未设置或填 0 时默认 100 轮，上限 200 轮）
        max_rounds = max(1, min(config.max_tool_rounds or 100, 200))
        complete_text = ""
        for round_idx in range(max_rounds):
            yield {"type": "status", "status": "thinking", "label": "正在思考"}
            steps_count += 1
            req_tools = tools if tools else None
            req_tool_choice = None
            if round_idx == 0 and explicit_tool:
                selected_tools = [
                    item for item in tools
                    if item["function"]["name"] == explicit_tool
                ]
                if selected_tools:
                    req_tools = selected_tools
                    req_tool_choice = "required"

            full_content = ""
            thinking_content = ""
            in_thinking = False
            tool_calls_buffer: List[Dict[str, Any]] = []
            round_usage: Optional[Dict[str, int]] = None
            citation_filter = _StreamCitationFilter()
            step_t0 = time.perf_counter()

            async def _consume_stream(stream_messages, stream_tools, stream_tool_choice):
                nonlocal full_content, thinking_content, in_thinking, tool_calls_buffer, round_usage
                async for ev in stream_llm_chat(
                    base_url=config.base_url,
                    api_key=config.api_key,
                    model=config.model,
                    messages=stream_messages,
                    api_type=api_type,
                    custom_headers=custom_headers,
                    tools=stream_tools,
                    tool_choice=stream_tool_choice,
                    temperature=config.temperature,
                    max_tokens=config.max_tokens,
                ):
                    etype = ev.get("type")
                    if etype == "thinking":
                        rt = ev.get("content") or ""
                        if rt:
                            if not in_thinking:
                                in_thinking = True
                                yield {"type": "thinking", "content": ""}
                            thinking_content += rt
                            yield {"type": "thinking", "content": rt}
                    elif etype == "text":
                        piece = ev.get("content") or ""
                        if piece:
                            if in_thinking:
                                in_thinking = False
                                yield {"type": "thinking_done", "content": ""}
                            cleaned = citation_filter.feed(piece)
                            if cleaned:
                                full_content += cleaned
                                yield {"type": "text", "content": cleaned}
                    elif etype == "tool_calls":
                        tool_calls_buffer = ev.get("tool_calls") or []
                    elif etype == "usage":
                        round_usage = ev

            try:
                async for out_ev in _consume_stream(messages, req_tools, req_tool_choice):
                    yield out_ev
            except Exception as e:
                has_multimodal = any(isinstance(m.get("content"), list) for m in messages)
                if req_tool_choice or has_multimodal:
                    try:
                        full_content = ""
                        thinking_content = ""
                        in_thinking = False
                        tool_calls_buffer = []
                        round_usage = None
                        citation_filter = _StreamCitationFilter()
                        if has_multimodal:
                            messages = _strip_vision_images(messages)
                            if _extract_referenced_images(actual_message):
                                yield {"type": "status", "status": "ocr", "label": "模型不支持视觉，正改用 OCR 解析图片"}
                                enriched, cnt = await _enrich_images_with_ocr(actual_message)
                                if cnt > 0:
                                    for m in reversed(messages):
                                        if m.get("role") == "user":
                                            m["content"] = enriched
                                            break
                        step_t0 = time.perf_counter()
                        async for out_ev in _consume_stream(messages, req_tools, None):
                            yield out_ev
                    except Exception as retry_error:
                        yield {"type": "error", "content": str(retry_error)}
                        return
                else:
                    yield {"type": "error", "content": str(e)}
                    return

            step_elapsed = max(0.05, time.perf_counter() - step_t0)
            total_gen_elapsed += step_elapsed

            # 刷新 citation filter 缓冲区中的剩余内容
            remaining = citation_filter.flush()
            if remaining:
                full_content += remaining
                yield {"type": "text", "content": remaining}

            if in_thinking:
                yield {"type": "thinking_done", "content": ""}

            # 聚合本步 token 消耗（优先使用模型返回的真实 usage，否则自动估算兜底）
            if round_usage:
                total_prompt_tokens += int(round_usage.get("prompt_tokens") or 0)
                total_completion_tokens += int(round_usage.get("completion_tokens") or 0)
                total_cached_tokens += int(round_usage.get("cached_tokens") or 0)
            else:
                est_in = sum(_message_tokens(m) for m in messages)
                est_out = _estimate_tokens(full_content + thinking_content) + sum(
                    _estimate_tokens((tc.get("function") or {}).get("arguments") or "") for tc in tool_calls_buffer
                )
                total_prompt_tokens += est_in
                total_completion_tokens += max(1, est_out)

            # Ensure every tool call has a valid id (Gemini may not provide one)
            for i, tc in enumerate(tool_calls_buffer):
                if not tc.get("id"):
                    tc["id"] = f"call_{conversation_id}_{round_idx}_{i}"

            # 检查是否有工具调用
            if not tool_calls_buffer:
                if round_idx == 0 and explicit_call:
                    yield {"type": "text_discard"}
                    async for event in self._execute_explicit_fallback(
                        explicit_call, messages, conversation_id, user_message_id
                    ):
                        yield event
                    explicit_call = None
                    yield _build_usage_event()
                    continue
                complete_text += full_content
                messages.append({"role": "assistant", "content": complete_text})
                await self._save_message(conversation_id, "assistant", complete_text)
                yield _build_usage_event()
                yield {"type": "done", "content": complete_text, "conversation_id": conversation_id}
                return

            # 若该轮既产生正文又要调用工具，这些正文属于过程性前言，
            # 通常会在后续轮次被最终答案重述，导致"同一问题回答两遍"。
            # 因此不并入最终内容，并通知前端丢弃本轮已流式展示的临时正文；
            # 该正文仍保留在 messages 中供模型自身参考。
            if full_content.strip():
                yield {"type": "text_discard"}

            # 处理工具调用
            messages.append({
                "role": "assistant",
                "content": full_content or None,
                "tool_calls": [
                    {"id": tc["id"], "type": "function", "function": tc["function"]}
                    for tc in tool_calls_buffer
                ],
            })
            await self._save_structured_message(conversation_id, messages[-1])

            # 分类工具调用：可并发执行 vs 需要确认
            safe_calls = []
            confirm_calls = []
            blocked_calls = []

            for tc in tool_calls_buffer:
                call_id = tc["id"]
                func_name = tc["function"]["name"]

                # 模型内置工具别名映射（如 GLM 的 search → web_search）
                func_name = _MAP_BUILTIN_TOOLS.get(func_name, func_name)
                tc["function"]["name"] = func_name

                try:
                    args = json.loads(tc["function"]["arguments"])
                except json.JSONDecodeError:
                    args = {}

                tool_def = self.tool_registry.get_tool(func_name)
                risk = tool_def.risk_level if tool_def else self.permission_mgr.infer_mcp_risk_level(func_name)
                allowed, reason = self.permission_mgr.check_tool_permission(
                    func_name, risk, args
                )

                entry = {"call_id": call_id, "name": func_name, "args": args, "reason": reason}

                if not allowed and "永久拦截" in (reason or ""):
                    blocked_calls.append(entry)
                elif not allowed:
                    confirm_calls.append(entry)
                else:
                    safe_calls.append(entry)

            # 处理黑名单拦截
            for entry in blocked_calls:
                tool_result = json.dumps({"error": entry["reason"]}, ensure_ascii=False)
                yield {"type": "tool_blocked", "tool": entry["name"], "reason": entry["reason"]}
                tool_result = _cap_tool_result(tool_result)
                messages.append({"role": "tool", "tool_call_id": entry["call_id"], "content": tool_result})
                await self._save_structured_message(conversation_id, messages[-1])

            # 并发执行安全工具
            if safe_calls:
                for entry in safe_calls:
                    yield {"type": "tool_call", "call_id": entry["call_id"], "tool": entry["name"], "args": entry["args"]}

                # 并发执行
                results = await asyncio.gather(
                    *[
                        self.tool_registry.execute(
                            e["name"], e["args"], conversation_id, user_message_id
                        )
                        for e in safe_calls
                    ],
                    return_exceptions=True,
                )

                for entry, result in zip(safe_calls, results):
                    if isinstance(result, Exception):
                        tool_result = json.dumps({"error": str(result)}, ensure_ascii=False)
                    else:
                        tool_result = result
                    yield {"type": "tool_result", "call_id": entry["call_id"], "tool": entry["name"], "result": tool_result[:2000]}
                    if entry["name"] == "update_todos":
                        todos = self.tool_registry.get_todos(conversation_id)
                        yield {"type": "todos_update", "todos": todos}
                    tool_result = _cap_tool_result(tool_result)
                    messages.append({"role": "tool", "tool_call_id": entry["call_id"], "content": tool_result})
                    await self._save_structured_message(conversation_id, messages[-1])

            # 需要确认的工具（顺序执行，等待确认）
            for entry in confirm_calls:
                waiter = asyncio.get_running_loop().create_future()
                self._pending_confirmations[entry["call_id"]] = waiter
                yield {
                    "type": "confirm_needed", "call_id": entry["call_id"],
                    "tool": entry["name"], "args": entry["args"], "reason": entry["reason"],
                }
                confirm_timeout = False
                try:
                    approved = await asyncio.wait_for(waiter, timeout=300)
                except asyncio.TimeoutError:
                    approved = False
                    confirm_timeout = True
                finally:
                    self._pending_confirmations.pop(entry["call_id"], None)
                if approved:
                    yield {"type": "tool_call", "call_id": entry["call_id"], "tool": entry["name"], "args": entry["args"]}
                    tool_result = await self.tool_registry.execute(
                        entry["name"], entry["args"], conversation_id, user_message_id
                    )
                elif confirm_timeout:
                    tool_result = json.dumps({"error": "操作确认超时（5 分钟未收到回应），已取消"}, ensure_ascii=False)
                else:
                    tool_result = json.dumps({"error": "用户拒绝执行此工具"}, ensure_ascii=False)
                yield {
                    "type": "tool_result", "call_id": entry["call_id"], "tool": entry["name"],
                    "result": tool_result[:2000], "rejected": not approved,
                }
                tool_result = _cap_tool_result(tool_result)
                messages.append({"role": "tool", "tool_call_id": entry["call_id"], "content": tool_result})
                await self._save_structured_message(conversation_id, messages[-1])

            # 工具结果会让上下文快速膨胀；接近阈值时自动做上下文压缩，防止丢失早期任务目标。
            if sum(_message_tokens(m) for m in messages) > compact_trigger:
                yield {"type": "status", "status": "compacting", "label": "正在压缩对话上下文"}
                messages = await self._compact_history(None, config, messages, max_tokens=max_ctx)
            else:
                messages = _truncate_history(messages, max_ctx)

            yield _build_usage_event()

        # 轮数用尽：把已完成的工作交给模型做一次无工具收尾，而不是只抛一条错误。
        async for event in self._final_answer_without_tools(
            None, config, messages, conversation_id, complete_text
        ):
            yield event

    async def _execute_explicit_fallback(
        self,
        explicit_call: tuple,
        messages: list,
        conversation_id: int,
        user_message_id: int,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """模型忽略 tool_choice 时的确定性兜底：直接执行工具并把结果回灌。"""
        tool_name, args = explicit_call
        call_id = f"explicit-{conversation_id}-{user_message_id or 'turn'}"
        tool_def = self.tool_registry.get_tool(tool_name)
        risk = tool_def.risk_level if tool_def else self.permission_mgr.infer_mcp_risk_level(tool_name)
        allowed, reason = self.permission_mgr.check_tool_permission(tool_name, risk, args)

        assistant_msg = {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": call_id, "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)},
            }],
        }
        messages.append(assistant_msg)
        await self._save_structured_message(conversation_id, assistant_msg)

        if not allowed and "永久拦截" in (reason or ""):
            tool_result = json.dumps({"error": reason}, ensure_ascii=False)
            yield {"type": "tool_blocked", "tool": tool_name, "reason": reason}
        else:
            approved = allowed
            confirm_timeout = False
            if not allowed:
                waiter = asyncio.get_running_loop().create_future()
                self._pending_confirmations[call_id] = waiter
                yield {
                    "type": "confirm_needed", "call_id": call_id,
                    "tool": tool_name, "args": args, "reason": reason,
                }
                try:
                    approved = await asyncio.wait_for(waiter, timeout=300)
                except asyncio.TimeoutError:
                    approved = False
                    confirm_timeout = True
                finally:
                    self._pending_confirmations.pop(call_id, None)
            if approved:
                yield {"type": "tool_call", "call_id": call_id, "tool": tool_name, "args": args}
                tool_result = await self.tool_registry.execute(
                    tool_name, args, conversation_id, user_message_id
                )
            elif confirm_timeout:
                tool_result = json.dumps({"error": "操作确认超时（5 分钟未收到回应），已取消"}, ensure_ascii=False)
            else:
                tool_result = json.dumps({"error": "用户拒绝执行此工具"}, ensure_ascii=False)
            yield {
                "type": "tool_result", "call_id": call_id, "tool": tool_name,
                "result": tool_result[:2000], "rejected": not approved,
            }

        tool_result = _cap_tool_result(tool_result)
        tool_msg = {"role": "tool", "tool_call_id": call_id, "content": tool_result}
        messages.append(tool_msg)
        await self._save_structured_message(conversation_id, tool_msg)

    async def _save_structured_message(self, conversation_id: int, message: dict) -> None:
        """把含 tool_calls / tool_call_id 的消息完整落库，跨轮重建上下文用。"""
        if not conversation_id:
            return
        role = message.get("role", "")
        content = message.get("content") or ""
        tool_calls_json = ""
        if message.get("tool_calls"):
            tool_calls_json = json.dumps(message["tool_calls"], ensure_ascii=False)
        tool_call_id = message.get("tool_call_id", "")
        name = message.get("name", "")
        async with Database() as db:
            await db.execute(
                "INSERT INTO messages (conversation_id, role, content, tool_calls_json, tool_call_id, name) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (conversation_id, role, content, tool_calls_json, tool_call_id, name),
            )
            await db.commit()

    async def _final_answer_without_tools(
        self, client, config, messages: list, conversation_id: int, complete_text: str
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """轮数用尽时的收尾：禁用工具，让模型基于已有结果给出结论。

        直接回“轮数超限”会把已经做完的工作全部丢掉，用户只看到一条错误。
        """
        messages = messages + [{
            "role": "user",
            "content": (
                "工具调用轮数已达上限，现在不能再调用工具。请基于已有的工具结果直接给出最终回答："
                "已完成的部分、得到的结果，以及尚未完成的部分和建议的下一步。"
            ),
        }]
        text = ""
        try:
            async for ev in stream_llm_chat(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
                messages=messages,
                api_type=getattr(config, "api_type", "openai-chat"),
                custom_headers=getattr(config, "custom_headers", {}),
                temperature=config.temperature,
                max_tokens=config.max_tokens,
            ):
                if ev.get("type") == "text" and ev.get("content"):
                    piece = ev["content"]
                    text += piece
                    yield {"type": "text", "content": piece}
        except Exception as exc:  # noqa: BLE001 - 上游异常类型不稳定
            yield {
                "type": "error",
                "content": f"工具调用轮数超限，且收尾回答失败: {type(exc).__name__}: {exc}",
            }
            return

        final = (complete_text + text).strip()
        if not final:
            yield {"type": "error", "content": "工具调用轮数超限，请拆分任务后重试"}
            return
        await self._save_message(conversation_id, "assistant", final)
        yield {"type": "done", "content": final, "conversation_id": conversation_id}

    async def _compact_history(self, client, config, messages: list, max_tokens: int = MAX_CONTEXT_TOKENS) -> list:
        """自动上下文压缩（Compaction）：用 LLM 摘要中间历史消息，保留系统提示、首条锚点与最近若干轮。"""
        if len(messages) <= 6:
            return _truncate_history(messages, max_tokens)

        system = messages[0]
        rest = messages[1:]
        anchor_idx = next((i for i, m in enumerate(rest) if m.get("role") == "user"), 0)
        anchor = rest[anchor_idx]

        # 保留最近约 40% 预算的完整消息（不切断 tool_calls / tool 配对）
        recent_budget = int(max_tokens * 0.42)
        recent_tokens = 0
        keep_from = len(rest)
        for i in range(len(rest) - 1, anchor_idx, -1):
            t = _message_tokens(rest[i])
            if recent_tokens + t > recent_budget and keep_from < len(rest):
                break
            recent_tokens += t
            keep_from = i
        keep_from = _shift_past_orphan_tool_results(rest, keep_from)

        middle = rest[anchor_idx + 1 : keep_from]
        if len(middle) < 2:
            return _truncate_history(messages, max_tokens)

        # 拼装待摘要片段（限制输入长度防二次超限）
        digest_lines = []
        for m in middle:
            role = m.get("role", "")
            content = m.get("content") or ""
            if isinstance(content, list):
                content = " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
            if content:
                digest_lines.append(f"[{role}] {content[:800]}")
        digest_input = "\n".join(digest_lines)[:12000]
        if not digest_input.strip():
            return _truncate_history(messages, max_tokens)

        try:
            resp = await asyncio.wait_for(
                complete_llm_chat(
                    base_url=config.base_url,
                    api_key=config.api_key,
                    model=config.model,
                    api_type=getattr(config, "api_type", "openai-chat"),
                    custom_headers=getattr(config, "custom_headers", {}),
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "你是对话上下文压缩器。请将以下历史对话和工具结果压缩为简洁的结构化摘要，"
                                "保留：1) 用户核心目标与约束；2) 已确认的关键事实、文件路径、条目ID与URL；"
                                "3) 已完成的步骤与待解决事项。用中文精炼输出，不超过 600 字。"
                            ),
                        },
                        {"role": "user", "content": digest_input},
                    ],
                    temperature=0.2,
                    max_tokens=900,
                    timeout=20,
                ),
                timeout=22,
            )
            summary = (resp.get("content") or "").strip()
        except Exception:
            summary = ""

        if not summary:
            return _truncate_history(messages, max_tokens)

        compacted = [
            system,
            anchor,
            {"role": "system", "content": f"[早期 {len(middle)} 条消息已自动压缩为摘要]\n{summary}"},
        ] + rest[keep_from:]
        return _truncate_history(compacted, max_tokens)

    def _build_subagents_prompt_note(self) -> str:
        """把用户在 /extensions 中启用的自定义子智能体注入系统提示词，供主 Agent 按需选用。"""
        cfg = get_config()
        enabled = [
            s for s in (getattr(cfg, "subagents", None) or [])
            if isinstance(s, dict) and s.get("enabled", True) and s.get("id")
        ]
        if not enabled:
            return ""
        lines = ["\n  - 已配置的自定义子智能体（调用 `spawn_subagent` 时可传入对应 `agent_id`）："]
        for s in enabled:
            desc = (s.get("description") or "").strip()
            lines.append(f"    * `{s['id']}`（{s.get('name') or s['id']}）：{desc or '专用子智能体'}")
        return "\n".join(lines)

    async def run_subagent(self, task: str, role: str = "调研子智能体", max_rounds: int = 15, agent_id: str = "") -> str:
        """运行隔离的只读子智能体（支持内置通用子智能体与用户自定义子智能体配置及多协议供应商）。"""
        app_cfg = get_config()
        config = app_cfg.agent_llm
        sub_base_url = config.base_url
        sub_api_key = config.api_key
        sub_api_type = getattr(config, "api_type", "openai-chat")
        sub_headers = getattr(config, "custom_headers", {})
        model_name = config.model
        readonly_tools = self.tool_registry.list_readonly_tools()
        workdir = get_agent_workdir()
        custom_prompt = ""

        target_id = (agent_id or "").strip()
        if target_id:
            matched = next(
                (
                    s for s in (getattr(app_cfg, "subagents", None) or [])
                    if isinstance(s, dict)
                    and s.get("enabled", True)
                    and (s.get("id") == target_id or s.get("name") == target_id)
                ),
                None,
            )
            if matched:
                role = matched.get("name") or role
                custom_prompt = (matched.get("system_prompt") or "").strip()
                if matched.get("max_rounds"):
                    max_rounds = max(1, min(int(matched["max_rounds"]), 50))
                req_tools = [t for t in (matched.get("allowed_tools") or []) if isinstance(t, str) and t.strip()]
                if req_tools:
                    req_set = set(req_tools)
                    filtered = [t for t in readonly_tools if t["function"]["name"] in req_set]
                    if filtered:
                        readonly_tools = filtered
                sub_pid = (matched.get("provider_id") or "").strip()
                sub_model = (matched.get("model") or "").strip()
                if sub_pid:
                    prov = next(
                        (p for p in (app_cfg.providers or []) if isinstance(p, dict) and p.get("id") == sub_pid),
                        None,
                    )
                    if prov and prov.get("base_url"):
                        sub_base_url = prov["base_url"]
                        sub_api_key = prov.get("api_key") or "empty"
                        sub_api_type = prov.get("api_type") or "openai-chat"
                        sub_headers = prov.get("custom_headers") or {}
                        if sub_model:
                            model_name = sub_model
                        elif prov.get("models"):
                            model_name = prov["models"][0]
                elif sub_model:
                    model_name = sub_model

        sys_prompt = (
            f"你是主智能体派发的子智能体，角色：{role}。\n"
            f"当前工作目录：`{workdir}`。\n"
            "你只能使用提供的只读/安全工具完成指定子任务，完成后直接输出结构化、精炼、带来源标注的调研结论给主智能体。"
        )
        if custom_prompt:
            sys_prompt = f"{sys_prompt}\n\n## 专属角色指令\n{custom_prompt}"

        sub_messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": task},
        ]

        tool_calls_used = 0
        final_text = ""
        for _ in range(max_rounds):
            try:
                resp = await complete_llm_chat(
                    base_url=sub_base_url,
                    api_key=sub_api_key,
                    model=model_name,
                    api_type=sub_api_type,
                    custom_headers=sub_headers,
                    messages=sub_messages,
                    tools=readonly_tools if readonly_tools else None,
                    temperature=min(config.temperature, 0.5),
                    max_tokens=min(config.max_tokens, 4096),
                )
            except Exception as exc:
                return json.dumps({"role": role, "agent_id": target_id, "error": str(exc)}, ensure_ascii=False)

            content = _clean_citations(resp.get("content") or "")
            tcs = resp.get("tool_calls") or []
            if not tcs:
                final_text = content
                break

            sub_messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": [
                    {
                        "id": tc.get("id") or f"sub_{tool_calls_used}_{i}",
                        "type": "function",
                        "function": {
                            "name": (tc.get("function") or {}).get("name") or "",
                            "arguments": (tc.get("function") or {}).get("arguments") or "{}",
                        },
                    }
                    for i, tc in enumerate(tcs)
                ],
            })
            allowed_names = {t["function"]["name"] for t in readonly_tools}
            async def _exec_one(tc_obj):
                raw_name = (tc_obj.get("function") or {}).get("name") or ""
                fname = _MAP_BUILTIN_TOOLS.get(raw_name, raw_name)
                if fname not in allowed_names:
                    return json.dumps({"error": f"子智能体仅限只读工具，不允许调用 {fname}"}, ensure_ascii=False)
                try:
                    fargs = json.loads((tc_obj.get("function") or {}).get("arguments") or "{}")
                except json.JSONDecodeError:
                    fargs = {}
                return await self.tool_registry.execute(fname, fargs, 0, 0)

            results = await asyncio.gather(*[_exec_one(tc) for tc in tcs], return_exceptions=True)
            tool_calls_used += len(tcs)
            for i, (tc, res) in enumerate(zip(tcs, results)):
                out = json.dumps({"error": str(res)}, ensure_ascii=False) if isinstance(res, Exception) else _cap_tool_result(str(res), 6000)
                sub_messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id") or f"sub_{tool_calls_used}_{i}",
                    "content": out,
                })

        return json.dumps({
            "role": role,
            "agent_id": target_id,
            "summary": final_text or "子智能体已达到最大轮数，未输出最终总结。",
            "tool_calls_used": tool_calls_used,
        }, ensure_ascii=False)

    async def _save_message(
        self,
        conversation_id: int,
        role: str,
        content: str,
        tool_calls_json: str = "",
    ):
        """保存消息到数据库（直接流模式 conversation_id=0 时跳过）"""
        if not conversation_id:
            return
        async with Database() as db:
            await db.execute(
                "INSERT INTO messages (conversation_id, role, content, tool_calls_json) VALUES (?, ?, ?, ?)",
                (conversation_id, role, content, tool_calls_json)
            )
            await db.commit()
