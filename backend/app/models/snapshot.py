"""股票快照和市场指数模型"""

from sqlalchemy import Boolean, Column, Integer, BigInteger, String, Date, Float, DateTime, UniqueConstraint
from app.database import Base
from app.utils.time_utils import local_now


class StockSnapshot(Base):
    __tablename__ = "stock_snapshots"

    # 注意：SQLite 的 AUTOINCREMENT 只在列类型恰好是 "INTEGER" 时生效
    # （rowid 别名机制），BigInteger 会渲染成 BIGINT，导致 id 无法自动分配。
    # 用 with_variant 让 SQLite 降级成 Integer，MySQL/PG 仍保持 BIGINT。
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True, autoincrement=True,
    )
    date = Column(Date, nullable=False, index=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    price = Column(Float)
    change_pct = Column(Float)
    volume = Column(BigInteger)
    turnover = Column(Float)
    mkt_cap = Column(Float)
    pe = Column(Float)
    pb = Column(Float)
    high_52w = Column(Float)
    low_52w = Column(Float)
    quote_at = Column(DateTime)
    captured_at = Column(DateTime, default=local_now)
    source = Column(String(50), default="")
    market_phase = Column(String(20), default="unknown")
    is_final = Column(Boolean, default=False)
    created_at = Column(DateTime, default=local_now)

    __table_args__ = (UniqueConstraint("date", "code", name="uix_snapshot_date_code"),)


class DailyIndex(Base):
    __tablename__ = "daily_indices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    date = Column(Date, nullable=False)
    index_name = Column(String(20), nullable=False)
    price = Column(Float)
    change_pct = Column(Float)
    volume = Column(BigInteger)
    amount = Column(Float)
    quote_at = Column(DateTime)
    captured_at = Column(DateTime, default=local_now)
    source = Column(String(50), default="")
    market_phase = Column(String(20), default="unknown")
    is_final = Column(Boolean, default=False)

    __table_args__ = (UniqueConstraint("date", "index_name", name="uix_index_date_name"),)
