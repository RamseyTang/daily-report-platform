"""Read-only tracker trigger/execution reconciliation for Phase C."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from sqlalchemy.orm import Session

from app.models.live_trading import LiveQuoteSample
from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.repositories import position_repo
from app.services.trigger_monitor import (
    _average_daily_volume,
    _latest_factor,
    _volume_ratio,
    evaluate_trigger_candidate,
)


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _candidate_in_scope(item: dict[str, Any], audit_date: date) -> bool:
    added = _as_date(item.get("added_date") or item.get("recommend_date"))
    archived = _as_date(item.get("archived_date"))
    return bool(added and added <= audit_date and (not archived or archived >= audit_date))


def _tracker_items(audit_date: date) -> list[dict[str, Any]]:
    state = position_repo.load_full()
    items = list(state.get("watchlist", []))
    items.extend(
        item for item in state.get("watchlist_archive", [])
        if _as_date(item.get("archived_date")) is not None
    )
    by_id = {
        str(item.get("id") or ""): item
        for item in items
        if item.get("id") and _candidate_in_scope(item, audit_date)
    }
    return list(by_id.values())


def _candidate_window(item: dict[str, Any], audit_date: date) -> tuple[datetime, datetime, str]:
    """Return the provable intraday lifetime, or an evidence reason."""
    start = datetime.combine(audit_date, time.min)
    end = datetime.combine(audit_date, time.max)
    added = _as_date(item.get("added_date") or item.get("recommend_date"))
    archived = _as_date(item.get("archived_date"))
    if added == audit_date:
        added_at = _as_datetime(item.get("added_at"))
        if not added_at or added_at.date() != audit_date:
            return start, end, "候选当日创建但缺少可审计 added_at"
        start = max(start, added_at)
    if archived == audit_date:
        archived_at = _as_datetime(item.get("archived_at"))
        if not archived_at or archived_at.date() != audit_date:
            return start, end, "候选当日归档但缺少可审计 archived_at"
        end = min(end, archived_at)
    if end < start:
        return start, end, "候选生命周期时间窗无效"
    return start, end, ""


def _record_execution(
    mapping: dict[str, list[datetime | date]], item_id: Any, when: datetime | date | None,
) -> None:
    key = str(item_id or "")
    if key and when is not None:
        mapping.setdefault(key, []).append(when)


def _execution_times(db: Session, audit_date: date) -> dict[str, list[datetime | date]]:
    """Collect only executions that can be proven by the audit cutoff.

    JSON carries tracker ``entry_at``.  Relational outcomes have no execution
    time, so same-day outcome-only rows cannot certify an intraday trigger.
    """
    mapping: dict[str, list[datetime | date]] = {}
    state = position_repo.load_full()
    for bucket in ("open", "closed"):
        for position in state.get(bucket, []):
            item_id = position.get("source_watchlist_item_id")
            at = _as_datetime(position.get("entry_at"))
            entry_date = _as_date(position.get("entry_date"))
            if at:
                _record_execution(mapping, item_id, at)
            elif entry_date and entry_date < audit_date:
                _record_execution(mapping, item_id, entry_date)

    for position in db.query(Position).filter(Position.source_watchlist_item_id.isnot(None)).all():
        entry_date = _as_date(position.entry_date)
        if entry_date and entry_date < audit_date:
            _record_execution(mapping, position.source_watchlist_item_id, entry_date)
        elif entry_date == audit_date:
            created_at = _as_datetime(position.created_at)
            if created_at and created_at.date() == audit_date:
                _record_execution(mapping, position.source_watchlist_item_id, created_at)

    for outcome in (
        db.query(RecommendationOutcome)
        .filter(RecommendationOutcome.execution_status == "executed")
        .filter(RecommendationOutcome.watchlist_item_id.isnot(None))
        .all()
    ):
        execution_date = _as_date(outcome.execution_date)
        if execution_date and execution_date < audit_date:
            _record_execution(mapping, outcome.watchlist_item_id, execution_date)
    return mapping


def _execution_precedes_trigger(
    executions: list[datetime | date], trigger_time: datetime,
) -> bool:
    return any(
        value <= trigger_time if isinstance(value, datetime) else value < trigger_time.date()
        for value in executions
    )


def audit_tracker_trigger_execution(db: Session, audit_date: date) -> dict[str, Any]:
    """Replay tracker candidates using only evidence available at each sample time."""
    execution_times = _execution_times(db, audit_date)
    rows: list[dict[str, Any]] = []
    counts = {
        "triggered_and_executed": 0,
        "condition_not_met": 0,
        "triggered_but_not_executed": 0,
        "evidence_insufficient": 0,
    }

    start = datetime.combine(audit_date, time.min)
    end = datetime.combine(audit_date, time.max)
    for item in _tracker_items(audit_date):
        item_id = str(item.get("id") or "")
        code = str(item.get("code") or "")
        sample_start, sample_end, window_error = _candidate_window(item, audit_date)
        if window_error:
            counts["evidence_insufficient"] += 1
            rows.append({
                "scope": "tracker", "watchlist_item_id": item_id, "code": code,
                "name": str(item.get("name") or ""), "state": "evidence_insufficient",
                "reason": window_error, "trigger": None,
            })
            continue
        samples = (
            db.query(LiveQuoteSample)
            .filter(LiveQuoteSample.code == code)
            .filter(LiveQuoteSample.sampled_at >= max(start, sample_start))
            .filter(LiveQuoteSample.sampled_at <= min(end, sample_end))
            .order_by(LiveQuoteSample.sampled_at.asc(), LiveQuoteSample.id.asc())
            .all()
        )
        trigger = None
        evidence_issues: list[str] = []
        conclusive_seen = False
        average_daily_volume = _average_daily_volume(db, code, audit_date)
        history_rows = [
            (sample.sampled_at.timestamp(), float(sample.price))
            for sample in samples
            if sample.sampled_at and sample.price and sample.price > 0
        ]
        for sample in samples:
            sample_time = sample.sampled_at
            if not sample_time:
                continue
            volume_ratio = _volume_ratio(
                db, code, float(sample.volume or 0), now=sample_time,
                as_of_date=sample_time.date(),
                average_daily_volume=average_daily_volume,
            )
            factor = _latest_factor(
                db, code, as_of_date=sample_time.date(), as_of_datetime=sample_time,
            )
            decision = evaluate_trigger_candidate(
                item,
                {"price": sample.price, "change_pct": sample.change_pct, "volume": sample.volume},
                db=db,
                volume_ratio=volume_ratio,
                factor=factor,
                as_of_date=sample_time.date(),
                now_ts=sample_time.timestamp(),
                history_rows=history_rows,
            )
            if decision.get("action") == "trigger":
                trigger = {
                    "time": sample_time.isoformat(timespec="seconds"),
                    "price": sample.price,
                    "volume_ratio": round(volume_ratio, 4),
                    "reason": decision.get("reason", ""),
                }
                break
            reason = str(decision.get("reason") or "")
            if any(token in reason for token in ("缺少", "样本不足", "无法机器", "需人工")):
                evidence_issues.append(reason)
            else:
                conclusive_seen = True

        if trigger:
            trigger_time = _as_datetime(trigger["time"])
            executed = bool(
                trigger_time and _execution_precedes_trigger(
                    execution_times.get(item_id, []), trigger_time,
                )
            )
            state = "triggered_and_executed" if executed else "triggered_but_not_executed"
            reason = trigger["reason"] if executed else (
                f"{trigger['reason']}；未找到不晚于触发时点的 tracker 执行证据"
            )
        elif not samples:
            state, reason = "evidence_insufficient", "当日没有分钟行情样本"
        elif conclusive_seen:
            state, reason = "condition_not_met", "当日已有完整样本，但未满足触发规则"
        else:
            state, reason = (
                "evidence_insufficient",
                evidence_issues[-1] if evidence_issues else "分钟证据不足，无法完整回放触发规则",
            )

        counts[state] += 1
        rows.append({
            "scope": "tracker", "watchlist_item_id": item_id, "code": code,
            "name": str(item.get("name") or ""), "state": state, "reason": reason,
            "trigger": trigger,
        })

    status = "error" if counts["triggered_but_not_executed"] else "warning" if counts["evidence_insufficient"] else "ok"
    return {
        "scope": "tracker", "audit_date": str(audit_date), "status": status,
        "counts": counts, "items": rows,
        "repair_required": bool(counts["triggered_but_not_executed"]),
        "message": "检测到条件已满足但 tracker 未执行" if status == "error" else
                   "部分候选缺少足够分钟证据" if status == "warning" else "tracker 触发与执行一致",
    }
