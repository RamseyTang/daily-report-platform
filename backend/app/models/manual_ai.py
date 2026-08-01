"""手动 AI 任务模型。

用于把 DeepSeek/API 分析点切换成“人工/外部助手输出 JSON，再由系统入库”。
默认业务仍走 API；只有配置为 manual 时才创建这些任务。
"""

from sqlalchemy import Column, Integer, String, Text, DateTime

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
