"""
推荐结果回填服务

每天交易日收盘后跑一次：
  - 扫所有 pnl_10d 仍为空的 RecommendationOutcome
  - 从 StockSnapshot 找该 code 在 rec_date 之后第 1/3/5/10 个交易日的收盘价
  - 算出 pnl_*d 与 hit_target / hit_stop / max_gain_pct / max_loss_pct
  - 任一窗口尚未满足"距 rec_date 已过 N 个交易日"则跳过该窗口

设计原则：
- 完全基于 StockSnapshot 表（已有），不再调外部接口
- 单次任务幂等：所有更新都基于"当前 DB 已有数据"做计算，重复跑无副作用
- 失败容错：单条 outcome 算错不影响其它，记录到 note 字段
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Optional, List

from sqlalchemy.orm import Session
from sqlalchemy import asc, or_

from app.database import SessionLocal
from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.snapshot import DailyIndex, StockSnapshot
from app.utils.trading_dates import is_trading_day_safe, next_trading_day_safe
from app.utils.time_utils import local_now, local_today

logger = logging.getLogger(__name__)


# 预填窗口：rec_date 之后第 N 个交易日
WINDOWS = [1, 3, 5, 10]
PENDING_BUY_NOTE = "pending_execution: buy 推荐尚未真实建仓，暂不计算交易盈亏"


def _set_if_changed(obj, attr: str, value) -> bool:
    if getattr(obj, attr) == value:
        return False
    setattr(obj, attr, value)
    return True


def _trading_dates_after(db: Session, code: str, rec_date: date, max_count: int = 12) -> List[date]:
    """返回该 code 在 rec_date 之后（不含当日）按时间升序的快照日期列表，最多 max_count 个。

    用 StockSnapshot 直接当交易日历——只要那天有快照就视为交易日。
    """
    rows = (
        db.query(StockSnapshot.date)
          .filter(StockSnapshot.code == code, StockSnapshot.date > rec_date)
          .order_by(asc(StockSnapshot.date))
          .limit(max_count * 3)
          .all()
    )
    return [r[0] for r in rows if is_trading_day_safe(r[0])][:max_count]


def _price_on(db: Session, code: str, target_date: date) -> Optional[float]:
    snap = (
        db.query(StockSnapshot.price)
          .filter(StockSnapshot.code == code, StockSnapshot.date == target_date)
          .first()
    )
    if not snap or snap[0] is None:
        return None
    try:
        return float(snap[0])
    except (TypeError, ValueError):
        return None


def _benchmark_name_for_code(code: str) -> str:
    code = str(code or "").strip()
    if code.startswith(("300", "301")):
        return "创业板指"
    if code.startswith(("000", "001", "002", "003")):
        return "深证成指"
    return "上证指数"


def _benchmark_return(
    db: Session,
    index_name: str,
    start_date: date,
    end_date: date,
) -> tuple[Optional[float], str]:
    """Return benchmark close return and reject visibly broken index series."""
    rows = (
        db.query(DailyIndex)
          .filter(DailyIndex.index_name == index_name)
          .filter(DailyIndex.date >= start_date, DailyIndex.date <= end_date)
          .order_by(asc(DailyIndex.date))
          .all()
    )
    by_date = {row.date: row for row in rows}
    start = by_date.get(start_date)
    end = by_date.get(end_date)
    if not start or not end or not start.price or not end.price:
        return None, "missing"

    # Compare close-to-close implied moves with the stored daily change. This
    # catches placeholder/index-scale jumps without silently producing absurd
    # excess returns (for example 3280 followed by 4100 on adjacent sessions).
    for previous, current in zip(rows, rows[1:]):
        if not previous.price or not current.price or current.change_pct is None:
            continue
        implied = (float(current.price) - float(previous.price)) / float(previous.price) * 100.0
        reported = float(current.change_pct)
        if abs(implied) >= 8.0 and abs(implied - reported) >= 5.0:
            return None, "anomalous"

    value = (float(end.price) - float(start.price)) / float(start.price) * 100.0
    return round(value, 2), "verified"


def _envelope(db: Session, code: str, start_date: date, end_date: date) -> tuple:
    """返回 [start, end] 区间内最高/最低收盘价。"""
    rows = (
        db.query(StockSnapshot.date, StockSnapshot.price)
          .filter(StockSnapshot.code == code,
                  StockSnapshot.date > start_date,
                  StockSnapshot.date <= end_date)
          .all()
    )
    prices = [float(r[1]) for r in rows if r[1] is not None and is_trading_day_safe(r[0])]
    if not prices:
        return None, None
    return max(prices), min(prices)


def _clear_trade_metrics(oc: RecommendationOutcome, note: str = None) -> bool:
    """清空基于交易起点计算的指标，用于 pending buy 或执行基准变化后重算。"""
    updated = False
    for attr in (
        "pnl_1d", "pnl_3d", "pnl_5d", "pnl_10d",
        "price_1d", "price_3d", "price_5d", "price_10d",
        "benchmark_1d", "benchmark_3d", "benchmark_5d", "benchmark_10d",
        "excess_1d", "excess_3d", "excess_5d", "excess_10d",
        "max_gain_pct", "max_loss_pct",
    ):
        updated |= _set_if_changed(oc, attr, None)
    updated |= _set_if_changed(oc, "hit_target", False)
    updated |= _set_if_changed(oc, "hit_stop", False)
    updated |= _set_if_changed(oc, "benchmark_quality", None)
    if note is not None:
        updated |= _set_if_changed(oc, "note", note)
    return updated


def _matching_position(db: Session, oc: RecommendationOutcome) -> Optional[Position]:
    """找 buy 推荐对应的真实建仓记录。

    新逻辑里 buy 先进入待触发池，触发后才写入 Position。这里按 code + 推荐日之后
    的最早建仓记录进行保守匹配，避免把旧持仓错当成本次 buy 的执行结果。
    """
    if not oc.code or not oc.rec_date:
        return None
    if oc.position_id:
        return (
            db.query(Position)
              .filter(Position.id == oc.position_id)
              .filter(Position.entry_price.isnot(None))
              .filter(Position.entry_price > 0)
              .first()
        )
    if oc.watchlist_item_id:
        return (
            db.query(Position)
              .filter(Position.source_watchlist_item_id == oc.watchlist_item_id)
              .filter(Position.code == oc.code)
              .filter(Position.entry_price.isnot(None))
              .filter(Position.entry_price > 0)
              .order_by(asc(Position.entry_date), asc(Position.created_at), asc(Position.id))
              .first()
        )
    return (
        db.query(Position)
          .filter(Position.code == oc.code)
          .filter(Position.entry_date.isnot(None))
          .filter(Position.entry_date >= oc.rec_date)
          .filter(Position.entry_price.isnot(None))
          .filter(Position.entry_price > 0)
          .order_by(asc(Position.entry_date), asc(Position.created_at), asc(Position.id))
          .first()
    )


def _resolve_execution_basis(db: Session, oc: RecommendationOutcome) -> tuple[Optional[date], Optional[float], bool, bool]:
    """返回 (start_date, entry_price, updated, deferred)。

    - buy：必须匹配到真实 Position 后才可计算；未成交则 deferred=True。
    - 非 buy：保持原信号复盘口径，继续按 rec_date / entry_price 评估判断质量。
    """
    if oc.rec_type != "buy":
        updated = False
        if not oc.execution_status:
            updated |= _set_if_changed(oc, "execution_status", "signal")
            updated |= _set_if_changed(oc, "execution_source", "signal_review")
        effective_date = oc.effective_date or oc.rec_date
        if not is_trading_day_safe(effective_date):
            effective_date = next_trading_day_safe(effective_date)
        updated |= _set_if_changed(oc, "effective_date", effective_date)
        if effective_date > (oc.market_data_date or oc.rec_date):
            effective_price = _price_on(db, oc.code, effective_date)
            if effective_price is None or effective_price <= 0:
                updated |= _set_if_changed(oc, "evaluation_price_source", "next_session_pending")
                return None, None, updated, True
            updated |= _set_if_changed(oc, "execution_date", effective_date)
            updated |= _set_if_changed(oc, "execution_price", effective_price)
            updated |= _set_if_changed(oc, "evaluation_price_source", "effective_close_snapshot")
            return effective_date, effective_price, updated, False
        updated |= _set_if_changed(oc, "evaluation_price_source", "signal_snapshot")
        return effective_date, oc.entry_price, updated, False

    if oc.execution_status == "skipped" or str(oc.candidate_status or "").startswith("skipped"):
        updated = _clear_trade_metrics(
            oc,
            f"skipped_execution: {oc.skip_reason or oc.candidate_status or 'buy 推荐未进入待触发池'}",
        )
        updated |= _set_if_changed(oc, "execution_status", "skipped")
        updated |= _set_if_changed(oc, "effective_date", None)
        updated |= _set_if_changed(oc, "evaluation_price_source", "skipped")
        return None, None, updated, True

    if oc.execution_status == "executed" and oc.execution_date and oc.execution_price and oc.execution_price > 0:
        # 已由 trigger_monitor 写入精确执行基准，不再用后续持仓均价覆盖。
        return oc.execution_date, oc.execution_price, False, False

    pos = _matching_position(db, oc)
    if not pos:
        updated = False
        updated |= _set_if_changed(oc, "execution_status", "pending")
        updated |= _set_if_changed(oc, "execution_date", None)
        updated |= _set_if_changed(oc, "execution_price", None)
        updated |= _set_if_changed(oc, "execution_source", "tracker_trigger_pool")
        updated |= _clear_trade_metrics(oc, PENDING_BUY_NOTE)
        return None, None, updated, True

    exec_date = pos.entry_date
    exec_price = float(pos.entry_price)
    basis_changed = (
        oc.execution_status != "executed"
        or oc.execution_date != exec_date
        or oc.execution_price is None
        or abs(float(oc.execution_price) - exec_price) > 0.0001
    )

    updated = False
    updated |= _set_if_changed(oc, "execution_status", "executed")
    updated |= _set_if_changed(oc, "execution_date", exec_date)
    updated |= _set_if_changed(oc, "execution_price", exec_price)
    updated |= _set_if_changed(oc, "execution_source", "positions")
    updated |= _set_if_changed(oc, "position_id", pos.id)
    if basis_changed:
        updated |= _clear_trade_metrics(oc, None)
    if oc.note and str(oc.note).startswith("pending_execution"):
        updated |= _set_if_changed(oc, "note", None)
    return exec_date, exec_price, updated, False


def backfill_one(db: Session, oc: RecommendationOutcome) -> bool:
    """对单条 outcome 做最大尝试回填。返回是否更新过。"""
    if not oc.code or not oc.rec_date:
        # A code/date-less row has neither a signal nor an execution identity
        # that can be reconciled safely.
        note = f"missing_target_snapshot: entry_price unavailable (code={oc.code})"
        updated = _clear_trade_metrics(oc, note)
        updated |= _set_if_changed(oc, "evaluation_price_source", "missing_target_snapshot")
        if updated:
            oc.last_calc_at = local_now()
        return updated

    if oc.rec_type != "buy" and not oc.entry_price:
        # Missing target-day evidence must never leave earlier/injected metrics
        # visible for signal reviews. Buy outcomes are different: a later
        # tracker execution can provide an authoritative execution basis even
        # when the recommendation-day snapshot was unavailable.
        note = f"missing_target_snapshot: entry_price unavailable (code={oc.code})"
        updated = _clear_trade_metrics(oc, note)
        updated |= _set_if_changed(oc, "evaluation_price_source", "missing_target_snapshot")
        if updated:
            oc.last_calc_at = local_now()
        return updated

    start_date, entry, updated, deferred = _resolve_execution_basis(db, oc)
    if deferred:
        if updated:
            oc.last_calc_at = local_now()
        return updated

    if entry <= 0:
        return False

    # 拿到起算日之后的交易日序列。buy 用真实建仓日；非 buy 保持推荐日信号评估。
    trading_dates = _trading_dates_after(db, oc.code, start_date, max_count=max(WINDOWS) + 2)
    if not trading_dates:
        # 还没出第 1 个交易日就别动
        if updated:
            oc.last_calc_at = local_now()
        return updated

    benchmark_name = oc.benchmark_name or _benchmark_name_for_code(oc.code)
    updated |= _set_if_changed(oc, "benchmark_name", benchmark_name)
    benchmark_qualities = []

    for n in WINDOWS:
        if len(trading_dates) < n:
            # 第 n 个交易日还没到
            continue
        target_date = trading_dates[n - 1]
        pnl_attr = f"pnl_{n}d"
        benchmark_attr = f"benchmark_{n}d"
        excess_attr = f"excess_{n}d"

        if getattr(oc, pnl_attr) is None:
            price = _price_on(db, oc.code, target_date)
            if price is not None and price > 0:
                pnl_pct = round((price - entry) / entry * 100.0, 2)
                updated |= _set_if_changed(oc, f"price_{n}d", price)
                updated |= _set_if_changed(oc, pnl_attr, pnl_pct)

        pnl_pct = getattr(oc, pnl_attr)
        if pnl_pct is None:
            continue
        if getattr(oc, benchmark_attr) is None:
            benchmark_pct, quality = _benchmark_return(
                db, benchmark_name, start_date, target_date,
            )
            benchmark_qualities.append(quality)
            if benchmark_pct is not None:
                updated |= _set_if_changed(oc, benchmark_attr, benchmark_pct)

        benchmark_pct = getattr(oc, benchmark_attr)
        if benchmark_pct is not None:
            direction = -1.0 if oc.rec_type in ("sell", "reduce") else 1.0
            excess_pct = round(direction * (float(pnl_pct) - float(benchmark_pct)), 2)
            updated |= _set_if_changed(oc, excess_attr, excess_pct)

    if benchmark_qualities:
        if "anomalous" in benchmark_qualities:
            quality = "anomalous"
        elif "verified" in benchmark_qualities and "missing" in benchmark_qualities:
            quality = "partial"
        elif "verified" in benchmark_qualities:
            quality = "verified"
        else:
            quality = "missing"
        updated |= _set_if_changed(oc, "benchmark_quality", quality)

    # 命中 target / stop / 包络收益：基于"目前能看到的最远窗口"实时更新
    # 避免等满 10 个交易日才标记（早期触及目标价/止损都应及时反映）
    last_window_date = trading_dates[min(len(trading_dates), 10) - 1]
    hi, lo = _envelope(db, oc.code, start_date, last_window_date)
    if hi is not None and lo is not None:
        updated |= _set_if_changed(oc, "envelope_source", "snapshot_close")
        new_max_gain = round((hi - entry) / entry * 100.0, 2)
        new_max_loss = round((lo - entry) / entry * 100.0, 2)
        # 包络只允许向极端值方向扩张（防止后续数据回撤覆盖历史最高/最低）
        if oc.max_gain_pct is None or new_max_gain > oc.max_gain_pct:
            oc.max_gain_pct = new_max_gain
            updated = True
        if oc.max_loss_pct is None or new_max_loss < oc.max_loss_pct:
            oc.max_loss_pct = new_max_loss
            updated = True
        if oc.target_price and hi >= oc.target_price and not oc.hit_target:
            oc.hit_target = True
            updated = True
        if oc.stop_loss and lo <= oc.stop_loss and not oc.hit_stop:
            oc.hit_stop = True
            updated = True

    if updated:
        oc.last_calc_at = local_now()
    return updated


def run_for_today(db: Session = None, max_age_days: int = 30) -> dict:
    """
    扫所有"近 N 天内、pnl_10d 还没回填完"的 outcome 做一次性回填。

    Args:
        db: 可选；不传时自建临时 session
        max_age_days: 只处理最近 N 天的推荐（避免反复扫陈年记录）

    Returns: 统计字典 {scanned, updated, fully_done}
    """
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    cutoff_date = local_today() - timedelta(days=max_age_days)

    try:
        recent_window = or_(
            RecommendationOutcome.rec_date >= cutoff_date,
            RecommendationOutcome.execution_date >= cutoff_date,
        )
        targets = (
            db.query(RecommendationOutcome)
              .filter(recent_window)
              .filter(or_(
                  RecommendationOutcome.pnl_10d.is_(None),
                  RecommendationOutcome.benchmark_10d.is_(None),
              ))
              .all()
        )
        scanned = len(targets)
        updated_n = 0
        for oc in targets:
            try:
                if backfill_one(db, oc):
                    updated_n += 1
            except Exception as e:
                logger.warning(f"[outcome] code={oc.code} 回填失败: {type(e).__name__} {e}")

        if updated_n:
            db.commit()

        # 统计已完成（pnl_10d 不为空）的总量
        fully_done = (
            db.query(RecommendationOutcome)
              .filter(recent_window)
              .filter(RecommendationOutcome.pnl_10d.isnot(None))
              .count()
        )

        logger.info(
            f"[outcome] backfill: 扫描 {scanned} 条 / 本次更新 {updated_n} 条 / "
            f"近 {max_age_days} 天已完成 {fully_done} 条"
        )
        return {
            "scanned": scanned,
            "updated": updated_n,
            "fully_done": fully_done,
            "max_age_days": max_age_days,
        }
    finally:
        if own_db:
            db.close()
