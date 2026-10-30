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
import json
import math
from datetime import date, datetime, timedelta
from typing import Optional, List

from sqlalchemy.orm import Session
from sqlalchemy import asc, or_, func

from app.database import SessionLocal
from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.snapshot import DailyIndex, StockSnapshot
from app.utils.trading_dates import verified_trading_day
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


MEASUREMENT_VERSION = "fixed-session-final-v2"


def _valid_source(source) -> bool:
    text = str(source or "").strip().lower()
    return bool(text) and not any(token in text for token in ("synthetic", "placeholder", "simulated", "fallback"))


def _trading_dates_after(db: Session, code: str, rec_date: date, max_count: int = 12) -> List[date]:
    """Fixed calendar sessions, never dates selected by stock availability.

    Unknown calendar halts the sequence: a later known session cannot prove
    its ordinal position after an unverified day.
    """
    dates = []
    cursor = rec_date + timedelta(days=1)
    for _ in range(90):
        if cursor > local_today() or len(dates) >= max_count:
            break
        valid, _source = verified_trading_day(cursor)
        if valid is None:
            break
        if valid:
            dates.append(cursor)
        cursor += timedelta(days=1)
    return dates


def _final_snapshot(db, code, target_date):
    snap = db.query(StockSnapshot).filter_by(code=code, date=target_date, is_final=True).first()
    if not snap or not _valid_source(snap.source):
        return None
    try:
        value = float(snap.price)
    except (TypeError, ValueError):
        return None
    return snap if math.isfinite(value) and value > 0 else None


def _price_on(db: Session, code: str, target_date: date) -> Optional[float]:
    snap = _final_snapshot(db, code, target_date)
    return float(snap.price) if snap else None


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
    *, require_final: bool = False,
) -> tuple[Optional[float], str]:
    """Return benchmark close return and reject visibly broken index series."""
    rows = (
        db.query(DailyIndex)
          .filter(DailyIndex.index_name == index_name)
          .filter(DailyIndex.date >= start_date, DailyIndex.date <= end_date)
          .order_by(asc(DailyIndex.date))
          .all()
    )
    if require_final:
        rows = [row for row in rows if row.is_final is True and _valid_source(row.source)
                and row.price is not None and math.isfinite(float(row.price)) and row.price > 0]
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
        db.query(StockSnapshot.date, StockSnapshot.price, StockSnapshot.source)
          .filter(StockSnapshot.code == code,
                  StockSnapshot.date > start_date,
                  StockSnapshot.date <= end_date,
                  StockSnapshot.is_final.is_(True))
          .all()
    )
    prices = [float(r[1]) for r in rows if r[1] is not None and math.isfinite(float(r[1])) and r[1] > 0 and _valid_source(r[2]) and verified_trading_day(r[0])[0] is True]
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

    必须有 Position ID 或源候选 ID。股票代码和接近的日期不能证明执行身份。
    """
    if not oc.code or not oc.rec_date:
        return None
    if oc.position_id:
        return (
            db.query(Position)
              .filter(Position.id == oc.position_id)
              .filter(Position.code == oc.code, Position.entry_date >= oc.rec_date)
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
    return None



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
        valid, _calendar_source = verified_trading_day(effective_date)
        for _ in range(30):
            if valid is not False:
                break
            effective_date += timedelta(days=1)
            valid, _calendar_source = verified_trading_day(effective_date)
        if valid is not True or effective_date > local_today():
            updated |= _set_if_changed(oc, "evaluation_price_source", "calendar_pending")
            return None, None, updated, True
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

    from app.services.tracker_asof import position_as_of
    exec_date = pos.entry_date
    if exec_date is None:
        return None, None, False, True
    state = position_as_of(pos, exec_date)
    exec_price = state["entry"]
    cost_errors = [error for error in state["errors"] if "cost" in error or error in {"event_date_unknown", "invalid_event_history"}]
    if cost_errors or not exec_price:
        return None, None, False, True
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

    if not start_date or entry is None or not math.isfinite(float(entry)) or entry <= 0:
        return updated
    if verified_trading_day(start_date)[0] is not True or start_date > local_today():
        return updated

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
    try:
        meta = json.loads(oc.measurement_meta_json or "{}")
    except (TypeError, ValueError):
        meta = {}
    meta.update({"contract": MEASUREMENT_VERSION, "basis": {
        "date": str(start_date), "price": entry,
        "scope": "tracker_execution" if oc.rec_type == "buy" else "signal_review",
        "source": oc.execution_source if oc.rec_type == "buy" else oc.evaluation_price_source,
    }})
    windows = meta.setdefault("windows", {})

    for n in WINDOWS:
        if len(trading_dates) < n:
            # 第 n 个交易日还没到
            continue
        target_date = trading_dates[n - 1]
        pnl_attr = f"pnl_{n}d"
        benchmark_attr = f"benchmark_{n}d"
        excess_attr = f"excess_{n}d"

        prior = windows.get(str(n), {})
        if getattr(oc, pnl_attr) is None:
            snap = _final_snapshot(db, oc.code, target_date)
            windows[str(n)] = {"target_market_session": str(target_date),
                               "status": "final_snapshot_missing", "version": MEASUREMENT_VERSION}
            if snap is not None:
                price = float(snap.price)
                pnl_pct = round((price - entry) / entry * 100.0, 2)
                updated |= _set_if_changed(oc, f"price_{n}d", price)
                updated |= _set_if_changed(oc, pnl_attr, pnl_pct)
                windows[str(n)].update({"status": "verified", "source": snap.source,
                    "price_time": snap.quote_at.isoformat() if snap.quote_at else None,
                    "is_final": True, "snapshot_id": snap.id, "price": price})
        elif prior.get("version") != MEASUREMENT_VERSION:
            windows[str(n)] = {"status": "legacy_unverified", "target_market_session": str(target_date)}
            # No new excess or benchmark shall certify old unvalidated returns.
            continue

        pnl_pct = getattr(oc, pnl_attr)
        if pnl_pct is None:
            continue
        if getattr(oc, benchmark_attr) is None:
            benchmark_pct, quality = _benchmark_return(
                db, benchmark_name, start_date, target_date, require_final=True,
            )
            benchmark_qualities.append(quality)
            if benchmark_pct is not None:
                updated |= _set_if_changed(oc, benchmark_attr, benchmark_pct)
                points = db.query(DailyIndex).filter(
                    DailyIndex.index_name == benchmark_name,
                    DailyIndex.date.in_([start_date, target_date]),
                    DailyIndex.is_final.is_(True),
                ).all()
                windows[str(n)]["benchmark_evidence"] = [{
                    "date": str(point.date), "price": point.price,
                    "source": point.source, "is_final": True,
                    "price_time": point.quote_at.isoformat() if point.quote_at else None,
                } for point in points]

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

    meta["legacy_windows_unverified"] = any(item.get("status") == "legacy_unverified" for item in windows.values())

    # 命中 target / stop / 包络收益：基于"目前能看到的最远窗口"实时更新
    # 避免等满 10 个交易日才标记（早期触及目标价/止损都应及时反映）
    last_window_date = trading_dates[min(len(trading_dates), 10) - 1]
    hi, lo = _envelope(db, oc.code, start_date, last_window_date)
    if hi is not None and lo is not None and not meta["legacy_windows_unverified"]:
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

    updated |= _set_if_changed(oc, "measurement_meta_json", json.dumps(meta, ensure_ascii=False, sort_keys=True))
    if updated:
        oc.last_calc_at = local_now()
    return updated


def run_for_today(db: Session = None, max_age_days: int = 30, *, batch_size: int = 100) -> dict:
    """Bounded persistent retry across all ages; old gaps retain a fair place.

    max_age_days remains a reporting/caller compatibility option, not an
    exclusion of old debt. Old non-null legacy windows are never recomputed.
    """
    own_db = db is None
    if own_db:
        db = SessionLocal()
    now = local_now()
    cutoff_date = local_today() - timedelta(days=max_age_days)
    try:
        incomplete = or_(*[
            getattr(RecommendationOutcome, f"{kind}_{n}d").is_(None)
            for n in WINDOWS for kind in ("pnl", "benchmark")
        ])
        targets = (db.query(RecommendationOutcome).filter(incomplete)
            .filter(or_(RecommendationOutcome.execution_status.is_(None), RecommendationOutcome.execution_status != "skipped"))
            .filter(or_(RecommendationOutcome.backfill_retry_at.is_(None), RecommendationOutcome.backfill_retry_at <= now))
            .order_by(func.coalesce(RecommendationOutcome.backfill_retry_at,
                                    RecommendationOutcome.created_at).asc(), RecommendationOutcome.id.asc())
            .limit(max(1, min(int(batch_size), 1000))).all())
        updated_n = 0
        for oc in targets:
            try:
                # Savepoint isolates a malformed row and keeps retry debt durable.
                with db.begin_nested():
                    if backfill_one(db, oc):
                        updated_n += 1
            except Exception as error:
                logger.warning("[outcome] id=%s backfill failed: %s", oc.id, type(error).__name__)
            # Missing evidence is never retried on each pipeline invocation.
            oc.backfill_retry_at = now + timedelta(days=1)
        if targets:
            db.commit()
        fully_done = (db.query(RecommendationOutcome)
            .filter(or_(RecommendationOutcome.rec_date >= cutoff_date, RecommendationOutcome.execution_date >= cutoff_date))
            .filter(RecommendationOutcome.pnl_10d.isnot(None)).count())
        return {"scanned": len(targets), "updated": updated_n, "fully_done": fully_done,
                "max_age_days": max_age_days, "batch_size": batch_size,
                "retry_policy": "all_ages_bounded_daily", "legacy_recomputed": False}
    finally:
        if own_db:
            db.close()
