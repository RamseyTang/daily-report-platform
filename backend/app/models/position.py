"""持仓和待买区模型"""

from sqlalchemy import Boolean, Column, Integer, String, Date, Float, DateTime, Text
from app.database import Base
from app.utils.time_utils import local_now


class Position(Base):
    __tablename__ = "positions"

    id = Column(String(50), primary_key=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    entry_price = Column(Float)
    entry_date = Column(Date)
    report_date = Column(Date)
    reason = Column(Text)
    news_title = Column(Text)
    target_price = Column(Float)
    stop_loss = Column(Float)
    position_size = Column(String(20))
    holding_type = Column(String(20))
    horizon = Column(String(20), index=True)
    planned_min_trading_days = Column(Integer)
    planned_max_trading_days = Column(Integer)
    review_interval_trading_days = Column(Integer)
    hard_stop_loss = Column(Float)
    soft_stop_loss = Column(Float)
    thesis_invalidation = Column(Text)
    max_total_position_pct = Column(Float)
    status = Column(String(20), default="open", index=True)
    current_price = Column(Float)
    current_price_at = Column(DateTime)
    current_price_source = Column(String(50))
    highest_price = Column(Float)
    unrealized_pnl = Column(Float)
    days_held = Column(Integer, default=0)
    last_updated = Column(Date)
    exit_price = Column(Float)
    exit_date = Column(Date)
    exit_reason = Column(Text)
    exit_reason_category = Column(String(30), index=True)
    actual_trading_days = Column(Integer)
    premature_exit = Column(Boolean, default=False)
    realized_pnl = Column(Float)
    # realized_pnl is the position-weighted return for the whole lifecycle.
    # simple_exit_pnl preserves the final tail exit's standalone return.
    simple_exit_pnl = Column(Float)
    initial_position_pct = Column(Float)
    closed_position_weight_pct = Column(Float)
    realized_account_contribution_pct = Column(Float)
    performance_confidence = Column(String(20))
    performance_basis = Column(String(30))
    add_position_notes = Column(Text)  # JSON string  [{date, reason, size, action:"add"|"reduce"}]
    sector = Column(String(30))        # 所属板块（从 AnalyzedNews 匹配）
    source_watchlist_item_id = Column(String(80), index=True)  # 由待触发池买入时的源候选 id
    evidence_level = Column(String(20))  # S1/S2/S3，保留建仓时证据口径
    entry_trigger_type = Column(String(40))  # breakout/pullback/technical/text 等
    strategy_version = Column(String(80))
    created_at = Column(DateTime, default=local_now)


# 注：原有的 Watchlist ORM 模型已删除。
# watchlist / pending_sells 的唯一数据源是 legacy/data/positions.json（tracker JSON），
# 由 legacy.tracker.position_tracker 维护，/api/positions/watchlist 直接读 JSON。
# 原 watchlist 表在库里存在但始终为空，保留文件只为提醒此设计决策。
