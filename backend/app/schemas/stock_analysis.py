"""个股分析模型"""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel


class StockAnalysisRequest(BaseModel):
    code: str
    context: str = ""


class StockBasicInfo(BaseModel):
    code: str
    name: str = ""
    price: float = 0
    change_pct: float = 0
    pe: float = 0
    pb: float = 0
    mkt_cap: float = 0
    high_52w: Optional[float] = None
    low_52w: Optional[float] = None
    range_52w_quality: str = "untrusted_source"


class AIVerdict(BaseModel):
    recommendation: str = ""
    confidence: str = ""
    target_price: float = 0
    stop_loss: float = 0
    holding_period: str = ""
    core_logic: str = ""
    catalysts: List[str] = []
    risks: List[str] = []
    position_suggestion: str = ""


class StockAnalysisResponse(BaseModel):
    id: int = 0
    basic_info: StockBasicInfo = StockBasicInfo(code="")
    related_news: List[Dict[str, Any]] = []
    ai_verdict: Optional[AIVerdict] = None
    analysis_date: str = ""


class StockAnalysisHistoryItem(BaseModel):
    id: int
    code: str
    name: str = ""
    analysis_date: str
    recommendation: str = ""
    created_at: str = ""
