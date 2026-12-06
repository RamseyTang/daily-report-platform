"""卖出后反事实复盘服务。

与 RecommendationOutcome 分开：原 outcome 评价“推荐信号之后走势如何”，
这里评价“实际卖出之后，卖得是否过早/止损是否过紧”。
"""

from __future__ import annotations

import logging
import json
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import asc, desc
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.live_trading import LiveTrade
from app.models.kline import StockKline
from app.models.position import Position
from app.models.post_exit_outcome import PostExitOutcome
from app.models.snapshot import StockSnapshot
from app.services.outcome_backfill import _benchmark_name_for_code, _benchmark_return
from app.utils.time_utils import local_now, local_today
from app.utils.trading_dates import is_trading_day_safe

logger = logging.getLogger(__name__)

WINDOWS = [1, 3, 5, 10]
METRIC_FIELDS = (
    "price_1d", "price_3d", "price_5d", "price_10d",
    "post_exit_pnl_1d", "post_exit_pnl_3d", "post_exit_pnl_5d", "post_exit_pnl_10d",
    "post_exit_max_gain_pct", "post_exit_max_loss_pct",
    "exit_regret_pct", "loss_avoided_pct",
    "envelope_source", "benchmark_name", "benchmark_quality",
    "benchmark_5d", "benchmark_10d", "excess_5d", "excess_10d",
    "last_calc_at", "note",
)
BOOLEAN_METRIC_FIELDS = ("hit_target_after_exit", "recovered_stop_after_exit")
BASIS_FIELDS = ("code", "exit_date", "exit_price", "target_price", "stop_loss", "exit_type")


def _f(value, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _trading_dates_after(db: Session, code: str, exit_date: date, max_count: int = 12) -> list[date]:
    # Missing quotes must not shift +1/+3/+5 onto later available quote dates.
    days = []
    current = exit_date + timedelta(days=1)
    while current <= local_today() and len(days) < max_count:
        if is_trading_day_safe(current):
            days.append(current)
        current += timedelta(days=1)
    return days


def _price_on(db: Session, code: str, target_date: date) -> Optional[float]:
    row = (
        db.query(StockSnapshot.price)
        .filter(StockSnapshot.code == code, StockSnapshot.date == target_date)
        .first()
    )
    if not row or row[0] is None:
        return None
    price = _f(row[0])
    return price if price > 0 else None


def _envelope(
    db: Session,
    code: str,
    start_date: date,
    end_date: date,
) -> tuple[Optional[float], Optional[float], str]:
    snapshot_rows = (
        db.query(StockSnapshot.date, StockSnapshot.price)
        .filter(StockSnapshot.code == code)
        .filter(StockSnapshot.date > start_date, StockSnapshot.date <= end_date)
        .all()
    )
    by_date = {
        row[0]: (_f(row[1]), _f(row[1]))
        for row in snapshot_rows if _f(row[1]) > 0 and is_trading_day_safe(row[0])
    }
    kline_rows = (
        db.query(StockKline.date, StockKline.high, StockKline.low)
        .filter(StockKline.code == code)
        .filter(StockKline.date > start_date, StockKline.date <= end_date)
        .all()
    )
    high_low_days = 0
    for day, high, low in kline_rows:
        hi = _f(high)
        lo = _f(low)
        if hi <= 0 or lo <= 0:
            continue
        by_date[day] = (hi, lo)
        high_low_days += 1
    if not by_date:
        return None, None, "missing"
    highs = [x[0] for x in by_date.values() if x[0] > 0]
    lows = [x[1] for x in by_date.values() if x[1] > 0]
    if not highs or not lows:
        return None, None, "missing"
    if high_low_days == 0:
        source = "close_only"
    elif high_low_days >= len(by_date):
        source = "daily_high_low"
    else:
        source = "daily_high_low_mixed"
    return max(highs), min(lows), source


def _infer_exit_type(*, exit_price: float, target_price: float, stop_loss: float, reason: str, source: str) -> str:
    text = str(reason or "").lower()
    if source == "tracker_reduce":
        return "partial_reduce"
    # Price evidence outranks wording. Historical tail exits often contained
    # “止损/保护线” even though the whole trade had already exceeded its target.
    if target_price > 0 and exit_price >= target_price * 0.998:
        return "take_profit"
    if stop_loss > 0 and exit_price > 0 and exit_price <= stop_loss * 1.002:
        return "stop_loss"
    if "auto_stop_loss" in text or "自动止损" in reason:
        return "stop_loss"
    if "止盈" in reason or "take" in text or "目标" in reason:
        return "take_profit"
    if "止损" in reason or "stop" in text:
        return "stop_loss"
    if source == "live_trade":
        return "manual_sell" if "manual" in text or "手动" in reason else "sell_signal"
    return "sell_signal"


def _upsert_review(db: Session, payload: dict) -> bool:
    row = (
        db.query(PostExitOutcome)
        .filter(PostExitOutcome.source == payload["source"])
        .filter(PostExitOutcome.source_ref == payload["source_ref"])
        .first()
    )
    if row:
        changed = False
        basis_changed = any(getattr(row, key) != payload.get(key) for key in BASIS_FIELDS)
        if basis_changed:
            error = ValueError('卖后复查源记录与已有离场依据冲突，保留历史；需独立审计')
            error.review_conflict = {
                'source': payload['source'], 'source_ref': payload['source_ref'],
                'existing_date': str(row.exit_date), 'proposed_date': str(payload.get('exit_date')),
                'fields': sorted(key for key in BASIS_FIELDS if getattr(row, key) != payload.get(key)),
                'reason': 'historical_basis_conflict',
            }
            raise error
        for key, value in payload.items():
            if getattr(row, key) != value:
                setattr(row, key, value)
                changed = True
        if basis_changed:
            for key in METRIC_FIELDS:
                if getattr(row, key) is not None:
                    setattr(row, key, None)
                    changed = True
            for key in BOOLEAN_METRIC_FIELDS:
                if getattr(row, key):
                    setattr(row, key, False)
                    changed = True
            if row.verdict is not None:
                row.verdict = None
                changed = True
            if row.verdict_reason is not None:
                row.verdict_reason = None
                changed = True
        return changed
    db.add(PostExitOutcome(**payload))
    return True


def _sync_review_row(db, payload, summary):
    from app.services.immutable_audit import publish_review_conflict
    summary['scanned'] += 1
    # begin_nested flushes prior pending rows even when autoflush=False.
    # Flush outside the handler: a prior row's SQL error is never a conflict.
    db.flush()
    try:
        with db.begin_nested():
            changed = _upsert_review(db, payload)
            db.flush()
    except ValueError as error:
        if str(error) != '卖后复查源记录与已有离场依据冲突，保留历史；需独立审计' or not hasattr(error, 'review_conflict'):
            raise
        evidence = error.review_conflict
        summary['partial'] = True
        summary['conflicted'] += 1
        summary['conflicts'].append(evidence)
        try:
            publish_review_conflict(evidence)
        except Exception:
            summary['deferred'] += 1
            summary['audit_status'] = 'failed'
            raise
        return False
    summary['updated'] += int(changed)
    return changed


def _sync_summary():
    return dict(scanned=0, updated=0, conflicted=0, deferred=0, conflicts=[], partial=False)


def sync_tracker_closed_positions(db: Session, *, max_age_days: int = 365, summary=None) -> int:
    from app.repositories.position_repo import load_full
    audit_by_id = {str(p.get('id')): p for p in load_full().get('closed', [])}
    cutoff = local_today() - timedelta(days=max_age_days)
    rows = (
        db.query(Position)
        .filter(Position.status == "closed")
        .filter(Position.exit_date.isnot(None), Position.exit_date >= cutoff)
        .filter(Position.exit_price.isnot(None), Position.exit_price > 0)
        .all()
    )
    summary = summary if summary is not None else _sync_summary()
    updated = 0
    for p in rows:
        exit_price = _f(p.exit_price)
        target_price = _f(p.target_price)
        stop_loss = _f(p.stop_loss)
        reason = p.exit_reason or ""
        payload = {
            "source": "tracker_closed",
            "source_ref": str(p.id),
            "code": p.code,
            "name": p.name or "",
            "exit_date": p.exit_date,
            "exit_price": exit_price,
            "entry_price": _f(p.entry_price) or None,
            "target_price": target_price or None,
            "stop_loss": stop_loss or None,
            "quantity": None,
            "exit_type": _infer_exit_type(
                exit_price=exit_price,
                target_price=target_price,
                stop_loss=stop_loss,
                reason=reason,
                source="tracker_closed",
            ),
            "exit_reason": reason,
        }
        audit = audit_by_id.get(str(p.id), {})
        if audit.get('exit_executed_at'):
            payload['note'] = 'exit_audit:' + json.dumps({
                'effective_exit_date': audit.get('exit_effective_date'),
                'executed_at': audit['exit_executed_at'],
                'source': audit.get('exit_execution_source'),
            }, ensure_ascii=False)
        if _sync_review_row(db, payload, summary):
            updated += 1
    return updated


def sync_tracker_reduce_events(db: Session, *, max_age_days: int = 365, summary=None) -> int:
    """Convert only real partial reductions into independent exit events."""
    cutoff = local_today() - timedelta(days=max_age_days)
    rows = (
        db.query(Position)
        .filter(Position.add_position_notes.isnot(None))
        .filter(Position.add_position_notes != "")
        .all()
    )
    summary = summary if summary is not None else _sync_summary()
    updated = 0
    valid_refs: set[str] = set()
    for p in rows:
        try:
            notes = json.loads(p.add_position_notes or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(notes, list):
            continue
        for index, note in enumerate(notes):
            if not isinstance(note, dict) or note.get("action") != "reduce":
                continue
            previous_pct = _f(note.get("previous_position_pct"))
            new_pct = _f(note.get("new_position_pct"))
            reduced_pct = _f(note.get("reduced_position_pct"), max(0.0, previous_pct - new_pct))
            execution_status = str(note.get("execution_status") or "")
            if execution_status in {"noop", "invalid"} or reduced_pct <= 0:
                continue
            source_ref = f"{p.id}:reduce:{index}"
            valid_refs.add(source_ref)
            exit_date = _date(note.get("date"))
            exit_price = _f(note.get("ref_price"))
            if not exit_date or exit_date < cutoff or exit_price <= 0:
                continue
            reason = str(note.get("reason") or "")
            reason = f"{reason}；减仓比例约{reduced_pct:g}%（{previous_pct:g}%→{new_pct:g}%）"
            payload = {
                "source": "tracker_reduce",
                "source_ref": source_ref,
                "code": p.code,
                "name": p.name or "",
                "exit_date": exit_date,
                "exit_price": exit_price,
                "entry_price": _f(p.entry_price) or None,
                "target_price": _f(p.target_price) or None,
                "stop_loss": _f(p.stop_loss) or None,
                "quantity": None,
                "exit_type": _infer_exit_type(
                    exit_price=exit_price,
                    target_price=_f(p.target_price),
                    stop_loss=_f(p.stop_loss),
                    reason=reason,
                    source="tracker_reduce",
                ),
                "exit_reason": reason,
            }
            if _sync_review_row(db, payload, summary):
                updated += 1

    stale = db.query(PostExitOutcome).filter(PostExitOutcome.source == "tracker_reduce").all()
    removed = 0
    for row in stale:
        if row.source_ref not in valid_refs:
            db.delete(row)
            removed += 1
    if removed:
        logger.info("[post-exit] 清理 %s 条零减仓/无效减仓复盘事件", removed)
    return updated


def sync_live_sell_trades(db: Session, *, max_age_days: int = 365, summary=None) -> int:
    cutoff_dt = datetime.combine(local_today() - timedelta(days=max_age_days), datetime.min.time())
    rows = (
        db.query(LiveTrade)
        .filter(LiveTrade.action == "sell")
        .filter(LiveTrade.traded_at >= cutoff_dt)
        .filter(LiveTrade.price.isnot(None), LiveTrade.price > 0)
        .all()
    )
    summary = summary if summary is not None else _sync_summary()
    updated = 0
    for t in rows:
        exit_dt = _date(t.traded_at)
        if not exit_dt:
            continue
        reason = t.reason or ""
        payload = {
            "source": "live_trade",
            "source_ref": str(t.id),
            "code": t.code,
            "name": t.name or "",
            "exit_date": exit_dt,
            "exit_price": _f(t.price),
            "entry_price": None,
            "target_price": None,
            "stop_loss": None,
            "quantity": int(t.quantity or 0) or None,
            "exit_type": _infer_exit_type(
                exit_price=_f(t.price),
                target_price=0,
                stop_loss=0,
                reason=reason,
                source="live_trade",
            ),
            "exit_reason": reason,
        }
        if _sync_review_row(db, payload, summary):
            updated += 1
    return updated


def sync_sources(db: Session, *, max_age_days: int = 365) -> dict:
    summary = _sync_summary()
    tracker = sync_tracker_closed_positions(db, max_age_days=max_age_days, summary=summary)
    tracker_reduce = sync_tracker_reduce_events(db, max_age_days=max_age_days, summary=summary)
    live = sync_live_sell_trades(db, max_age_days=max_age_days, summary=summary)
    stale_verdicts = (
        db.query(PostExitOutcome)
        .filter(PostExitOutcome.exit_type.in_(["take_profit", "partial_reduce"]))
        .filter(PostExitOutcome.verdict == "stop_too_tight")
        .all()
    )
    stale_verdicts.extend(
        db.query(PostExitOutcome)
        .filter(PostExitOutcome.exit_type == "partial_reduce")
        .filter(PostExitOutcome.verdict == "sold_too_early")
        .all()
    )
    stale_verdicts = list({row.id: row for row in stale_verdicts}.values())
    excluded = {(c['source'], c['source_ref']) for c in summary['conflicts']}
    stale_verdicts = [r for r in stale_verdicts if (r.source, r.source_ref) not in excluded]
    for row in stale_verdicts:
        row.verdict = None
        row.verdict_reason = None
    return {
        "sync_summary": summary,
        "partial": summary["partial"],
        "conflicted": summary["conflicted"],
        "deferred": summary["deferred"],
        "conflicts": summary["conflicts"],
        "tracker_synced": tracker,
        "tracker_reduce_synced": tracker_reduce,
        "live_synced": live,
        "stale_verdicts_reset": len(stale_verdicts),
    }


def _verdict(row: PostExitOutcome, *, visible_days: int) -> tuple[str, str]:
    gain = _f(row.post_exit_max_gain_pct)
    loss = _f(row.post_exit_max_loss_pct)
    hit_target = bool(row.hit_target_after_exit)
    recovered_stop = bool(row.recovered_stop_after_exit)
    sustained_pnl = next((
        _f(value) for value in (
            row.post_exit_pnl_10d,
            row.post_exit_pnl_5d,
            row.post_exit_pnl_3d,
            row.post_exit_pnl_1d,
        ) if value is not None
    ), 0.0)
    if row.post_exit_pnl_10d is not None:
        sustained_excess = _f(row.excess_10d) if row.excess_10d is not None else None
    elif row.post_exit_pnl_5d is not None:
        sustained_excess = _f(row.excess_5d) if row.excess_5d is not None else None
    else:
        sustained_excess = None
    # Five trading days onward, a rebound must also outperform its market
    # benchmark. Before that the result remains an absolute-price preliminary.
    rebound_confirmed = sustained_pnl >= 2 and (
        visible_days < 5 or (sustained_excess is not None and sustained_excess >= 2)
    )

    if visible_days <= 0:
        return "pending_data", "卖出后尚无可用行情快照"

    if row.exit_type == "partial_reduce":
        if loss <= -3 and gain < 2:
            return "exit_effective", "分批减仓后继续下跌，已卖部分有效降低了回撤"
        return "neutral", "分批减仓仍保留后续上涨敞口，不按完整卖出评价是否卖早"

    if row.exit_type == "take_profit":
        if loss <= -3 and gain < 2:
            return "exit_effective", "止盈后继续下跌，已实现的风险控制有效"
        if gain >= 10 and rebound_confirmed and loss > -2:
            return "sold_too_early", "止盈后继续单边上涨，需复核最终卖出比例或移动保护线"
        return "neutral", "目标兑现后的止盈，后续波动不足以证明卖点错误"

    if row.exit_type == "stop_loss":
        if hit_target and rebound_confirmed:
            return "stop_too_tight", "止损后反包到原目标且涨势维持到后续收盘，需复核止损确认条件"
        if recovered_stop and gain >= 3 and rebound_confirmed:
            return "stop_too_tight", "止损后收回止损线且后续收盘仍保持涨幅，需复核止损确认条件"
        if loss <= -3 and gain < 2:
            return "exit_effective", "止损后继续下跌，止损纪律有效"
        if loss <= -3 and sustained_pnl <= -2:
            return "exit_effective", "止损后虽有短暂反抽但未能维持，随后继续下跌，止损纪律有效"
        if gain >= 5 and rebound_confirmed:
            return "sold_too_early", "止损后出现较大反弹，需复核是否被短线波动洗出"
        return "neutral", "止损后走势暂未给出明确反证"

    if hit_target and rebound_confirmed:
        return "sold_too_early", "卖出后观察期内触达原目标价，卖出可能过早"
    if gain >= 5 and rebound_confirmed:
        return "sold_too_early", "卖出后出现明显上涨，需复核卖出触发条件"
    if loss <= -3 and gain < 2:
        return "exit_effective", "卖出后继续下跌，卖出规避了后续损失"
    if gain >= 3 and rebound_confirmed and loss > -2:
        return "sold_too_early", "卖出后涨幅大于回撤，卖点偏早"
    return "neutral", "卖出后走势中性，暂不能证明卖出过早或有效"


def backfill_one(db: Session, row: PostExitOutcome) -> bool:
    if not row.code or not row.exit_date or not row.exit_price or row.exit_price <= 0:
        if not row.note:
            row.note = "skip: missing code/exit_date/exit_price"
            row.last_calc_at = local_now()
            return True
        return False

    updated = False
    trading_dates = _trading_dates_after(db, row.code, row.exit_date, max_count=max(WINDOWS) + 2)
    visible_days = len(trading_dates)
    benchmark_name = _benchmark_name_for_code(row.code)
    if row.benchmark_name != benchmark_name:
        row.benchmark_name = benchmark_name
        updated = True

    for n in WINDOWS:
        if visible_days < n:
            continue
        target_date = trading_dates[n - 1]
        price = _price_on(db, row.code, target_date)
        if price is None:
            continue
        pnl = round((price - row.exit_price) / row.exit_price * 100.0, 2)
        for attr, value in ((f"price_{n}d", price), (f"post_exit_pnl_{n}d", pnl)):
            if getattr(row, attr) != value:
                setattr(row, attr, value)
                updated = True
        if n in (5, 10):
            benchmark, quality = _benchmark_return(
                db, benchmark_name, row.exit_date, target_date,
            )
            excess = round(pnl - benchmark, 2) if benchmark is not None else None
            for attr, value in (
                (f"benchmark_{n}d", benchmark),
                (f"excess_{n}d", excess),
            ):
                if getattr(row, attr) != value:
                    setattr(row, attr, value)
                    updated = True
            if row.benchmark_quality != quality:
                row.benchmark_quality = quality
                updated = True

    if visible_days:
        last_date = trading_dates[min(visible_days, 10) - 1]
        hi, lo, envelope_source = _envelope(db, row.code, row.exit_date, last_date)
    else:
        hi = lo = None
        envelope_source = "missing"

    if hi is not None and lo is not None:
        max_gain = round((hi - row.exit_price) / row.exit_price * 100.0, 2)
        max_loss = round((lo - row.exit_price) / row.exit_price * 100.0, 2)
        hit_target = bool(row.target_price and hi >= row.target_price)
        recovered_stop = bool(row.stop_loss and hi >= row.stop_loss and row.exit_price <= row.stop_loss * 1.002)
        values = {
            "post_exit_max_gain_pct": max_gain,
            "post_exit_max_loss_pct": max_loss,
            "exit_regret_pct": max(max_gain, 0.0),
            "loss_avoided_pct": abs(min(max_loss, 0.0)),
            "envelope_source": envelope_source,
            "hit_target_after_exit": hit_target,
            "recovered_stop_after_exit": recovered_stop,
        }
        for attr, value in values.items():
            if getattr(row, attr) != value:
                setattr(row, attr, value)
                updated = True

    verdict, reason = _verdict(row, visible_days=visible_days)
    if row.verdict != verdict:
        row.verdict = verdict
        updated = True
    if row.verdict_reason != reason:
        row.verdict_reason = reason
        updated = True
    if row.note and visible_days and not row.note.startswith('exit_audit:'):
        row.note = None
        updated = True

    if updated:
        row.last_calc_at = local_now()
    return updated


def _visible_days_from_metrics(row: PostExitOutcome) -> int:
    for n in reversed(WINDOWS):
        if getattr(row, f"post_exit_pnl_{n}d") is not None:
            return n
    return 0


def run_for_today(db: Session = None, *, max_age_days: int = 365) -> dict:
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    cutoff = local_today() - timedelta(days=max_age_days)
    try:
        sync_stats = sync_sources(db, max_age_days=max_age_days)
        # 项目 SessionLocal 关闭了 autoflush；先 flush，确保本轮新同步的卖出事件
        # 也能立即进入下方回填查询。
        db.flush()
        rows = (
            db.query(PostExitOutcome)
            .filter(PostExitOutcome.exit_date >= cutoff)
            .order_by(desc(PostExitOutcome.exit_date), desc(PostExitOutcome.id))
            .all()
        )
        excluded = {(c["source"], c["source_ref"]) for c in sync_stats["conflicts"]}
        rows = [r for r in rows if (r.source, r.source_ref) not in excluded]
        scanned = len(rows)
        updated = 0
        for row in rows:
            try:
                if backfill_one(db, row):
                    updated += 1
            except Exception as e:
                logger.warning("[post-exit] code=%s 回填失败: %s %s", row.code, type(e).__name__, e)

        reclassified = 0
        verdict_rows = (
            db.query(PostExitOutcome)
            .filter(PostExitOutcome.exit_date >= cutoff)
            .all()
        )
        for row in verdict_rows:
            if (row.source, row.source_ref) in excluded:
                continue
            verdict, reason = _verdict(row, visible_days=_visible_days_from_metrics(row))
            if row.verdict != verdict or row.verdict_reason != reason:
                row.verdict = verdict
                row.verdict_reason = reason
                row.last_calc_at = local_now()
                reclassified += 1
        db.commit()

        done_10d = (
            db.query(PostExitOutcome)
            .filter(PostExitOutcome.exit_date >= cutoff)
            .filter(PostExitOutcome.post_exit_pnl_10d.isnot(None))
            .count()
        )
        logger.info(
            "[post-exit] sync tracker=%s live=%s / 扫描 %s / 更新 %s / 10d完成 %s",
            sync_stats["tracker_synced"], sync_stats["live_synced"], scanned, updated, done_10d,
        )
        return {
            **sync_stats,
            "scanned": scanned,
            "updated": updated,
            "reclassified": reclassified,
            "done_10d": done_10d,
        }
    finally:
        if own_db:
            db.close()
