"""持仓和待买区模型"""

from sqlalchemy import Column, Integer, String, Date, Float, DateTime, Text
from sqlalchemy.sql import func
from app.database import Base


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
    status = Column(String(20), default="open", index=True)
    current_price = Column(Float)
    highest_price = Column(Float)
    unrealized_pnl = Column(Float)
    days_held = Column(Integer, default=0)
    last_updated = Column(Date)
    exit_price = Column(Float)
    exit_date = Column(Date)
    exit_reason = Column(Text)
    realized_pnl = Column(Float)
    add_position_notes = Column(Text)  # JSON string  [{date, reason, size, action:"add"|"reduce"}]
    sector = Column(String(30))        # 所属板块（从 AnalyzedNews 匹配）
    source_watchlist_item_id = Column(String(80), index=True)  # 由待触发池买入时的源候选 id
    created_at = Column(DateTime, server_default=func.now())


# 注：原有的 Watchlist ORM 模型已删除。
# watchlist / pending_sells 的唯一数据源是 legacy/data/positions.json（tracker JSON），
# 由 legacy.tracker.position_tracker 维护，/api/positions/watchlist 直接读 JSON。
# 原 watchlist 表在库里存在但始终为空，保留文件只为提醒此设计决策。
