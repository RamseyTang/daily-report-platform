"""股票日 K 线本地缓存模型。"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    UniqueConstraint,
)

from app.database import Base
from app.utils.time_utils import local_now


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
    adjustment_basis = Column(String(20), nullable=False, default="legacy_unknown", index=True)
    source_dataset_version = Column(String(80), nullable=False, default="legacy_v1", index=True)
    is_active = Column(Boolean, nullable=False, default=False, index=True)
    short_history_verified = Column(Boolean, nullable=False, default=False)
    verified_listing_date = Column(Date)
    verification_source = Column(String(50))
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)

    __table_args__ = (
        Index("ix_stock_klines_active_code_date", "is_active", "code", "date"),
        UniqueConstraint(
            "date",
            "code",
            "adjustment_basis",
            "source_dataset_version",
            name="uix_kline_date_code_dataset",
        ),
    )
