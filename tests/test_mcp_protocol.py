"""MCP stdio JSONL 协议端到端验证。

用一个极简的 Python MCP echo 服务器（无需 npm/uvx 依赖）验证：
- JSONL 帧格式（换行分隔 JSON，非 LSP Content-Length 帧）
- initialize 握手
- tools/list 发现
- 工具调用
"""

import json
import subprocess
import sys
import textwrap

import pytest


ECHO_SERVER_CODE = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        rid = req.get("id")
        method = req.get("method", "")
        if method == "initialize":
            print(json.dumps({"jsonrpc": "2.0", "method": "notifications/ready"}), flush=True)
            resp = {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "echo", "version": "1.0"},
            }}
        elif method == "notifications/initialized":
            continue  # notification, no response
        elif method == "tools/list":
            resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": [{
                "name": "echo",
                "description": "Echo back the input",
                "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
            }]}}
        elif method == "tools/call":
            resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [
                {"type": "text", "text": "echo: " + req["params"]["arguments"]["text"]}
            ]}}
        else:
            resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}}
        print(json.dumps(resp), flush=True)
""")


@pytest.mark.asyncio
async def test_mcp_jsonl_protocol_roundtrip(tmp_path):
    """完整 MCP stdio 握手 + 工具发现 + 工具调用。"""
    from src.agent.mcp_client import MCPServerConfig, MCPConnection

    script = tmp_path / "echo_mcp.py"
    script.write_text(ECHO_SERVER_CODE, encoding="utf-8")

    config = MCPServerConfig(
        name="echo",
        command=sys.executable,
        args=[str(script)],
    )
    conn = MCPConnection(config)

    try:
        assert await conn.connect(), "MCP initialize 握手应成功"
        assert len(conn.tools) == 1, "应发现 1 个工具"
        assert conn.tools[0].name == "echo"

        result = await conn.call_tool("echo", {"text": "hello"})
        assert "echo: hello" in str(result)
    finally:
        await conn.disconnect()


@pytest.mark.asyncio
async def test_mcp_connection_timeout(tmp_path):
    """服务器不响应时，连接应在 30 秒超时内返回 False，而不是永久挂起。"""

    from src.agent.mcp_client import MCPServerConfig, MCPConnection

    # 一个只 sleep 不回响应的假服务器
    bad_server = tmp_path / "bad_mcp.py"
    bad_server.write_text("import time; time.sleep(60)\n", encoding="utf-8")

    config = MCPServerConfig(
        name="bad",
        command=sys.executable,
        args=[str(bad_server)],
        startup_timeout=0.2,
        tool_list_timeout=0.2,
    )
    conn = MCPConnection(config)
    # 用短超时验证 connect 会返回 False，而不是永久挂起
    import asyncio
    try:
        result = await asyncio.wait_for(conn.connect(), timeout=2)
        assert result is False, "不响应的服务器应返回 False"
    finally:
        await conn.disconnect()


@pytest.mark.asyncio
async def test_mcp_jsonl_write_format(tmp_path):
    """写入的消息必须是单行 JSON + 换行，不能带 Content-Length 头。"""
    import io

    from src.agent.mcp_client import MCPServerConfig, MCPConnection

    config = MCPServerConfig(name="test", command="echo")
    conn = MCPConnection(config)

    # 模拟一个 stdin pipe
    fake_stdin = io.BytesIO()

    class FakeProcess:
        stdin = fake_stdin

    conn.process = FakeProcess()
    conn._write_message_sync({"jsonrpc": "2.0", "id": 1, "method": "test"})

    written = fake_stdin.getvalue()
    assert b"Content-Length" not in written, "MCP stdio 不用 Content-Length 帧"
    assert written.endswith(b"\n"), "消息必须以换行结尾"
    parsed = json.loads(written.decode("utf-8").strip())
    assert parsed["method"] == "test"
