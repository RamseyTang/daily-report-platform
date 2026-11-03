"""Portfolio-level forward shadow tracking (record only; no orders, no notifications)."""

from sqlalchemy import Column, Float, Integer, String, Text, UniqueConstraint, DateTime

from app.database import Base
from app.utils.time_utils import local_now


class ShadowCandidatePool(Base):
    """Frozen per-signal-day candidate pool (inputs to quant_topn). Written once, never rewritten."""
    __tablename__ = "shadow_candidate_pools"
    __table_args__ = (UniqueConstraint("market_date", name="uq_shadow_pool_market_date"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    market_date = Column(String(10), nullable=False, index=True)
    run_id = Column(Integer, nullable=True)
    source = Column(String(32), nullable=False)  # live_hook | reconstructed
    payload_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=local_now)


class ShadowPortfolioEvent(Base):
    """Hypothetical signals/fills/exits per variant (derived; recomputed from frozen pools + klines)."""
    __tablename__ = "shadow_portfolio_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    engine_version = Column(String(40), nullable=False, index=True)
    variant = Column(String(40), nullable=False, index=True)
    trade_date = Column(String(10), nullable=False, index=True)
    code = Column(String(10), nullable=False)
    name = Column(String(40), default="")
    action = Column(String(16), nullable=False)  # signal|fill|exit|expire|cancel
    price = Column(Float)
    quantity = Column(Integer)
    amount = Column(Float)
    fees = Column(Float)
    pnl = Column(Float)
    pnl_pct = Column(Float)
    reason = Column(String(200), default="")
    created_at = Column(DateTime, default=local_now)


class ShadowPortfolioDaily(Base):
    __tablename__ = "shadow_portfolio_daily"
    __table_args__ = (UniqueConstraint("engine_version", "variant", "trade_date", name="uq_shadow_daily"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    engine_version = Column(String(40), nullable=False, index=True)
    variant = Column(String(40), nullable=False, index=True)
    trade_date = Column(String(10), nullable=False, index=True)
    cash = Column(Float)
    market_value = Column(Float)
    equity = Column(Float)
    return_pct = Column(Float)
    open_count = Column(Integer)
    pending_count = Column(Integer)
    closed_trades = Column(Integer)
    wins = Column(Integer)
    realized_pnl = Column(Float)
    fees_total = Column(Float)
    regime_favorable = Column(Integer)
    slots = Column(Integer)
    pool_source = Column(String(32), default="")
    created_at = Column(DateTime, default=local_now)


class ShadowSignalOutcome(Base):
    """信号级：每日通过技术入场规则的候选（不论槽位/环境）及其 5/10 日前向净收益（派生，可重算）。"""
    __tablename__ = "shadow_signal_outcomes"
    __table_args__ = (UniqueConstraint("engine_version", "market_date", "code", name="uq_shadow_signal"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    engine_version = Column(String(40), nullable=False, index=True)
    market_date = Column(String(10), nullable=False, index=True)
    code = Column(String(10), nullable=False)
    name = Column(String(40), default="")
    news_score = Column(Float)
    regime_favorable = Column(Integer)
    quant_score = Column(Float)
    buy_price = Column(Float)
    valid_until = Column(String(10))
    fill_date = Column(String(10))
    fill_price = Column(Float)
    limit_status = Column(String(16))  # pending|filled|unfilled
    ret5_limit = Column(Float)
    ret10_limit = Column(Float)
    open_date = Column(String(10))
    open_price = Column(Float)
    ret5_open = Column(Float)
    ret10_open = Column(Float)
    created_at = Column(DateTime, default=local_now)
