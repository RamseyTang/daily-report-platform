"""Pipeline 请求/响应模型"""

from typing import Optional, List
from pydantic import BaseModel


class PipelineRunRequest(BaseModel):
    trigger: str = "manual"


class PipelineRunResponse(BaseModel):
    task_id: str
    run_id: int
    status: str = "pending"


class PipelineStatusResponse(BaseModel):
    task_id: str
    run_id: int
    status: str
    current_step: Optional[str] = None
    progress: int = 0
    error_msg: Optional[str] = None


class PipelineHistoryItem(BaseModel):
    id: int
    run_date: str
    status: str
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    total_news: Optional[int] = None
    high_value_count: Optional[int] = None
    trigger: str = "manual"
