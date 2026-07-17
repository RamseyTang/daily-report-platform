"""系统配置模型"""

from sqlalchemy import Column, String, Text, DateTime
from app.database import Base
from app.utils.time_utils import local_now


class SystemConfig(Base):
    __tablename__ = "system_config"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)  # JSON string
    category = Column(String(30), index=True)
    description = Column(String(200))
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)
