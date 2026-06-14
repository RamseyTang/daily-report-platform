"""Dashboard 数据模型"""

from typing import List, Optional
from pydantic import BaseModel


class IndexData(BaseModel):
    name: str
    price: float = 0
    change_pct: float = 0


class PipelineStatusData(BaseModel):
    last_run_date: Optional[str] = None
    last_run_status: Optional[str] = None
    is_running: bool = False
    task_id: Optional[str] = None


class NewsItem(BaseModel):
    title: str
    score: float = 0
    sector: str = ""
    sentiment: str = ""
    source: str = ""
    pub_time: Optional[str] = None


class RecommendationItem(BaseModel):
    code: str
    name: str
    entry_price: float = 0
    target_price: float = 0
    stop_loss: float = 0
    position_size: str = ""
    reason: str = ""
    rec_type: str = "buy"


class PositionItem(BaseModel):
    code: str
    name: str
    entry_price: float = 0
    current_price: float = 0
    unrealized_pnl: float = 0
    days_held: int = 0
    position_size: str = ""
    status: str = "open"


class DashboardData(BaseModel):
    indices: List[IndexData] = []
    pipeline_status: PipelineStatusData = PipelineStatusData()
    top_news: List[NewsItem] = []
    recommendations: List[RecommendationItem] = []
    positions: List[PositionItem] = []
    stats: dict = {}
