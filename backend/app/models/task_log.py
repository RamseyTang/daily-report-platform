"""任务日志模型"""

from sqlalchemy import Column, Integer, BigInteger, String, DateTime, Text, ForeignKey
from app.database import Base
from app.utils.time_utils import local_now


class TaskLog(Base):
    __tablename__ = "task_logs"

    # SQLite 的 autoincrement 只对 INTEGER 类型生效，故用 with_variant 降级
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True, autoincrement=True,
    )
    run_id = Column(Integer, ForeignKey("analysis_runs.id"), index=True, nullable=True)
    timestamp = Column(DateTime, default=local_now)
    level = Column(String(10))
    module = Column(String(50))
    message = Column(Text)
