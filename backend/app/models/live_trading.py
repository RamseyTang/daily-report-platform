"""实盘运营模拟账户模型

设计要点：
- 单账户模型（id 固定为 1），区别于持仓追踪的"百分比仓位 + 可超 100%"。
- 严格按本金计算：cash_balance + sum(holding 市值) = total_value，
  cash_balance 不允许为负 → 自然实现"最多满仓 100%"约束。
"""

from sqlalchemy import Boolean, Column, Integer, String, Float, DateTime, Text, ForeignKey, Index, text
from app.database import Base
from app.utils.time_utils import local_now


class LiveAccount(Base):
    __tablename__ = "live_accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), default="实盘模拟账户")
    initial_capital = Column(Float, nullable=False)
    cash_balance = Column(Float, nullable=False)
    strategy_profile = Column(Text)  # 用户长期有效的底仓/T仓纪律，供建议与复盘共用
    strategy_code = Column(String(10))
    core_quantity = Column(Integer, default=0, server_default="0", nullable=False)
    max_t_quantity = Column(Integer, default=0, server_default="0", nullable=False)
    economic_break_even = Column(Float)
    auto_execution_paused = Column(Boolean, nullable=False, default=True, server_default="1")
    auto_execution_version = Column(Integer, nullable=False, default=0, server_default="0")
    auto_execution_updated_at = Column(DateTime)
    auto_execution_reason = Column(Text)
    created_at = Column(DateTime, default=local_now)
    updated_at = Column(DateTime, default=local_now, onupdate=local_now)


class LiveHolding(Base):
    __tablename__ = "live_holdings"
    __table_args__ = (
        Index("uq_live_holding_account_code", "account_id", "code", unique=True),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey("live_accounts.id"), index=True, nullable=False)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    quantity = Column(Integer, nullable=False, default=0)        # 持仓股数
    avg_cost = Column(Float, nullable=False, default=0)          # 加权平均成本
    current_price = Column(Float)                                 # 最新价
    current_price_at = Column(DateTime)
    current_price_source = Column(String(50))
    last_updated = Column(DateTime, default=local_now, onupdate=local_now)


class LiveAutomationAudit(Base):
    """Append-only account automation control history; survives account resets."""
    __tablename__ = "live_automation_audit"
    __table_args__ = (Index("uq_live_automation_account_version", "account_id", "version", unique=True),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, nullable=False, index=True)
    version = Column(Integer, nullable=False)
    paused = Column(Boolean, nullable=False)
    reason = Column(Text, nullable=False)
    actor = Column(String(40), nullable=False)
    created_at = Column(DateTime, default=local_now, nullable=False)


class LiveAdvice(Base):
    """AI 实盘建议历史。

    每次生成建议都落一条，含策略思路（strategy_notes）。
    后续生成会把最近若干条思路喂给 AI，让它辩证判断"延续 / 转向"。
    """
    __tablename__ = "live_advices"
    __table_args__ = (
        Index("uq_live_advice_manual_task_id", "manual_task_id", unique=True),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey("live_accounts.id"), index=True, nullable=False)
    source = Column(String(20), default="manual")        # pipeline | manual
    summary = Column(Text)                                # 当次结论（80字以内）
    strategy_notes = Column(Text)                         # 完整策略思路（关键）
    continuity = Column(String(20))                       # continued | adjusted | pivoted | new
    continuity_reason = Column(Text)                      # 与前次思路的关系说明
    prior_advice_id = Column(Integer, ForeignKey("live_advices.id"))  # 参照的上一条
    actions_json = Column(Text)                           # 校验后的 actions 数组
    account_snapshot = Column(Text)                       # 当时账户快照 JSON（cash/total/pos%）
    run_id = Column(Integer)                              # 触发的 pipeline run（pipeline 来源时填）
    manual_task_id = Column(Integer)
    raw_response = Column(Text)                           # AI 原始返回，便于排查
    # 第三批：连续性补强——AI 主动列出"前期判断中已被验证 / 已被打脸"的论点
    # 都是 JSON list[str]，可空；前端用红绿徽章展示。
    verified_conditions = Column(Text)
    invalidated_conditions = Column(Text)
    created_at = Column(DateTime, default=local_now, index=True)


class LiveTrade(Base):
    __tablename__ = "live_trades"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey("live_accounts.id"), index=True, nullable=False)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    action = Column(String(10), nullable=False)   # buy | sell
    price = Column(Float, nullable=False)
    quantity = Column(Integer, nullable=False)
    amount = Column(Float, nullable=False)        # price * quantity
    realized_pnl = Column(Float)                  # 卖出时记录本笔已实现盈亏
    fees = Column(Float)                          # 费用未知时必须为 NULL，不能伪装为 0
    slippage = Column(Float)                      # 可核验滑点金额；未知时为 NULL
    strategy_bucket = Column(String(20))          # core | t | mixed | unclassified
    t_matched_quantity = Column(Integer)          # 本笔纳入 T 配对的股数
    t_cycle_id = Column(String(80), index=True)
    reason = Column(Text)
    source = Column(String(20), default="manual") # manual | ai
    traded_at = Column(DateTime, default=local_now)


class LiveTriggerCandidate(Base):
    """实盘运营待触发买入池。

    tracker buy 先落到这里，盘中监控只轮询这些 code；条件满足后再写
    LiveTrade/LiveHolding，避免“推荐即成交”高估真实可执行性。
    """
    __tablename__ = "live_trigger_candidates"
    __table_args__ = (
        Index(
            "uq_live_candidate_account_tracker_item",
            "account_id",
            "tracker_item_id",
            unique=True,
            sqlite_where=text("tracker_item_id IS NOT NULL AND tracker_item_id <> ''"),
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey("live_accounts.id"), index=True, nullable=False)
    run_id = Column(Integer, index=True)
    tracker_item_id = Column(String(80), index=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    ref_price = Column(Float)
    target_price = Column(Float)
    stop_loss = Column(Float)
    position_size = Column(String(20))
    is_add_position = Column(Boolean, default=False, server_default="0", nullable=False)
    position_semantics_known = Column(Boolean, default=True, server_default="1", nullable=False)
    account_epoch = Column(DateTime)
    evidence_level = Column(String(20), nullable=False, default="unknown", server_default="unknown")
    execution_constraints_json = Column(Text)
    execution_constraints_version = Column(Integer, nullable=False, default=0, server_default="0")
    holding_type = Column(String(20))
    reason = Column(Text)
    catalyst = Column(Text)
    trigger_condition = Column(Text)
    invalidate_condition = Column(Text)
    trigger_rule_json = Column(Text)       # 结构化触发规则，文本条件只做展示/兜底
    lifecycle_status = Column(String(30))  # watching | price_deviated | blocked | archived | triggered
    lifecycle_reason = Column(Text)
    last_eval_json = Column(Text)
    max_active_days = Column(Integer, default=21)
    candidate_valid_days = Column(Integer, default=21)
    status = Column(String(20), default="pending", index=True)  # pending | triggered | archived | blocked
    last_price = Column(Float)
    last_change_pct = Column(Float)
    last_volume_ratio = Column(Float)
    last_checked_at = Column(DateTime)
    trigger_reason = Column(Text)
    archive_reason = Column(Text)
    live_trade_id = Column(Integer, ForeignKey("live_trades.id"))
    created_at = Column(DateTime, default=local_now, index=True)
    triggered_at = Column(DateTime)
    archived_at = Column(DateTime)


class LiveQuoteSample(Base):
    """分钟监控采样行情。

    只保存待触发池轮询到的少量候选股价格，用于跨重启延续“观察 N 分钟不破”
    这类确认条件；不是全市场分钟线。
    """
    __tablename__ = "live_quote_samples"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    price = Column(Float, nullable=False)
    change_pct = Column(Float)
    volume = Column(Float)
    source = Column(String(30), default="trigger_monitor")
    sampled_at = Column(DateTime, default=local_now, index=True)
    quote_at = Column(DateTime, nullable=True)


class LiveNotificationOutbox(Base):
    """Durable per-webhook at-least-once delivery state for trigger notifications."""
    __tablename__ = "live_notification_outbox"
    __table_args__ = (
        Index("uq_live_notification_event_target", "event_key", "target_key", unique=True),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_key = Column(String(64), nullable=False)
    target_key = Column(String(64), nullable=False)
    target_index = Column(Integer, nullable=False)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="pending", index=True)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text)
    created_at = Column(DateTime, default=local_now, index=True)
    sent_at = Column(DateTime)
