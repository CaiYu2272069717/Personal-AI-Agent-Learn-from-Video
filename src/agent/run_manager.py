"""与浏览器连接解耦的 Agent 后台运行管理器。"""

import asyncio
import json
import uuid
from contextlib import suppress
from typing import Dict, Optional

from .core import AgentCore
from ..database import Database


TERMINAL_STATUSES = {"completed", "failed", "cancelled"}


class AgentRunManager:
    def __init__(self, agent: AgentCore):
        self.agent = agent
        self._tasks: Dict[str, asyncio.Task] = {}

    async def start(
        self, message: str, conversation_id: int, history: list, user_message_id: int = 0
    ) -> str:
        run_id = uuid.uuid4().hex
        async with Database() as db:
            await db.execute(
                """INSERT INTO agent_runs
                       (id, conversation_id, user_message_id, status)
                   VALUES (?, ?, ?, 'queued')""",
                (run_id, conversation_id, user_message_id or None),
            )
            await db.commit()
        task = asyncio.create_task(
            self._run(run_id, message, conversation_id, history, user_message_id),
            name=f"agent-run-{run_id[:8]}",
        )
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))
        return run_id

    async def _set_status(self, run_id: str, status: str, error: str = ""):
        async with Database() as db:
            await db.execute(
                "UPDATE agent_runs SET status = ?, error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, error, run_id),
            )
            await db.commit()

    async def _record_event(self, run_id: str, event: dict):
        async with Database() as db:
            await db.execute(
                "INSERT INTO agent_run_events (run_id, event_json) VALUES (?, ?)",
                (run_id, json.dumps(event, ensure_ascii=False)),
            )
            await db.commit()

    async def _record_terminal_event(
        self, run_id: str, event: dict, status: str, error: str = ""
    ):
        """原子写入终止事件和状态，避免前端先看到完成但后端仍判定运行中。"""
        async with Database() as db:
            await db.execute(
                "INSERT INTO agent_run_events (run_id, event_json) VALUES (?, ?)",
                (run_id, json.dumps(event, ensure_ascii=False)),
            )
            await db.execute(
                "UPDATE agent_runs SET status = ?, error = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, error, run_id),
            )
            await db.commit()

    async def _run(
        self, run_id: str, message: str, conversation_id: int,
        history: list, user_message_id: int,
    ):
        await self._set_status(run_id, "running")
        # text 与 thinking 都是高频增量，逐 delta 写库会让一次回答产生上百条事件
        # （每条还要开一次连接）。这里按类型分开缓冲，到阈值或遇到其他事件再落盘。
        buffers = {"text": "", "thinking": ""}
        last_flush = asyncio.get_running_loop().time()
        terminal_event = ""

        async def flush(kind: str = ""):
            nonlocal last_flush
            for name in ((kind,) if kind else ("thinking", "text")):
                pending = buffers.get(name) or ""
                if not pending:
                    continue
                buffers[name] = ""
                # 事件持久化后由 SSE 端点按 ~0.1s 轮询批量下发，逐字切片不会带来更细腻的
                # 渐进渲染，只会为长回答累积延迟；仅当单段异常巨大时切成较大块。
                max_event = 4000
                while pending:
                    chunk, pending = pending[:max_event], pending[max_event:]
                    await self._record_event(run_id, {"type": name, "content": chunk})
            last_flush = asyncio.get_running_loop().time()

        async def buffer_stream_event(event: dict) -> bool:
            """缓冲 text/thinking 增量；返回 True 表示该事件已处理。"""
            kind = event.get("type")
            if kind not in buffers:
                return False
            buffers[kind] += event.get("content", "")
            now = asyncio.get_running_loop().time()
            if len(buffers[kind]) < 48 and now - last_flush < 0.12:
                return True
            await flush(kind)
            return True

        try:
            async for event in self.agent.chat(
                message, conversation_id, history, user_message_id=user_message_id
            ):
                if await buffer_stream_event(event):
                    continue
                if event.get("type") == "text_discard":
                    # 本轮临时正文（工具调用前言）需被丢弃：清空尚未刷新的缓冲，
                    # 再转发 text_discard 让前端清除已展示的这段临时文本。
                    buffers["text"] = ""
                    await flush("thinking")
                    await self._record_event(run_id, event)
                    continue
                await flush()
                if event.get("type") == "confirm_needed":
                    await self._set_status(run_id, "waiting")
                elif event.get("type") in {"text", "tool_call", "tool_result", "status"}:
                    await self._set_status(run_id, "running")
                if event.get("type") in {"done", "error"}:
                    terminal_event = event["type"]
                    status = "completed" if terminal_event == "done" else "failed"
                    error = "" if terminal_event == "done" else event.get("content", "Agent 运行失败")
                    await self._record_terminal_event(run_id, event, status, error)
                else:
                    await self._record_event(run_id, event)
            await flush()
            if not terminal_event:
                await self._set_status(run_id, "completed")
        except asyncio.CancelledError:
            await self._record_terminal_event(
                run_id, {"type": "cancelled", "content": "已停止生成"}, "cancelled"
            )
            raise
        except Exception as exc:
            await self._record_terminal_event(
                run_id, {"type": "error", "content": str(exc)}, "failed", str(exc)
            )

    async def cancel(self, run_id: str) -> bool:
        task = self._tasks.get(run_id)
        if not task or task.done():
            return False
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        return True

    def confirm(self, call_id: str, approved: bool) -> bool:
        return self.agent.resolve_confirmation(call_id, approved)

    async def shutdown(self):
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


_manager: Optional[AgentRunManager] = None


def get_run_manager(agent: AgentCore) -> AgentRunManager:
    global _manager
    if _manager is None or _manager.agent is not agent:
        _manager = AgentRunManager(agent)
    return _manager
