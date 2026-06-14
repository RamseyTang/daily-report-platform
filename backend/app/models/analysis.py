"""分析运行和结果模型"""

import json
from sqlalchemy import Column, Integer, BigInteger, String, Date, Float, DateTime, Text, ForeignKey
from sqlalchemy.types import TypeEngine  # noqa: F401
from sqlalchemy.sql import func
from app.database import Base


class AnalysisRun(Base):
    __tablename__ = "analysis_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_date = Column(Date, nullable=False)
    status = Column(String(20), default="pending")
    started_at = Column(DateTime)
    completed_at = Column(DateTime)
    total_news = Column(Integer)
    high_value_count = Column(Integer)
    mid_value_count = Column(Integer)
    pdf_path = Column(String(500))
    error_msg = Column(Text)
    trigger = Column(String(20), default="manual")


class AnalyzedNews(Base):
    __tablename__ = "analyzed_news"

    # SQLite 的 autoincrement 仅在 INTEGER 类型上工作，此处降级成 Integer
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True, autoincrement=True,
    )
    run_id = Column(Integer, ForeignKey("analysis_runs.id"), index=True)
    title = Column(Text, nullable=False)
    content = Column(Text)
    source = Column(String(50))
    pub_time = Column(DateTime)
    url = Column(Text)
    score = Column(Float, index=True)
    sector = Column(String(30))
    sentiment = Column(String(10))
    brief = Column(String(200))
    market_direction = Column(String(200))
    # 深度分析字段 (仅高价值)
    market_stance = Column(Text)
    facts = Column(Text)
    inference = Column(Text)
    core_logic = Column(Text)
    operation = Column(Text)
    risk = Column(Text)
    created_at = Column(DateTime, server_default=func.now())


class AISummary(Base):
    __tablename__ = "ai_summaries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, ForeignKey("analysis_runs.id"))
    summary_json = Column(Text)  # JSON string
    risks_json = Column(Text)
    operations_json = Column(Text)
    created_at = Column(DateTime, server_default=func.now())

    def get_summary(self):
        return json.loads(self.summary_json) if self.summary_json else []

    def get_risks(self):
        return json.loads(self.risks_json) if self.risks_json else []

    def get_operations(self):
        return json.loads(self.operations_json) if self.operations_json else []
