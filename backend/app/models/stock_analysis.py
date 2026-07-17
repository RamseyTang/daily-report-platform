"""个股分析模型"""

from sqlalchemy import Column, Integer, String, Date, DateTime, Text
from app.database import Base
from app.utils.time_utils import local_now


class StockAnalysis(Base):
    __tablename__ = "stock_analyses"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    analysis_date = Column(Date, nullable=False)
    request_context = Column(Text)
    ai_result = Column(Text)  # JSON string
    related_news = Column(Text)  # JSON string
    snapshot_data = Column(Text)  # JSON string
    market_snapshot_date = Column(Date)
    quote_at = Column(DateTime)
    price_source = Column(String(50))
    factor_date = Column(Date)
    news_window_end = Column(DateTime)
    created_at = Column(DateTime, default=local_now)


class Recommendation(Base):
    __tablename__ = "recommendations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, index=True)
    rec_type = Column(String(10), nullable=False)
    code = Column(String(10))
    name = Column(String(50))
    rec_json = Column(Text)  # JSON string
    created_at = Column(DateTime, default=local_now)
