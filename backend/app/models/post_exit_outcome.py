"""卖出后反事实复盘模型。

用于回答一个独立问题：卖出/止损之后，标的是否很快反包到目标位，
从而暴露止损线过紧、卖出过早或触发条件不充分。
"""

from sqlalchemy import Column, Integer, String, Float, Date, DateTime, Boolean, Text, UniqueConstraint

from app.database import Base
from app.utils.time_utils import local_now


class PostExitOutcome(Base):
    __tablename__ = "post_exit_outcomes"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 来源：tracker_closed / tracker_reduce / live_trade
    source = Column(String(30), nullable=False, index=True)
    source_ref = Column(String(80), nullable=False, index=True)

    code = Column(String(20), nullable=False, index=True)
    name = Column(String(50))
    exit_date = Column(Date, nullable=False, index=True)
    exit_price = Column(Float, nullable=False)
    entry_price = Column(Float)
    target_price = Column(Float)
    stop_loss = Column(Float)
    quantity = Column(Integer)
    exit_type = Column(String(30), index=True)  # stop_loss / take_profit / sell_signal / manual_sell
    exit_reason = Column(Text)

    # 卖出后走势：正数代表“卖出后继续上涨”，负数代表“卖出后继续下跌”
    price_1d = Column(Float)
    price_3d = Column(Float)
    price_5d = Column(Float)
    price_10d = Column(Float)
    post_exit_pnl_1d = Column(Float)
    post_exit_pnl_3d = Column(Float)
    post_exit_pnl_5d = Column(Float)
    post_exit_pnl_10d = Column(Float)
    benchmark_name = Column(String(30))
    benchmark_quality = Column(String(20))
    benchmark_5d = Column(Float)
    benchmark_10d = Column(Float)
    excess_5d = Column(Float)
    excess_10d = Column(Float)

    post_exit_max_gain_pct = Column(Float)
    post_exit_max_loss_pct = Column(Float)
    exit_regret_pct = Column(Float)  # 卖出价到后续最高收盘价的幅度
    loss_avoided_pct = Column(Float) # 卖出后继续下跌的最大幅度（正数）
    envelope_source = Column(String(30))  # daily_high_low / mixed / close_only

    hit_target_after_exit = Column(Boolean, default=False)
    recovered_stop_after_exit = Column(Boolean, default=False)
    verdict = Column(String(40), index=True)  # exit_effective / stop_too_tight / sold_too_early / neutral / pending_data
    verdict_reason = Column(Text)

    last_calc_at = Column(DateTime)
    note = Column(Text)
    created_at = Column(DateTime, default=local_now)

    __table_args__ = (
        UniqueConstraint("source", "source_ref", name="uix_post_exit_source_ref"),
    )
