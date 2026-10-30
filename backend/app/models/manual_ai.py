"""手动 AI 任务模型。

用于把 DeepSeek/API 分析点切换成“人工/外部助手输出 JSON，再由系统入库”。
默认业务仍走 API；只有配置为 manual 时才创建这些任务。
"""

from sqlalchemy import Column, Integer, String, Text, DateTime, Boolean, UniqueConstraint

from app.database import Base
from app.utils.time_utils import local_now


class ManualAITask(Base):
    __tablename__ = "manual_ai_tasks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_type = Column(String(40), nullable=False, index=True)
    run_id = Column(Integer, index=True)
    status = Column(String(20), nullable=False, default="pending", index=True)
    input_ref = Column(Text)
    input_json = Column(Text)
    output_json = Column(Text)
    result_ref = Column(Text)
    apply_token = Column(String(64), index=True)
    applying_at = Column(DateTime)
    notification_state = Column(String(20), nullable=False, default="pending")
    schema_version = Column(Integer, nullable=False, default=1)
    error_msg = Column(Text)
    created_at = Column(DateTime, default=local_now, index=True)
    submitted_at = Column(DateTime)
    applied_at = Column(DateTime)


class ManualReportBatch(Base):
    """One immutable, reviewed report snapshot per applied task."""
    __tablename__ = "manual_report_batches"
    id = Column(String(32), primary_key=True)
    task_id = Column(Integer, nullable=False, unique=True, index=True)
    prepare_request_id = Column(String(80), nullable=False)
    reason = Column(Text, nullable=False)
    original_state = Column(String(20), nullable=False)
    title = Column(String(200), nullable=False)
    content_hash = Column(String(64), nullable=False)
    source_hash = Column(String(64), nullable=False)
    chunks_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=local_now, nullable=False)


class ManualReportReceipt(Base):
    __tablename__ = "manual_report_receipts"
    __table_args__ = (UniqueConstraint("batch_id", "target_key", "chunk_index", name="uq_manual_report_target_chunk"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(32), nullable=False, index=True)
    target_key = Column(String(64), nullable=False)
    chunk_index = Column(Integer, nullable=False)
    content_hash = Column(String(64), nullable=False)
    state = Column(String(20), nullable=False, default="prepared")
    last_error_code = Column(String(80))
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)


class ManualReportSendRequest(Base):
    __tablename__ = "manual_report_send_requests"
    __table_args__ = (UniqueConstraint("batch_id", "request_id", name="uq_manual_report_send_request"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(32), nullable=False, index=True)
    request_id = Column(String(80), nullable=False)
    confirm_unknown = Column(Boolean, nullable=False, default=False)
    reason = Column(Text, nullable=False)
    created_at = Column(DateTime, default=local_now, nullable=False)


class ManualReportAttempt(Base):
    """Every uncertain attempt remains auditable when an explicit retry is made."""
    __tablename__ = "manual_report_attempts"
    __table_args__ = (UniqueConstraint("receipt_id", "attempt_number", name="uq_manual_report_attempt"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    receipt_id = Column(Integer, nullable=False, index=True)
    send_request_id = Column(Integer, nullable=False)
    attempt_number = Column(Integer, nullable=False)
    state = Column(String(20), nullable=False)
    error_code = Column(String(80))
    created_at = Column(DateTime, default=local_now, nullable=False)
    completed_at = Column(DateTime)
