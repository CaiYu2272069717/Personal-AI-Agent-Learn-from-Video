"""
MCP (Model Context Protocol) 客户端模块

支持通过 stdio 方式连接 MCP 服务器，
动态发现并调用远程工具、读取资源。
"""

import json
import asyncio
import logging
import os
import subprocess
import shutil
import threading
from collections import deque
from typing import Any, Optional
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class MCPTool:
    """MCP 远程工具的描述信息"""
    name: str
    description: str
    input_schema: dict  # JSON Schema
    server_name: str  # 来自哪个 MCP 服务器

    @property
    def full_name(self) -> str:
        """带服务器前缀的完整工具名，如 mcp__server__tool_name"""
        return f"mcp__{self.server_name}__{self.name}"


def _resolve_env_value(value: Any) -> str:
    """解析 MCP 环境变量值，兼容 OpenCode 的 {file:<path>} 密钥文件引用。"""
    text = str(value)
    if text.startswith("{file:") and text.endswith("}"):
        raw_path = text[6:-1].strip()
        expanded = os.path.expanduser(raw_path)
        try:
            with open(expanded, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError as exc:
            logger.warning(f"读取 MCP 环境变量文件失败 ({expanded}): {exc}")
            return ""
    return text


@dataclass
class MCPServerConfig:
    """单个 MCP 服务器的配置"""
    name: str
    command: str  # 启动命令，如 "npx"
    args: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    transport: str = "stdio"  # "stdio" 或 "sse"
    url: Optional[str] = None  # SSE 模式下的 URL
    protocol_version: str = "2024-11-05"
    startup_timeout: float = 120.0
    tool_list_timeout: float = 30.0


class MCPConnection:
    """
    与单个 MCP 服务器的连接（stdio 模式）

    通过 JSON-RPC 2.0 协议通信，支持：
    - initialize: 初始化握手
    - tools/list: 获取工具列表
    - tools/call: 调用工具
    - resources/list: 列出资源
    - resources/read: 读取资源
    """

    def __init__(self, config: MCPServerConfig):
        self.config = config
        self.process: Optional[subprocess.Popen] = None
        self._request_id = 0
        self._tools: list = []
        self._initialized = False
        self._lock = asyncio.Lock()
        self._stderr_tail: deque = deque(maxlen=20)
        self._stderr_thread: Optional[threading.Thread] = None

    async def connect(self) -> bool:
        """启动 MCP 服务器进程并完成初始化握手"""
        try:
            # 合并环境变量（支持 {file:...} 密钥文件引用）
            env = os.environ.copy()
            for k, v in (self.config.env or {}).items():
                resolved_val = _resolve_env_value(v)
                if resolved_val != "" or not str(v).startswith("{file:"):
                    env[k] = resolved_val

            # Windows 下 Popen 不搜 .cmd/.bat（npx 实际是 npx.cmd），shutil.which 能找到
            resolved_command = shutil.which(self.config.command) or self.config.command
            self.process = subprocess.Popen(
                [resolved_command] + self.config.args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )

            self._start_stderr_reader()

            # 发送 initialize 请求
            # 握手加超时，防止子进程启动后不响应导致事件循环永久阻塞
            init_result = await asyncio.wait_for(
                self._send_request("initialize", {
                    "protocolVersion": self.config.protocol_version or "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {
                        "name": "learn-agent",
                        "version": "1.0.0"
                    }
                }),
                timeout=self.config.startup_timeout,
            )

            if init_result is None:
                logger.error(f"MCP 服务器 {self.config.name} 初始化失败")
                self._log_stderr_tail()
                await self.disconnect()
                return False

            # 发送 initialized 通知
            await self._send_notification("notifications/initialized", {})

            # 获取工具列表
            tools_loaded = await asyncio.wait_for(
                self._fetch_tools(),
                timeout=self.config.tool_list_timeout
            )
            if not tools_loaded:
                logger.error(f"MCP 服务器 {self.config.name} 工具列表初始化失败")
                self._log_stderr_tail()
                await self.disconnect()
                return False

            self._initialized = True
            logger.info(
                f"MCP 服务器 {self.config.name} 连接成功，"
                f"发现 {len(self._tools)} 个工具"
            )
            return True

        except Exception as e:
            logger.error(f"连接 MCP 服务器 {self.config.name} 失败: {e}")
            reason = (
                f"握手超时（{self.config.startup_timeout:g}s），命令: "
                f"{self.config.command} {self.config.args}"
                if isinstance(e, (asyncio.TimeoutError, TimeoutError))
                else str(e) or type(e).__name__
            )
            logger.error(f"连接 MCP 服务器 {self.config.name} 失败: {reason}")
            self._log_stderr_tail()
            await self.disconnect()
            return False

    async def disconnect(self):
        """断开连接，终止子进程"""
        process = self.process
        if process:
            try:
                if process.poll() is None:
                    if os.name == "nt":
                        # npx/uvx 会再拉起真实 server 子进程，必须杀整个进程树
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                        )
                    else:
                        process.terminate()
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except Exception:
                    pass
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream:
                    try:
                        stream.close()
                    except Exception:
                        pass
            self.process = None

        stderr_thread = self._stderr_thread
        if stderr_thread and stderr_thread.is_alive():
            stderr_thread.join(timeout=1)
        self._stderr_thread = None
        self._initialized = False

    def _start_stderr_reader(self):
        process = self.process
        if not process or not process.stderr:
            return
        thread = threading.Thread(
            target=self._read_stderr_sync,
            args=(process,),
            name=f"mcp-{self.config.name}-stderr",
            daemon=True,
        )
        self._stderr_thread = thread
        thread.start()

    def _read_stderr_sync(self, process: subprocess.Popen):
        try:
            while True:
                line = process.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._stderr_tail.append(text)
                    logger.debug(f"[{self.config.name}] {text}")
        except Exception as e:
            logger.debug(f"读取 MCP stderr 失败 [{self.config.name}]: {e}")

    def _log_stderr_tail(self):
        if not self._stderr_tail:
            return
        tail = "\n".join(self._stderr_tail)
        logger.error(f"MCP 服务器 {self.config.name} stderr 尾部日志:\n{tail}")

    async def call_tool(self, tool_name: str, arguments: dict) -> Any:
        """
        调用 MCP 服务器上的工具

        Args:
            tool_name: 工具名（不带 mcp__ 前缀）
            arguments: 工具参数

        Returns:
            工具调用结果
        """
        if not self._initialized:
            raise RuntimeError(f"MCP 服务器 {self.config.name} 未连接")

        result = await self._send_request("tools/call", {
            "name": tool_name,
            "arguments": arguments
        })

        if result is None:
            return {"error": f"调用工具 {tool_name} 失败"}

        # 解析 MCP 工具返回的 content 格式
        if "content" in result:
            contents = result["content"]
            texts = [c["text"] for c in contents if c.get("type") == "text"]
            return "\n".join(texts) if texts else json.dumps(result, ensure_ascii=False)

        return result

    async def list_resources(self) -> list:
        """列出 MCP 服务器提供的资源"""
        if not self._initialized:
            return []
        result = await self._send_request("resources/list", {})
        return result.get("resources", []) if result else []

    async def read_resource(self, uri: str) -> Optional[str]:
        """读取指定 URI 的资源内容"""
        if not self._initialized:
            return None
        result = await self._send_request("resources/read", {"uri": uri})
        if result and "contents" in result:
            contents = result["contents"]
            if contents:
                return contents[0].get("text", "")
        return None

    @property
    def tools(self) -> list:
        """获取该服务器提供的所有工具"""
        return self._tools

    async def _fetch_tools(self):
        """从服务器获取工具列表"""
        result = await self._send_request("tools/list", {})
        if not result or "tools" not in result:
            return False

        self._tools = [
            MCPTool(
                name=t["name"],
                description=t.get("description", ""),
                input_schema=t.get("inputSchema", {}),
                server_name=self.config.name
            )
            for t in result["tools"]
        ]
        return True

    async def _send_request(self, method: str, params: dict) -> Optional[dict]:
        """发送 JSON-RPC 请求并等待响应"""
        async with self._lock:
            self._request_id += 1
            request = {
                "jsonrpc": "2.0",
                "id": self._request_id,
                "method": method,
                "params": params
            }
            return await self._communicate(request)

    async def _send_notification(self, method: str, params: dict):
        """发送 JSON-RPC 通知（不需要响应）"""
        async with self._lock:
            notification = {
                "jsonrpc": "2.0",
                "method": method,
                "params": params
            }
            await self._write_message(notification)

    async def _communicate(self, request: dict) -> Optional[dict]:
        """写入请求并读取响应"""
        if not self.process or not self.process.stdin or not self.process.stdout:
            return None

        try:
            await self._write_message(request)
            request_id = request.get("id")

            while True:
                response = await self._read_message()
                if response is None:
                    return None
                # 服务器可能先发 notification/log，不能把它当成当前请求的响应
                if "id" not in response:
                    logger.debug(f"[{self.config.name}] 跳过 MCP notification: {response.get('method')}")
                    continue
                if response.get("id") != request_id:
                    logger.debug(f"[{self.config.name}] 跳过不匹配的 MCP 响应 id: {response.get('id')}")
                    continue
                break

            if response and "error" in response:
                logger.error(
                    f"MCP RPC 错误 [{self.config.name}]: "
                    f"{response['error']}"
                )
                return None

            return response.get("result") if response else None

        except Exception as e:
            logger.error(f"MCP 通信错误 [{self.config.name}]: {e}")
            return None

    async def _write_message(self, message: dict):
        """写入一条 JSONL 格式的 JSON-RPC 消息（MCP stdio 协议）。"""
        await asyncio.to_thread(self._write_message_sync, message)

    def _write_message_sync(self, message: dict):
        process = self.process  # 局部引用，避免 disconnect 后的竞态
        if not process or not process.stdin:
            return
        # MCP stdio 用换行分隔 JSON（JSONL），不是 LSP 的 Content-Length 帧
        body = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        process.stdin.write(body)
        process.stdin.flush()

    async def _read_message(self) -> Optional[dict]:
        """读取一条 JSONL 格式的 JSON-RPC 响应（MCP stdio 协议）。"""
        return await asyncio.to_thread(self._read_message_sync)

    def _read_message_sync(self) -> Optional[dict]:
        """同步读一行并解析 JSON，由 asyncio.to_thread 调用。"""
        process = self.process  # 局部引用，避免 disconnect 后的竞态
        if not process or not process.stdout:
            return None
        while True:
            try:
                line = process.stdout.readline()
                if not line:
                    return None
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    return json.loads(text)
                except json.JSONDecodeError as e:
                    # stdout 可能混入日志行，跳过后继续等待 JSON-RPC 消息
                    logger.debug(f"[{self.config.name}] 跳过非 JSON 行: {e}")
            except Exception as e:
                logger.error(f"读取 MCP 消息失败: {e}")
                return None


class MCPManager:
    """
    MCP 管理器 —— 管理所有 MCP 服务器连接

    负责：
    - 根据配置文件创建并维护多个 MCP 连接
    - 聚合所有服务器的工具列表
    - 路由工具调用到正确的服务器
    """

    def __init__(self):
        self._connections: dict = {}


    async def connect_server(self, name: str, server_conf: dict) -> bool:
        """连接单个 MCP 服务器（已存在则先断开重连）。"""
        if name in self._connections:
            await self._connections[name].disconnect()
            del self._connections[name]
        config = MCPServerConfig(
            name=name,
            command=server_conf.get("command", ""),
            args=server_conf.get("args", []),
            env=server_conf.get("env", {}),
            transport=server_conf.get("transport", "stdio"),
            url=server_conf.get("url"),
            protocol_version=str(
                server_conf.get("protocol")
                or server_conf.get("protocolVersion")
                or "2024-11-05"
            ),
            startup_timeout=float(server_conf.get("startupTimeout", 120.0)),
            tool_list_timeout=float(server_conf.get("toolListTimeout", 30.0)),
        )
        conn = MCPConnection(config)
        success = await conn.connect()
        if success:
            self._connections[name] = conn
        return success

    async def reload_from_config(self, config_path: str) -> int:
        """断开全部连接并按配置文件重连，用于热加载。"""
        await self.shutdown()
        return await self.load_from_config(config_path)

    async def load_from_config(self, config_path: str) -> int:
        """
        从配置文件加载 MCP 服务器配置并建立连接

        Args:
            config_path: mcp_config.json 文件路径

        Returns:
            成功连接的服务器数量
        """
        if not os.path.exists(config_path):
            logger.info(f"MCP 配置文件不存在: {config_path}，跳过 MCP 加载")
            return 0

        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config_data = json.load(f)
        except Exception as e:
            logger.error(f"加载 MCP 配置文件失败: {e}")
            return 0

        servers = config_data.get("mcpServers", {})
        connected = 0

        for name, server_conf in servers.items():
            if server_conf.get("enabled") is False:
                logger.info(f"MCP 服务器 {name} 已禁用，跳过")
                continue
            config = MCPServerConfig(
                name=name,
                command=server_conf.get("command", ""),
                args=server_conf.get("args", []),
                env=server_conf.get("env", {}),
                transport=server_conf.get("transport", "stdio"),
                url=server_conf.get("url"),
                protocol_version=str(
                    server_conf.get("protocol")
                    or server_conf.get("protocolVersion")
                    or "2024-11-05"
                ),
                startup_timeout=float(server_conf.get("startupTimeout", 120.0)),
                tool_list_timeout=float(server_conf.get("toolListTimeout", 30.0)),
            )

            conn = MCPConnection(config)
            success = await conn.connect()
            if success:
                self._connections[name] = conn
                connected += 1
            else:
                logger.warning(f"MCP 服务器 {name} 连接失败，跳过")

        logger.info(f"MCP 管理器: {connected}/{len(servers)} 个服务器已连接")
        return connected

    def get_all_tools(self) -> list:
        """获取所有已连接服务器的工具列表"""
        tools = []
        for conn in self._connections.values():
            tools.extend(conn.tools)
        return tools

    def get_tools_as_openai_format(self) -> list:
        """
        将 MCP 工具转换为 OpenAI function calling 格式

        Returns:
            适配 OpenAI API 的工具定义列表
        """
        result = []
        for tool in self.get_all_tools():
            result.append({
                "type": "function",
                "function": {
                    "name": tool.full_name,
                    "description": f"[MCP:{tool.server_name}] {tool.description}",
                    "parameters": tool.input_schema
                }
            })
        return result

    async def call_tool(self, full_name: str, arguments: dict) -> Any:
        """
        通过完整工具名调用 MCP 工具

        Args:
            full_name: 完整工具名，格式为 mcp__server__tool_name
            arguments: 工具参数

        Returns:
            工具调用结果
        """
        # 解析 full_name: mcp__<server>__<tool>
        parts = full_name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp":
            return {"error": f"无效的 MCP 工具名: {full_name}"}

        server_name = parts[1]
        tool_name = parts[2]

        conn = self._connections.get(server_name)
        if not conn:
            return {"error": f"MCP 服务器 {server_name} 未连接"}

        return await conn.call_tool(tool_name, arguments)

    def is_mcp_tool(self, tool_name: str) -> bool:
        """判断一个工具名是否是 MCP 工具"""
        return tool_name.startswith("mcp__")

    async def shutdown(self):
        """关闭所有 MCP 连接"""
        for name, conn in self._connections.items():
            logger.info(f"断开 MCP 服务器: {name}")
            await conn.disconnect()
        self._connections.clear()

    @property
    def connected_servers(self) -> list:
        """已连接的服务器名列表"""
        return list(self._connections.keys())
