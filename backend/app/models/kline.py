"""股票日 K 线本地缓存模型。"""

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from app.database import Base


class StockKline(Base):
    __tablename__ = "stock_klines"

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    date = Column(Date, nullable=False, index=True)
    year = Column(Integer, nullable=False, index=True)
    open = Column(Float)
    high = Column(Float)
    low = Column(Float)
    close = Column(Float)
    volume = Column(BigInteger)
    change_pct = Column(Float)
    source = Column(String(50), default="legacy_stock_universe")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("date", "code", name="uix_kline_date_code"),)
