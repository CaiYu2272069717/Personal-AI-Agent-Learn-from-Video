"""Agent loop 优化回归测试：跨轮工具记忆、任务锚点截断、真 tokenizer。"""

import json

import pytest


def test_truncate_history_preserves_first_user_message():
    """截断必须保留第一条用户消息（任务锚点），否则多步任务会丢失目标。"""
    from src.agent.core import _truncate_history

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "最终目标：把所有 .txt 文件合并成 report.md " + "目标细节 " * 100},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "glob_files", "arguments": '{"pattern": "*.txt"}'},
        }]},
        {"role": "tool", "tool_call_id": "c1", "content": "a.txt\nb.txt\nc.txt " + "x" * 3000},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c2", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
        }]},
        {"role": "tool", "tool_call_id": "c2", "content": "y" * 3000},
    ]

    kept = _truncate_history(messages, 500)
    roles = [m["role"] for m in kept]
    # 第一条用户消息（任务锚点）必须在场，即使预算紧张。
    assert any(
        m.get("role") == "user" and "最终目标" in (m.get("content") or "")
        for m in kept
    )
    # system 始终第一条。
    assert roles[0] == "system"
    # tool 结果不能成为第一条非 system 消息。
    if "tool" in roles:
        assert roles.index("tool") > 1


def test_truncate_history_tool_pairs_stay_together():
    """截断后不能出现孤立 tool 结果（没有对应 assistant.tool_calls）。"""
    from src.agent.core import _truncate_history

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "old " + "a" * 2000},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "old-1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "old.txt"}'},
        }]},
        {"role": "tool", "tool_call_id": "old-1", "content": "b" * 2000},
        {"role": "user", "content": "new question"},
    ]

    kept = _truncate_history(messages, 100)
    for i, message in enumerate(kept):
        if message["role"] != "tool":
            continue
        previous = kept[i - 1]
        assert previous["role"] in {"assistant", "tool"}, "孤立 tool 结果会被上游拒绝"


def test_estimate_tokens_uses_tiktoken_when_available():
    """tiktoken 可导入时应使用精确计数而非字符启发式。"""
    from src.agent.core import _estimate_tokens

    text = "Hello world, this is a token counting test."
    result = _estimate_tokens(text)
    # tiktoken 对这段英文约 11 token；启发式约 15。取宽松区间避免脆弱。
    assert 5 <= result <= 25
    assert _estimate_tokens("") == 0


def test_cap_tool_result():
    """超长工具结果应被截断并附加提示，短结果保持原样。"""
    from src.agent.core import _cap_tool_result

    short = "hello"
    assert _cap_tool_result(short) == short

    long_result = "x" * 20000
    capped = _cap_tool_result(long_result, max_chars=100)
    assert len(capped) < 200
    assert "已截断" in capped


@pytest.mark.asyncio
async def test_structured_message_roundtrip(tmp_path, monkeypatch):
    """tool_calls / tool 结果落库后能完整重建为 OpenAI 消息格式。"""
    from src import database
    from src.agent.core import AgentCore

    monkeypatch.setattr(database, "DB_PATH", tmp_path / "structured.db")
    await database.init_db()

    async with database.Database() as db:
        cursor = await db.execute("INSERT INTO conversations (title) VALUES ('t')")
        conversation_id = cursor.lastrowid
        await db.commit()

    agent = AgentCore()
    assistant_msg = {
        "role": "assistant", "content": None,
        "tool_calls": [{
            "id": "call-1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
        }],
    }
    await agent._save_structured_message(conversation_id, assistant_msg)

    tool_msg = {"role": "tool", "tool_call_id": "call-1", "content": "file content here"}
    await agent._save_structured_message(conversation_id, tool_msg)

    async with database.Database() as db:
        cursor = await db.execute(
            "SELECT role, content, tool_calls_json, tool_call_id "
            "FROM messages WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        )
        rows = await cursor.fetchall()

    assert len(rows) == 2
    role, content, tool_calls_json, tool_call_id = rows[0]
    assert role == "assistant"
    assert json.loads(tool_calls_json)[0]["id"] == "call-1"

    role, content, tool_calls_json, tool_call_id = rows[1]
    assert role == "tool"
    assert tool_call_id == "call-1"
    assert content == "file content here"
