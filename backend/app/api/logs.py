"""日志 API + SSE 流"""

import json
import asyncio
from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.database import get_db
from app.models.task_log import TaskLog
from app.utils.log_handler import log_queue
from app.schemas.common import ApiResponse
from app.utils.auth import require_admin, require_admin_header_or_query

router = APIRouter(prefix="/api/logs", tags=["Logs"])


@router.get("", dependencies=[Depends(require_admin)])
def get_logs(
    run_id: int = None,
    level: str = None,
    keyword: str = None,
    page: int = 1,
    page_size: int = 100,
    db: Session = Depends(get_db),
):
    """获取日志列表"""
    query = db.query(TaskLog)
    if run_id:
        query = query.filter(TaskLog.run_id == run_id)
    if level:
        query = query.filter(TaskLog.level == level.upper())
    if keyword:
        query = query.filter(TaskLog.message.contains(keyword))

    total = query.count()
    items = query.order_by(desc(TaskLog.timestamp)).offset(
        (page - 1) * page_size
    ).limit(page_size).all()

    logs = [{
        "id": log.id,
        "run_id": log.run_id,
        "timestamp": str(log.timestamp),
        "level": log.level,
        "module": log.module,
        "message": log.message,
    } for log in items]

    return ApiResponse(data={"items": logs, "total": total})


@router.get("/stream", dependencies=[Depends(require_admin_header_or_query)])
async def stream_logs():
    """SSE 实时日志流"""
    async def event_generator():
        while True:
            try:
                # 非阻塞获取队列消息
                log_entry = log_queue.get_nowait()
                yield f"data: {json.dumps(log_entry, ensure_ascii=False)}\n\n"
            except Exception:
                # 队列空时等待
                await asyncio.sleep(0.5)
                yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
