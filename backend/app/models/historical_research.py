"""Research-only historical evidence. Never an execution price source."""
from sqlalchemy import Column, Integer, String, Text, DateTime, UniqueConstraint
from app.database import Base
from app.utils.time_utils import local_now


class HistoricalResearchProjection(Base):
    __tablename__ = "historical_research_projections"
    __table_args__ = (UniqueConstraint("run_id", "request_id", name="uq_historical_projection_request"),)
    id = Column(String(32), primary_key=True)
    run_id = Column(Integer, nullable=False, index=True)
    task_id = Column(Integer, nullable=False)
    request_id = Column(String(80), nullable=False)
    request_hash = Column(String(64), nullable=False)
    content_hash = Column(String(64), nullable=False)
    receipt_json = Column(Text, nullable=False)
    payload_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=local_now, nullable=False)


class HistoricalResearchAssessment(Base):
    __tablename__ = "historical_research_assessments"
    __table_args__ = (UniqueConstraint("projection_id", "stage", name="uq_historical_assessment_stage"),)
    id = Column(String(32), primary_key=True)
    projection_id = Column(String(32), nullable=False, index=True)
    stage = Column(String(20), nullable=False)
    request_id = Column(String(80), nullable=False)
    input_hash = Column(String(64), nullable=False)
    content_hash = Column(String(64), nullable=False)
    result_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=local_now, nullable=False)
