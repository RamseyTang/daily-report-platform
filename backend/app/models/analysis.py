"""分析运行和结果模型"""

import json
from sqlalchemy import Column, Integer, BigInteger, String, Date, Float, DateTime, Text, ForeignKey, UniqueConstraint
from sqlalchemy.types import TypeEngine  # noqa: F401
from app.database import Base
from app.utils.time_utils import local_now


class AnalysisRun(Base):
    __tablename__ = "analysis_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_date = Column(Date, nullable=False)
    # 行情/指数实际落库日期。非交易日运行时，run_date 是触发日，
    # market_snapshot_date 是最近交易日，避免后续各模块各自推断。
    market_snapshot_date = Column(Date)
    status = Column(String(20), default="pending")
    started_at = Column(DateTime)
    completed_at = Column(DateTime)
    total_news = Column(Integer)
    high_value_count = Column(Integer)
    mid_value_count = Column(Integer)
    high_value_threshold = Column(Float)
    mid_value_threshold = Column(Float)
    pdf_path = Column(String(500))
    error_msg = Column(Text)
    trigger = Column(String(20), default="manual")
    strategy_version = Column(String(80))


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
    source_type = Column(String(40))
    trust_level = Column(String(20))
    merged_sources = Column(Text)  # JSON list，保留跨渠道交叉验证证据
    source_count = Column(Integer, default=1)
    pub_time = Column(DateTime)
    url = Column(Text)
    score = Column(Float, index=True)
    scoring_metadata_json = Column(Text)  # Frozen index, terminal status and evidence/block binding.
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
    created_at = Column(DateTime, default=local_now)


class ScoringReviewBlock(Base):
    __tablename__ = "scoring_review_blocks"
    __table_args__ = (UniqueConstraint("task_id", "news_index", "source_hash", name="uq_scoring_review_source"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, ForeignKey("analysis_runs.id"), nullable=False, index=True)
    task_id = Column(Integer, ForeignKey("manual_ai_tasks.id"), nullable=False)
    input_hash = Column(String(64), nullable=False)
    news_index = Column(Integer, nullable=False)
    source_hash = Column(String(64), nullable=False)
    source_json = Column(Text, nullable=False)
    reason = Column(Text, nullable=False)
    decision_block = Column(Text, nullable=False)
    evidence_attempt_json = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="blocked", index=True)
    resolved_by_task_id = Column(Integer, ForeignKey("manual_ai_tasks.id"))
    resolution_json = Column(Text)
    created_at = Column(DateTime, default=local_now)
    resolved_at = Column(DateTime)


class AISummary(Base):
    __tablename__ = "ai_summaries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, ForeignKey("analysis_runs.id"))
    summary_json = Column(Text)  # JSON string
    risks_json = Column(Text)
    operations_json = Column(Text)
    created_at = Column(DateTime, default=local_now)

    def get_summary(self):
        return json.loads(self.summary_json) if self.summary_json else []

    def get_risks(self):
        return json.loads(self.risks_json) if self.risks_json else []

    def get_operations(self):
        return json.loads(self.operations_json) if self.operations_json else []
