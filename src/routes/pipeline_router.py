"""流水线任务 API 路由"""

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Optional
import json
import asyncio

from ..pipeline import get_pipeline, Stage
from ..database import Database

router = APIRouter(prefix="/pipeline", tags=["pipeline"])


class SubmitRequest(BaseModel):
    url: str = ""
    text: str = ""
    file_path: str = ""
    mode: str = "auto"
    exit_stage: int = 7
    template: str = "knowledge"


def _extract_url_from_share_text(raw: str) -> str:
    """从抖音/B站等带文案的分享内容中正则提取首个有效网址。"""
    import re
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.search(r"https?://[^\s<>\"'\]）)，。；;！？!]+", s)
    if m:
        return m.group(0).rstrip("/.,;:!?，。；：！？")
    return s


@router.post("/submit")
async def submit_task(req: SubmitRequest):
    """提交处理任务"""
    pipeline = get_pipeline()
    raw_input = (req.url or req.text or "").strip()
    cleaned_url = _extract_url_from_share_text(raw_input)
    task_id = await pipeline.submit(
        input_text=cleaned_url,
        input_file=req.file_path,
        mode=req.mode,
        exit_stage=req.exit_stage,
        template=req.template,
    )
    return {"status": "ok", "task_id": task_id, "url": cleaned_url}


def _enrich_task_row(row_dict: dict) -> dict:
    """从 input_data JSON 中提取可读的 input_text 供前端展示任务标题/链接。"""
    raw = row_dict.get("input_data") or ""
    input_text = ""
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                input_text = str(parsed.get("text") or parsed.get("input_text") or parsed.get("url") or parsed.get("file") or parsed.get("input_file") or "").strip()
        except Exception:
            input_text = raw.strip()
    row_dict["input_text"] = input_text
    return row_dict


@router.get("/tasks")
async def list_tasks():
    """获取任务列表（附带已入库条目的标题/类型，便于前端展示后台进度）"""
    async with Database() as db:
        cursor = await db.execute(
            """SELECT t.*, i.title AS item_title, i.source AS item_source
               FROM tasks t
               LEFT JOIN items i ON t.item_id = i.id
               ORDER BY t.created_at DESC LIMIT 30"""
        )
        rows = await cursor.fetchall()
        tasks = [_enrich_task_row(dict(r)) for r in rows]
    return {"tasks": tasks}


@router.get("/tasks/{task_id}")
async def get_task(task_id: int):
    """获取单个任务状态"""
    async with Database() as db:
        cursor = await db.execute(
            """SELECT t.*, i.title AS item_title, i.source AS item_source
               FROM tasks t
               LEFT JOIN items i ON t.item_id = i.id
               WHERE t.id = ?""",
            (task_id,),
        )
        row = await cursor.fetchone()
    if not row:
        return {"task_id": task_id, "status": "not_found"}
    return _enrich_task_row(dict(row))


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: int):
    """取消排队中或运行中的后台任务"""
    pipeline = get_pipeline()
    return await pipeline.cancel(task_id)


@router.get("/tasks/{task_id}/stream")
async def stream_task_progress(task_id: int):
    """SSE 流式推送任务进度（含已跳过阶段检测，便于图文/字幕直出准确展示）"""
    async def event_generator():
        prev_stage = 0
        visited_stages: list[int] = []
        while True:
            async with Database() as db:
                cursor = await db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
                row = await cursor.fetchone()

            if not row:
                yield f"data: {json.dumps({'type': 'error', 'message': 'task not found'})}\n\n"
                break

            task = dict(row)
            cur = int(task.get("current_stage") or 0)
            if cur != prev_stage:
                prev_stage = cur
                if cur > 0 and cur not in visited_stages:
                    visited_stages.append(cur)
                stage_name = Stage(cur).name if cur > 0 else "queued"
                payload = {
                    "type": "progress",
                    "stage": cur,
                    "stage_name": stage_name,
                    "status": task["status"],
                    "visited_stages": visited_stages,
                }
                yield f"data: {json.dumps(payload)}\n\n"

            if task["status"] in ("completed", "failed", "cancelled"):
                yield f"data: {json.dumps({'type': 'done', 'status': task['status'], 'error': task.get('error', ''), 'visited_stages': visited_stages, 'item_id': task.get('item_id')})}\n\n"
                break

            await asyncio.sleep(1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
    )
