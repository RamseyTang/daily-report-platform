"""任务日志模型"""

from sqlalchemy import Column, Integer, BigInteger, String, DateTime, Text, ForeignKey
from sqlalchemy.sql import func
from app.database import Base


class TaskLog(Base):
    __tablename__ = "task_logs"

    # SQLite 的 autoincrement 只对 INTEGER 类型生效，故用 with_variant 降级
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True, autoincrement=True,
    )
    run_id = Column(Integer, ForeignKey("analysis_runs.id"), index=True, nullable=True)
    timestamp = Column(DateTime, server_default=func.now())
    level = Column(String(10))
    module = Column(String(50))
    message = Column(Text)
