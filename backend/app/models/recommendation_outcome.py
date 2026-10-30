"""
推荐结果复盘模型

每条 buy/sell/hold/reduce 推荐生成时落一行 outcome（pnl 列暂空）。
buy 推荐进入待触发池时先记录为 pending，只有匹配到真实建仓后才开始回填交易收益。
随后由 outcome_backfill 服务在 1/3/5/10 个交易日后从 StockSnapshot 回填实际收益，
用于计算命中率、归因分析等业务指标。

设计原则：
- 不动 Recommendation 表（主推荐列已经在那里），用 rec_id 外键挂上来
- pnl_*d 列允许为空，由后台任务异步填充
- 索引覆盖最常见的查询：按时间窗口、按板块、按 rec_type、按模型聚合
"""

from sqlalchemy import (
    Column, Integer, String, Float, Date, DateTime, Boolean, Text,
)
from app.database import Base
from app.utils.time_utils import local_now


class RecommendationOutcome(Base):
    __tablename__ = "recommendation_outcomes"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # ── 来源关联 ──
    rec_id   = Column(Integer, index=True)            # → recommendations.id（不强制 FK：跨表删除时不级联，保留历史快照）
    run_id   = Column(Integer, index=True)
    code     = Column(String(20), index=True)
    name     = Column(String(50))
    rec_type = Column(String(20), index=True)         # buy / sell / hold / reduce
    rec_date = Column(Date, index=True)               # 推荐当日
    market_data_date = Column(Date)
    effective_date = Column(Date)
    evaluation_price_source = Column(String(50))

    # ── 推荐时的关键参数（冻结快照，便于将来归因）──
    entry_price  = Column(Float)
    target_price = Column(Float)
    stop_loss    = Column(Float)
    sector       = Column(String(50), index=True)
    holding_type = Column(String(50))                 # 中线3-6月 / 短线 等

    # ── 执行口径（buy 待触发时不能提前计算交易盈亏）──
    execution_status = Column(String(20), default="signal", index=True)  # signal / pending / executed / skipped
    execution_date   = Column(Date, nullable=True)
    execution_price  = Column(Float, nullable=True)
    execution_source = Column(String(50))
    candidate_status = Column(String(30), index=True)   # accepted / skipped_* / signal
    skip_reason      = Column(Text)
    watchlist_item_id = Column(String(80), index=True)
    position_id       = Column(String(50), index=True)
    live_candidate_id = Column(Integer, index=True)
    live_trade_id     = Column(Integer, index=True)
    # Tracker execution fields above remain the performance source of truth.
    # Live simulation has an independent audit state and never overwrites them.
    live_execution_status = Column(String(20), index=True)
    live_execution_date   = Column(Date, nullable=True)
    live_execution_price  = Column(Float, nullable=True)
    live_execution_source = Column(String(50))

    # ── 当时的系统配置快照（模型/阈值归因）──
    model_name      = Column(String(80))
    high_threshold  = Column(Float)
    mid_threshold   = Column(Float)
    strategy_version = Column(String(120), index=True)

    # ── 市场基准与超额收益（与 pnl 窗口一一对应）──
    benchmark_name = Column(String(30))
    benchmark_quality = Column(String(30))  # verified / partial / anomalous / missing
    benchmark_1d = Column(Float, nullable=True)
    benchmark_3d = Column(Float, nullable=True)
    benchmark_5d = Column(Float, nullable=True)
    benchmark_10d = Column(Float, nullable=True)
    excess_1d = Column(Float, nullable=True)
    excess_3d = Column(Float, nullable=True)
    excess_5d = Column(Float, nullable=True)
    excess_10d = Column(Float, nullable=True)

    # ── 信号源关键词（粗粒度归因，e.g. "光伏/业绩超预期"）──
    source_keywords = Column(String(200))

    # ── 时间窗口实际收益（由 outcome_backfill 异步回填）──
    pnl_1d   = Column(Float, nullable=True)
    pnl_3d   = Column(Float, nullable=True)
    pnl_5d   = Column(Float, nullable=True)
    pnl_10d  = Column(Float, nullable=True)
    # 各窗口实际比对用的收盘价（用于排查；entry_price 为推荐时价）
    price_1d  = Column(Float, nullable=True)
    price_3d  = Column(Float, nullable=True)
    price_5d  = Column(Float, nullable=True)
    price_10d = Column(Float, nullable=True)

    # ── 命中标志（基于目标价/止损是否触及，10日窗口内）──
    hit_target = Column(Boolean, default=False)
    hit_stop   = Column(Boolean, default=False)

    # ── 最大回撤 / 最大涨幅（10日窗口内的 high/low 包络）──
    max_gain_pct = Column(Float, nullable=True)
    max_loss_pct = Column(Float, nullable=True)
    envelope_source = Column(String(30), default="snapshot_close")

    # ── 元数据 ──
    last_calc_at = Column(DateTime)                   # 最近一次回填时间
    measurement_meta_json = Column(Text)             # fixed-session-final-v2 evidence / repair lineage
    backfill_retry_at = Column(DateTime, index=True) # bounded durable retry, independent of recommendation age
    note         = Column(Text)                       # 异常说明（如 entry_price=0、缺快照等）
    created_at   = Column(DateTime, default=local_now)
