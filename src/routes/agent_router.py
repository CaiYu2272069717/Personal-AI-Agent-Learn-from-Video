"""AI Agent API：后台运行、可恢复事件流与会话管理。"""

import asyncio
import json
import os
from pathlib import Path
from typing import Optional, List, Dict

from fastapi import APIRouter, HTTPException, Query, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from ..agent.core import AgentCore
from ..agent.memory import load_memory, get_dynamic_section, clear_dynamic_section
from ..agent.run_manager import get_run_manager, TERMINAL_STATUSES
from ..agent.snapshots import restore_from_turn
from ..config import get_agent_workdir
from ..database import Database

router = APIRouter(prefix="/agent", tags=["agent"])
# 直接流式端点（前端直连，无需后台 run）
stream_router = APIRouter(prefix="/chat", tags=["chat-stream"])
_agent: Optional[AgentCore] = None


def get_agent() -> AgentCore:
    global _agent
    if _agent is None:
        _agent = AgentCore()
    return _agent


class ChatRequest(BaseModel):
    message: str
    conversation_id: int = 0


class ConfirmRequest(BaseModel):
    conversation_id: int
    call_id: str
    approved: bool = True


class RevertRequest(BaseModel):
    conversation_id: int
    user_message_id: int


def _safe_workspace_target(rel: str) -> Path:
    """把用户/前端给出的相对名解析到工作目录内，禁止越界（.. 逃逸）。"""
    workdir = get_agent_workdir()
    candidate = (workdir / rel).resolve(strict=False)
    try:
        candidate.relative_to(workdir)
    except ValueError:
        raise HTTPException(status_code=400, detail="非法的目标路径")
    return candidate


@router.post("/upload")
async def upload_files(files: List[UploadFile] = File(...)):
    """把文件真实保存到 Agent 工作目录，返回可供对话引用的相对路径。"""
    workdir = get_agent_workdir()
    saved = []
    for uf in files:
        name = os.path.basename(uf.filename or "").strip() or "upload.bin"
        target = _safe_workspace_target(name)
        # 重名时追加序号，避免覆盖已有文件。
        if target.exists():
            stem, suffix = target.stem, target.suffix
            i = 1
            while target.exists():
                target = _safe_workspace_target(f"{stem}_{i}{suffix}")
                i += 1
        content = await uf.read()
        target.write_bytes(content)
        saved.append({
            "name": target.name,
            "rel_path": target.name,
            "abs_path": str(target),
            "size": len(content),
        })
    return {"status": "ok", "workdir": str(workdir), "files": saved}


@router.get("/workspace-files")
async def workspace_files(query: str = Query(default="", max_length=200)):
    """列出工作目录下匹配的文件/文件夹，用于输入框 @ 自动补全。"""
    workdir = get_agent_workdir()
    q = (query or "").strip().replace("\\", "/")

    # 支持 "sub/dir/前缀" 形式：在指定子目录内按最后一段前缀过滤。
    sub, _, prefix = q.rpartition("/")
    base = workdir
    if sub:
        base = (workdir / sub).resolve(strict=False)
        try:
            base.relative_to(workdir)
        except ValueError:
            return {"items": []}
    if not base.is_dir():
        return {"items": []}

    prefix_lower = prefix.lower()
    items = []
    try:
        for entry in sorted(
            base.iterdir(),
            key=lambda e: (e.is_file(), e.name.lower()),
        ):
            if entry.name.startswith("."):
                continue
            if prefix_lower and not entry.name.lower().startswith(prefix_lower):
                continue
            rel = entry.relative_to(workdir).as_posix()
            items.append({
                "name": entry.name,
                "rel_path": rel + ("/" if entry.is_dir() else ""),
                "type": "dir" if entry.is_dir() else "file",
                "size": entry.stat().st_size if entry.is_file() else 0,
            })
            if len(items) >= 30:
                break
    except OSError:
        return {"items": []}
    return {"workdir": str(workdir), "items": items}


@router.post("/chat")
async def chat(req: ChatRequest):
    """创建后台 Agent run；响应返回后任务仍会继续执行。"""
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="消息不能为空")

    conv_id = req.conversation_id
    async with Database() as db:
        if conv_id:
            cursor = await db.execute("SELECT id FROM conversations WHERE id = ?", (conv_id,))
            if not await cursor.fetchone():
                raise HTTPException(status_code=404, detail="会话不存在")
            cursor = await db.execute(
                "SELECT id FROM agent_runs WHERE conversation_id = ? AND status IN ('queued','running','waiting') LIMIT 1",
                (conv_id,),
            )
            if await cursor.fetchone():
                raise HTTPException(status_code=409, detail="当前会话已有任务正在运行")
        else:
            from ..config import get_config
            wd = (get_config().agent_permission.working_dir or "").strip()
            cursor = await db.execute(
                "INSERT INTO conversations (title, working_dir) VALUES (?, ?)",
                (req.message[:50], wd),
            )
            conv_id = cursor.lastrowid

        cursor = await db.execute(
            "SELECT role, content, tool_calls_json, tool_call_id, name "
            "FROM messages WHERE conversation_id = ? ORDER BY id",
            (conv_id,),
        )
        # 重建完整上下文：含 tool_calls 与工具结果，跨轮不再丢失工具链。
        history = []
        for role, content, tool_calls_json, tool_call_id, name in await cursor.fetchall():
            if role == "assistant" and tool_calls_json:
                try:
                    tool_calls = json.loads(tool_calls_json)
                except json.JSONDecodeError:
                    tool_calls = []
                history.append({"role": "assistant", "content": content or None, "tool_calls": tool_calls})
            elif role == "tool":
                history.append({"role": "tool", "tool_call_id": tool_call_id, "content": content})
            else:
                history.append({"role": role, "content": content})
        cursor = await db.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', ?)",
            (conv_id, req.message),
        )
        user_message_id = cursor.lastrowid
        await db.commit()

    manager = get_run_manager(get_agent())
    run_id = await manager.start(
        req.message, conv_id, history, user_message_id=user_message_id
    )
    return {
        "status": "accepted",
        "run_id": run_id,
        "conversation_id": conv_id,
        "user_message_id": user_message_id,
    }


@router.get("/runs/{run_id}/stream")
async def stream_run(run_id: str, after: int = Query(default=0, ge=0)):
    """重放并持续推送 run 事件；观察连接断开不会取消后台任务。"""
    async with Database() as db:
        cursor = await db.execute("SELECT id FROM agent_runs WHERE id = ?", (run_id,))
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail="运行不存在")

    async def event_generator():
        event_id = after
        idle_ticks = 0
        while True:
            async with Database() as db:
                cursor = await db.execute(
                    "SELECT id, event_json FROM agent_run_events WHERE run_id = ? AND id > ? ORDER BY id",
                    (run_id, event_id),
                )
                rows = await cursor.fetchall()
                status_cursor = await db.execute(
                    "SELECT status, error FROM agent_runs WHERE id = ?", (run_id,)
                )
                run = await status_cursor.fetchone()

            for row in rows:
                event_id = row[0]
                payload = json.loads(row[1])
                payload["event_id"] = event_id
                yield f"id: {event_id}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

            if not run:
                break
            if run[0] in TERMINAL_STATUSES and not rows:
                break

            idle_ticks += 1
            if idle_ticks % 80 == 0:
                yield ": keep-alive\n\n"
            await asyncio.sleep(0.1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/runs/{run_id}")
async def get_run(run_id: str):
    async with Database() as db:
        cursor = await db.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,))
        row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="运行不存在")
    return dict(row)


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    cancelled = await get_run_manager(get_agent()).cancel(run_id)
    if not cancelled:
        async with Database() as db:
            cursor = await db.execute("SELECT status FROM agent_runs WHERE id = ?", (run_id,))
            row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="运行不存在")
    return {"status": "cancelled" if cancelled else row[0]}


@router.post("/confirm")
async def confirm_tool(req: ConfirmRequest):
    resolved = get_run_manager(get_agent()).confirm(req.call_id, req.approved)
    if not resolved:
        raise HTTPException(status_code=404, detail="确认请求已失效")
    return {"status": "approved" if req.approved else "rejected"}


@router.get("/conversations")
async def list_conversations():
    async with Database() as db:
        cursor = await db.execute(
            """SELECT c.*,
                      (SELECT status FROM agent_runs r WHERE r.conversation_id = c.id
                       ORDER BY r.created_at DESC LIMIT 1) AS run_status,
                      COALESCE((SELECT MAX(m.created_at) FROM messages m WHERE m.conversation_id = c.id), c.created_at) AS last_active_at
               FROM conversations c
               ORDER BY last_active_at DESC, c.id DESC
               LIMIT 80"""
        )
        rows = await cursor.fetchall()
    items = []
    for row in rows:
        d = dict(row)
        wd = (d.get("working_dir") or "").strip()
        if wd:
            label = Path(wd.rstrip("\\/")).name or wd
        else:
            label = "workspace"
        d["working_dir"] = wd
        d["workdir_label"] = label
        items.append(d)
    return {"conversations": items}


@router.post("/conversations")
async def create_conversation(title: str = ""):
    from ..config import get_config
    wd = (get_config().agent_permission.working_dir or "").strip()
    async with Database() as db:
        cursor = await db.execute(
            "INSERT INTO conversations (title, working_dir) VALUES (?, ?)",
            (title, wd),
        )
        await db.commit()
        return {"id": cursor.lastrowid, "title": title, "working_dir": wd}


@router.get("/conversations/{conv_id}/messages")
async def get_messages(conv_id: int):
    async with Database() as db:
        cursor = await db.execute(
            """SELECT m.*,
                      CASE WHEN m.role = 'user' AND EXISTS (
                          SELECT 1 FROM agent_runs r WHERE r.user_message_id = m.id
                      ) THEN 1 ELSE 0 END AS can_revert
               FROM messages m WHERE m.conversation_id = ? ORDER BY m.id""",
            (conv_id,),
        )
        rows = await cursor.fetchall()
        run_cursor = await db.execute(
            """SELECT r.user_message_id, r.id, r.status, e.event_json
                 FROM agent_runs r
                 LEFT JOIN agent_run_events e ON e.run_id = r.id
                WHERE r.conversation_id = ?
                ORDER BY r.created_at, e.id""",
            (conv_id,),
        )
        run_rows = await run_cursor.fetchall()

    traces = {}
    for user_message_id, run_id, status, event_json in run_rows:
        if not user_message_id:
            continue
        trace = traces.setdefault(user_message_id, {"run_id": run_id, "status": status, "events": []})
        trace["status"] = status
        if event_json:
            try:
                event = json.loads(event_json)
            except json.JSONDecodeError:
                continue
            if event.get("type") in {
                "thinking", "thinking_done", "tool_call", "tool_result", "tool_blocked",
                "confirm_needed", "error", "cancelled",
            }:
                trace["events"].append(event)

    result = []
    pending_trace = None
    for row in rows:
        message = dict(row)
        # tool 消息与空 assistant（只有 tool_calls）是给模型重建上下文用的，不展示。
        if message["role"] == "tool":
            continue
        if message["role"] == "assistant" and not (message.get("content") or "").strip():
            continue
        if message["role"] == "user":
            pending_trace = traces.get(message["id"])
        elif message["role"] == "assistant" and pending_trace:
            message["agent_trace"] = pending_trace
            pending_trace = None
        result.append(message)
    return {"messages": result}


@router.get("/conversations/{conv_id}/active-run")
async def get_active_run(conv_id: int):
    async with Database() as db:
        cursor = await db.execute(
            """SELECT * FROM agent_runs WHERE conversation_id = ?
               AND status IN ('queued','running','waiting') ORDER BY created_at DESC LIMIT 1""",
            (conv_id,),
        )
        row = await cursor.fetchone()
    return {"run": dict(row) if row else None}


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: int):
    async with Database() as db:
        cursor = await db.execute(
            "SELECT id FROM agent_runs WHERE conversation_id = ? AND status IN ('queued','running','waiting')",
            (conv_id,),
        )
        active_run_ids = [row[0] for row in await cursor.fetchall()]
    manager = get_run_manager(get_agent())
    for run_id in active_run_ids:
        await manager.cancel(run_id)
    async with Database() as db:
        cursor = await db.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        await db.commit()
    if not cursor.rowcount:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"status": "deleted", "id": conv_id}


@router.post("/revert")
async def revert(req: RevertRequest):
    """回到指定用户轮次之前，同时恢复该轮及后续轮次改动的文件。"""
    async with Database() as db:
        cursor = await db.execute(
            """SELECT id, created_at FROM messages
               WHERE id = ? AND conversation_id = ? AND role = 'user'""",
            (req.user_message_id, req.conversation_id),
        )
        target = await cursor.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="要回退的对话轮次不存在")
        cursor = await db.execute(
            """SELECT id FROM agent_runs WHERE conversation_id = ?
               AND status IN ('queued','running','waiting') LIMIT 1""",
            (req.conversation_id,),
        )
        if await cursor.fetchone():
            raise HTTPException(status_code=409, detail="Agent 仍在运行，请先等待完成或停止任务")

    try:
        file_result = await restore_from_turn(
            req.conversation_id, req.user_message_id
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"恢复文件失败：{exc}") from exc

    async with Database() as db:
        # 新版 run 直接按消息关联；旧版记录则以创建时间兼容清理。
        await db.execute(
            """DELETE FROM agent_runs
               WHERE conversation_id = ? AND (
                   user_message_id >= ? OR
                   (user_message_id IS NULL AND created_at >= ?)
               )""",
            (req.conversation_id, req.user_message_id, target[1]),
        )
        cursor = await db.execute(
            "DELETE FROM messages WHERE conversation_id = ? AND id >= ?",
            (req.conversation_id, req.user_message_id),
        )
        removed_messages = cursor.rowcount
        await db.execute(
            "DELETE FROM snapshots WHERE conversation_id = ? AND turn_index >= ?",
            (req.conversation_id, req.user_message_id),
        )
        cursor = await db.execute(
            """SELECT content FROM messages
               WHERE conversation_id = ? AND role = 'user' ORDER BY id LIMIT 1""",
            (req.conversation_id,),
        )
        first_message = await cursor.fetchone()
        await db.execute(
            "UPDATE conversations SET title = ? WHERE id = ?",
            ((first_message[0][:50] if first_message else ""), req.conversation_id),
        )
        await db.commit()
    return {
        "status": "ok",
        "reverted_to": req.user_message_id,
        "removed_messages": removed_messages,
        **file_result,
    }


@router.get("/memory")
async def get_memory():
    return {"full": load_memory(), "dynamic": get_dynamic_section()}


@router.post("/memory/clear")
async def clear_memory():
    clear_dynamic_section()
    return {"status": "ok"}


@router.get("/context-usage")
async def get_context_usage(conversation_id: int = Query(default=0, ge=0)):
    """返回当前会话的上下文分类占用（系统提示词/工具及子智能体/对话消息/MCP/技能）与上限设置。"""
    return await get_agent().get_conversation_context_usage(conversation_id)


# ============================================================
# 直接流式聊天端点 — 前端通过 POST /api/chat/stream 直连
# ============================================================

class StreamChatRequest(BaseModel):
    message: str
    messages: List[Dict] = []
    conversation_id: str = ""


@stream_router.post("/stream")
async def direct_stream_chat(req: StreamChatRequest):
    """直接流式输出，无需后台 run，适合前端实时展示。"""
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="消息不能为空")

    agent = get_agent()

    # 从前端传入的 messages 中提取历史（排除最后一条 user 消息，因为 core.chat 会自行添加）
    history = []
    for msg in req.messages:
        if msg.get("role") in ("user", "assistant") and msg.get("content"):
            history.append({"role": msg["role"], "content": msg["content"]})
    # 去掉最后一条（就是当前 message 本身）
    if history and history[-1].get("role") == "user" and history[-1].get("content") == req.message:
        history = history[:-1]

    async def event_generator():
        try:
            async for event in agent.chat(
                user_message=req.message,
                conversation_id=0,  # 直接流模式不依赖 DB 会话
                history=history,
                user_message_id=0,
            ):
                event_type = event.get("type", "unknown")

                # 映射后端事件类型到前端期望格式
                if event_type == "text":
                    yield f"event: content\ndata: {json.dumps({'content': event.get('content', '')}, ensure_ascii=False)}\n\n"
                elif event_type == "text_discard":
                    yield f"event: text_discard\ndata: {json.dumps({}, ensure_ascii=False)}\n\n"
                elif event_type == "thinking":
                    yield f"event: thinking\ndata: {json.dumps({'content': event.get('content', '')}, ensure_ascii=False)}\n\n"
                elif event_type == "thinking_done":
                    yield f"event: thinking_done\ndata: {json.dumps({'content': ''}, ensure_ascii=False)}\n\n"
                elif event_type == "tool_call":
                    yield f"event: tool_call\ndata: {json.dumps({k: event.get(k) for k in ('call_id', 'tool', 'args', 'content') if event.get(k) is not None}, ensure_ascii=False)}\n\n"
                elif event_type == "tool_result":
                    yield f"event: tool_result\ndata: {json.dumps({k: event.get(k) for k in ('call_id', 'tool', 'result', 'rejected', 'content') if event.get(k) is not None}, ensure_ascii=False)}\n\n"
                elif event_type == "status":
                    yield f"event: status\ndata: {json.dumps({'status': event.get('status', ''), 'label': event.get('label', '处理中')}, ensure_ascii=False)}\n\n"
                elif event_type == "confirm_needed":
                    yield f"event: confirm_needed\ndata: {json.dumps({k: event.get(k) for k in ('call_id', 'tool', 'args', 'reason') if event.get(k) is not None}, ensure_ascii=False)}\n\n"
                elif event_type == "tool_blocked":
                    yield f"event: tool_blocked\ndata: {json.dumps({k: event.get(k) for k in ('tool', 'reason') if event.get(k) is not None}, ensure_ascii=False)}\n\n"
                elif event_type == "usage":
                    yield f"event: usage\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                elif event_type == "done":
                    yield f"event: done\ndata: {json.dumps({'content': event.get('content', '')}, ensure_ascii=False)}\n\n"
                    return
                elif event_type == "error":
                    yield f"event: error\ndata: {json.dumps({'content': event.get('content', '未知错误')}, ensure_ascii=False)}\n\n"
                    return
                # confirm_needed / tool_blocked 等暂不在直接流模式处理
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'content': str(exc)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
