"""Read-only tracker trigger/execution reconciliation for Phase C."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta
from copy import deepcopy
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy import and_, or_

from app.models.analysis import AnalysisRun
from app.models.live_trading import LiveQuoteSample
from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.repositories import position_repo
from app.services.operational_health import load_operational_health, record_operational_health
from app.services.trigger_monitor import (
    DEFAULT_STOP_LOSS_CONFIRM_TICKS,
    _average_daily_volume,
    _age_days,
    _condition_hit,
    _default_pending_sell_condition,
    _env_float,
    _env_int,
    _f,
    _is_auto_stop_loss_item,
    _is_near_market_close,
    _latest_factor,
    _monitor_interval_sec,
    _normalize_condition_text,
    _pending_sell_condition_hit,
    _same_trading_session,
    _volume_ratio,
    evaluate_trigger_candidate,
    machine_condition_issue,
)
from app.utils.trading_dates import market_snapshot_date_for_run
from app.utils.time_utils import local_now

logger = logging.getLogger(__name__)

TRIGGER_AUDIT_SCHEMA_VERSION = 5
MARKET_CLOSE = time(15, 0)
MORNING_OPEN = time(9, 30)
MORNING_CLOSE = time(11, 30)
AFTERNOON_OPEN = time(13, 0)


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
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(
            str(value or "").replace("Z", "+00:00")
        ).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _timestamp_precision(value: Any) -> str:
    if isinstance(value, datetime):
        return "microsecond" if value.microsecond else "second"
    return "microsecond" if re.search(r"[T ]\d{2}:\d{2}:\d{2}\.\d+", str(value or "")) else "second"


def _inclusive_archive_end(value: Any) -> datetime | None:
    """Interpret legacy second-only archive timestamps as that whole second."""
    parsed = _as_datetime(value)
    if parsed is None or isinstance(value, datetime):
        return parsed
    has_fractional_seconds = bool(
        re.search(r"[T ]\d{2}:\d{2}:\d{2}\.\d+", str(value or "").strip())
    )
    return parsed if has_fractional_seconds else parsed.replace(microsecond=999999)


def _is_opening_expiry_archive(item: dict[str, Any], audit_date: date) -> bool:
    """A date-based expiry is a non-execution for the whole audit day."""
    if _as_date(item.get("archived_date")) != audit_date:
        return False
    return "交易日未触发买入条件" in str(item.get("archive_reason") or "")


def _candidate_in_scope(item: dict[str, Any], audit_date: date) -> bool:
    added = _as_date(item.get("effective_at") or item.get("added_date") or item.get("recommend_date"))
    archived = _as_date(item.get("archived_date"))
    return bool(added and added <= audit_date and (not archived or archived >= audit_date))


def _tracker_items(
    audit_date: date, tracker_state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    state = tracker_state if tracker_state is not None else position_repo.load_full()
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
        end = min(end, _inclusive_archive_end(item.get("archived_at")) or archived_at)
    if item.get("effective_at"):
        effective_at = _as_datetime(item["effective_at"])
        if not effective_at:
            return start, end, "规则缺少可审计的生效时间"
        start = max(start, effective_at)
    if item.get("status") == "superseded":
        archived_at = _as_datetime(item.get("archived_at"))
        if not archived_at:
            return start, end, "替换规则缺少精确失效时间"
        # Replacement lifetimes are half-open, unlike legacy second-only archives.
        end = min(end, archived_at - timedelta(microseconds=1))
    if end < start:
        return start, end, "候选生命周期时间窗无效"
    return start, end, ""


def _not_eligible_today(item: dict[str, Any], audit_date: date) -> bool:
    """Candidates created after the close start monitoring next trading day."""
    added_at = _as_datetime(item.get("added_at"))
    return bool(
        added_at
        and added_at.date() == audit_date
        and added_at.time() >= MARKET_CLOSE
    )


def _is_trading_session(value: datetime) -> bool:
    return (
        MORNING_OPEN <= value.time() <= MORNING_CLOSE
        or AFTERNOON_OPEN <= value.time() <= MARKET_CLOSE
    )


def _execution_times(event: dict[str, Any]) -> tuple[datetime | None, datetime | None, str]:
    """Return (market_time, committed_at, source) without trusting write time as a quote.

    New outbox events preserve the time of the quote that satisfied the rule and
    the later durable commit separately.  Older events only have a commit time;
    callers must treat those as legacy evidence rather than silently claiming an
    intraday trigger happened at that time.
    """
    quote_at = _as_datetime(event.get("quote_at"))
    if quote_at:
        return quote_at, _as_datetime(event.get("committed_at") or event.get("executed_at") or event.get("created_at")), "quote_at"
    signal_at = _as_datetime(event.get("signal_at"))
    if signal_at:
        return signal_at, _as_datetime(event.get("committed_at") or event.get("executed_at") or event.get("created_at")), "signal_at"
    return None, _as_datetime(event.get("committed_at") or event.get("executed_at") or event.get("created_at")), "legacy_commit"


def _recovered_candidate_from_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Read an archived candidate only when the outbox kept the complete row."""
    result = event.get("result") if isinstance(event.get("result"), dict) else {}
    candidate = result.get("item") if isinstance(result.get("item"), dict) else None
    if not isinstance(candidate, dict):
        return None
    item_id = str(event.get("item_id") or "")
    if not item_id or str(candidate.get("id") or "") != item_id:
        return None
    return candidate


def _buy_execution_evidence(
    db: Session, audit_date: date, state: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """Collect exact watchlist execution evidence plus legacy historical dates.

    Same-day execution needs a time and the exact tracker item/code.  A
    date-only historical position can still prove a candidate was already
    executed before this audit day, but never certifies an intraday trigger.
    """
    mapping: dict[str, list[dict[str, Any]]] = {}

    def add(
        item_id: Any,
        code: Any,
        when: datetime | date | None,
        source: str,
        precision: str = "date",
        *,
        committed_at: datetime | None = None,
        market_time_source: str = "",
        legacy_time_only: bool = False,
    ) -> None:
        key = str(item_id or "")
        normalized_code = str(code or "")
        if key and normalized_code and when is not None:
            mapping.setdefault(key, []).append({
                "time": when, "code": normalized_code, "source": source,
                "precision": precision,
                "committed_at": committed_at,
                "market_time_source": market_time_source,
                "legacy_time_only": legacy_time_only,
            })

    for event in state.get("execution_outbox", []):
        if str(event.get("kind") or "") != "watchlist":
            continue
        market_time, committed_at, market_time_source = _execution_times(event)
        raw_market_time = event.get("quote_at") or event.get("signal_at")
        # The durable outbox is authoritative only when it contains the
        # observation that caused the execution.  A legacy commit timestamp is
        # retained for compatibility but cannot prove intraday eligibility.
        executed_at = market_time or committed_at
        # The durable outbox is the authoritative same-day tracker evidence.
        if executed_at:
            add(
                event.get("item_id"), event.get("code"), executed_at,
                "execution_outbox", _timestamp_precision(raw_market_time or committed_at),
                committed_at=committed_at,
                market_time_source=market_time_source,
                legacy_time_only=market_time is None,
            )

    for bucket in ("open", "closed"):
        for position in state.get(bucket, []):
            item_id = position.get("source_watchlist_item_id")
            at = _as_datetime(position.get("entry_at"))
            entry_date = _as_date(position.get("entry_date"))
            if at:
                add(
                    item_id, position.get("code"), at, "tracker_position",
                    _timestamp_precision(position.get("entry_at")),
                )
            elif entry_date and entry_date < audit_date:
                add(item_id, position.get("code"), entry_date, "tracker_position_date")

    for position in db.query(Position).filter(Position.source_watchlist_item_id.isnot(None)).all():
        entry_date = _as_date(position.entry_date)
        if entry_date and entry_date < audit_date:
            add(position.source_watchlist_item_id, position.code, entry_date, "position_date")
        elif entry_date == audit_date:
            created_at = _as_datetime(position.created_at)
            if created_at and created_at.date() == audit_date:
                add(
                    position.source_watchlist_item_id, position.code, created_at,
                    "position", _timestamp_precision(position.created_at),
                )

    for outcome in (
        db.query(RecommendationOutcome)
        .filter(RecommendationOutcome.execution_status == "executed")
        .filter(RecommendationOutcome.watchlist_item_id.isnot(None))
        .all()
    ):
        execution_date = _as_date(outcome.execution_date)
        if execution_date and execution_date < audit_date:
            # Outcomes lack a reliable code/time, so only preserve their
            # historical date-only item evidence.
            mapping.setdefault(str(outcome.watchlist_item_id), []).append({
                "time": execution_date, "code": "", "source": "outcome_date",
            })
    return mapping


def _buy_execution_after_trigger(
    item: dict[str, Any],
    executions: list[dict[str, Any]],
    trigger_time: datetime,
    cutoff: datetime,
    audit_date: date,
) -> tuple[bool, bool, bool]:
    """Return (executed, ambiguous_second_precision, evidence_insufficient)."""
    code = str(item.get("code") or "")
    ambiguous = False
    insufficient = False
    for evidence in executions:
        value = evidence["time"]
        if isinstance(value, datetime):
            if evidence.get("code") == code and trigger_time <= value <= cutoff:
                if evidence.get("legacy_time_only") and not _is_trading_session(value):
                    insufficient = True
                    continue
                return True, False, False
            if (
                evidence.get("code") == code
                and evidence.get("precision") == "second"
                and value.replace(microsecond=0) == trigger_time.replace(microsecond=0)
                and value <= cutoff
            ):
                ambiguous = True
        elif value < audit_date:
            # Historic date-only evidence remains readable for migrated data.
            return True, False, False
    return False, ambiguous, insufficient


def _empty_counts() -> dict[str, int]:
    return {
        "triggered_and_executed": 0,
        "executed_outside_eligible_window": 0,
        "condition_not_met": 0,
        "not_eligible_today": 0,
        "triggered_but_not_executed": 0,
        "executed_without_confirmed_trigger": 0,
        "evidence_insufficient": 0,
        "rule_expired": 0,
        "rule_unparseable": 0,
    }


def _same_day_exact_execution(
    events: list[dict[str, Any]], audit_date: date,
) -> dict[str, Any] | None:
    for event in events or []:
        executed_at = event.get("time")
        if isinstance(executed_at, datetime) and executed_at.date() == audit_date:
            return event
    return None


def _outside_trading_session_execution(
    events: list[dict[str, Any]], audit_date: date,
) -> dict[str, Any] | None:
    for event in events or []:
        executed_at = event.get("time")
        if event.get("legacy_time_only"):
            # A post-close commit may have been caused by a valid 14:59 quote.
            # Only the preserved market observation can prove a window breach.
            continue
        if not isinstance(executed_at, datetime) or executed_at.date() != audit_date:
            continue
        if not _is_trading_session(executed_at):
            return event
    return None


def _sell_execution_evidence(state: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Return exact pending-sell executions; date-only rows are not intraday proof."""
    mapping: dict[str, list[dict[str, Any]]] = {}
    for event in state.get("execution_outbox", []):
        if str(event.get("kind") or "") != "pending_sell":
            continue
        item_id = str(event.get("item_id") or "")
        market_time, committed_at, market_time_source = _execution_times(event)
        raw_market_time = event.get("quote_at") or event.get("signal_at")
        executed_at = market_time or committed_at
        position_id = str(event.get("position_id") or "")
        code = str(event.get("code") or "")
        if not item_id or not executed_at or not position_id or not code:
            continue
        mapping.setdefault(item_id, []).append({
            "item_id": item_id,
            "time": executed_at,
            "position_id": position_id,
            "code": code,
            "source": "execution_outbox",
            "precision": _timestamp_precision(raw_market_time or committed_at),
            "committed_at": committed_at,
            "market_time_source": market_time_source,
            "legacy_time_only": market_time is None,
            "price": event.get("price"),
        })

    for item in state.get("pending_sells_archive", []):
        if str(item.get("status") or "") != "executed":
            continue
        item_id = str(item.get("id") or "")
        executed_at = _as_datetime(item.get("executed_at"))
        position_id = str(item.get("position_id") or "")
        code = str(item.get("code") or "")
        if not item_id or not executed_at or not position_id or not code:
            continue
        mapping.setdefault(item_id, []).append({
            "item_id": item_id,
            "time": executed_at,
            "position_id": position_id,
            "code": code,
            "source": "pending_sells_archive",
            "precision": _timestamp_precision(item.get("executed_at")),
            "legacy_time_only": True,
        })
    return mapping


def _matching_sell_execution_evidence(
    item: dict[str, Any], rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep only exact pending-sell/position/code evidence for this item."""
    item_id = str(item.get("id") or "")
    position_id = str(item.get("position_id") or "")
    code = str(item.get("code") or "")
    return [
        row for row in rows
        if str(row.get("item_id") or "") == item_id
        and str(row.get("position_id") or "") == position_id
        and str(row.get("code") or "") == code
    ]


def _sell_outbox_key(row: dict[str, Any]) -> str:
    committed_at = row.get("committed_at")
    return "|".join((
        str(row.get("item_id") or ""),
        str(row.get("position_id") or ""),
        str(row.get("code") or ""),
        row.get("time").isoformat() if isinstance(row.get("time"), datetime) else "",
        committed_at.isoformat() if isinstance(committed_at, datetime) else "",
    ))


def _same_day_committed_sell_execution(
    item: dict[str, Any], audit_date: date, rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """A durable, exact outbox record is completion evidence even without samples."""
    for row in _matching_sell_execution_evidence(item, rows):
        if str(row.get("source") or "") != "execution_outbox":
            continue
        committed_at = row.get("committed_at")
        execution_time = row.get("time")
        if not isinstance(committed_at, datetime) or not isinstance(execution_time, datetime):
            continue
        if execution_time.date() == audit_date or committed_at.date() == audit_date:
            return row
    return None


def _tracker_sell_items(
    audit_date: date,
    state: dict[str, Any],
    evidence: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    items = list(state.get("pending_sells", []))
    items.extend(state.get("pending_sells_archive", []))
    by_id: dict[str, dict[str, Any]] = {}
    for raw in items:
        item_id = str(raw.get("id") or "")
        if not item_id:
            continue
        item = deepcopy(raw)
        archived_date = _as_date(
            item.get("archived_date")
            or item.get("executed_date")
            or item.get("cancelled_date")
        )
        if archived_date:
            item["archived_date"] = archived_date.isoformat()
            if not item.get("archived_at"):
                matching_evidence = _matching_sell_execution_evidence(
                    item, evidence.get(item_id, []),
                )
                exact = [
                    row["time"] for row in matching_evidence
                    if row.get("time") and row["time"].date() == archived_date
                ]
                if exact:
                    item["archived_at"] = min(exact).isoformat()
        if _candidate_in_scope(item, audit_date):
            by_id[item_id] = item
    return list(by_id.values())


def _sell_execution_after_trigger(
    item: dict[str, Any],
    trigger_time: datetime,
    audit_date: date,
    evidence: dict[str, list[dict[str, Any]]],
) -> tuple[bool, bool, bool]:
    item_id = str(item.get("id") or "")
    position_id = str(item.get("position_id") or "")
    code = str(item.get("code") or "")
    cutoff = datetime.combine(audit_date, time.max)
    ambiguous = False
    insufficient = False
    for row in evidence.get(item_id, []):
        if row.get("position_id") != position_id or row.get("code") != code:
            continue
        if trigger_time <= row["time"] <= cutoff:
            if row.get("legacy_time_only") and not _is_trading_session(row["time"]):
                insufficient = True
                continue
            return True, False, False
        if (
            row.get("precision") == "second"
            and row["time"].replace(microsecond=0) == trigger_time.replace(microsecond=0)
            and row["time"] <= cutoff
        ):
            ambiguous = True
    return False, ambiguous, insufficient


def _sell_has_date_only_execution(item: dict[str, Any], audit_date: date) -> bool:
    return (
        str(item.get("status") or "") == "executed"
        and _as_date(item.get("executed_date")) == audit_date
        and _as_datetime(item.get("executed_at")) is None
    )


def _evaluate_sell_sample(
    item: dict[str, Any],
    sample: LiveQuoteSample,
    *,
    audit_date: date,
    volume_ratio: float,
    factor: dict[str, Any] | None,
    replay: dict[str, Any],
) -> dict[str, Any]:
    """Historical equivalent of pending-sell evaluation using the sample timestamp."""
    sample_time = sample.sampled_at
    version_boundary = bool(item.get("effective_at") or (
        item.get("status") == "superseded" and _as_date(item.get("archived_at")) == audit_date))
    if version_boundary:
        sample_time = _as_datetime(getattr(sample, "quote_at", None))
        if sample_time is None:
            return {"action": "pending", "reason": "缺少上游报价时间，无法核对规则生效边界"}
        start, end, error = _candidate_window(item, audit_date)
        if error or not start <= sample_time <= end:
            return {"action": "pending", "reason": "缺少规则生命周期内的有效报价证据"}
        if not start <= sample.sampled_at <= end:
            return {"action": "pending", "reason": "缺少规则有效期内已采集的报价证据，跨版本迟到报价不能证明可执行"}
    price = _f(sample.price)
    quote = {
        "price": price,
        "change_pct": sample.change_pct,
        "volume": sample.volume,
    }
    base = {"action": "pending", "reason": ""}
    max_days = int(_f(item.get("candidate_valid_days") or item.get("max_active_days"), 21) or 21)
    if item.get("effective_at"):
        effective_at = _as_datetime(item["effective_at"])
        if not effective_at or sample_time < effective_at:
            return {**base, "rule_status": "not_effective", "reason": "缺少规则生效后的可信行情时间"}

    if _is_auto_stop_loss_item(item):
        stop_price = _f(item.get("exit_price") or item.get("stop_loss"))
        if price <= 0 or stop_price <= 0:
            return {**base, "reason": "自动止损待卖缺少现价或止损价"}
        previous_time = replay.get("last_stop_sample")
        if price > stop_price:
            replay["stop_hits"] = 0
            replay["last_stop_sample"] = sample_time
            return {**base, "reason": f"自动止损未触发：现价 {price:.2f} > 止损 {stop_price:.2f}"}
        if (
            previous_time is None
            or not _same_trading_session(previous_time, sample_time)
            or (sample_time - previous_time).total_seconds() > _monitor_interval_sec() * 2.5
        ):
            replay["stop_hits"] = 0
        replay["stop_hits"] = int(replay.get("stop_hits") or 0) + 1
        replay["last_stop_sample"] = sample_time
        required = max(1, _env_int("STOP_LOSS_CONFIRM_TICKS", DEFAULT_STOP_LOSS_CONFIRM_TICKS))
        volume_threshold = max(1.0, _env_float("STOP_LOSS_VOLUME_RATIO", 1.5))
        if replay["stop_hits"] >= required:
            reason = f"连续 {replay['stop_hits']}/{required} 次低于止损"
        elif volume_ratio > 0 and volume_ratio >= volume_threshold:
            reason = f"跌破止损且盘中估算量比 {volume_ratio:.2f}x >= {volume_threshold:.2f}x"
        elif _is_near_market_close(sample_time):
            reason = "尾盘仍低于止损"
        else:
            return {
                **base,
                "reason": f"自动止损确认中：现价 {price:.2f} <= 止损 {stop_price:.2f}",
            }
        return {
            **base,
            "action": "trigger",
            "reason": f"自动止损触发：现价 {price:.2f} <= 止损 {stop_price:.2f}，{reason}",
        }

    if max_days > 0 and _age_days(item.get("added_date"), as_of_date=audit_date) >= max_days:
        return {**base, "rule_status": "expired", "reason": f"超过待卖有效期 {max_days} 个交易日，需人工复核"}

    if item.get("execute_on_next_quote"):
        return {**base, "action": "trigger", "reason": f"下一有效行情退出：现价 {price:.2f}"}

    hit, reason, parsed = _pending_sell_condition_hit(
        item, quote, volume_ratio=volume_ratio, factor=factor,
    )
    if not parsed:
        return {**base, "rule_status": "unparseable", "reason": reason}
    if not hit:
        return {**base, "reason": f"待卖未触发：{reason}" if parsed else reason}
    if not item.get("early_exit_guard"):
        return {**base, "action": "trigger", "reason": f"待卖条件满足：{reason}"}

    required = max(2, int(_f(item.get("required_close_confirmations"), 2) or 2))
    prior_dates = {
        value for value in item.get("exit_guard_confirm_dates", [])
        if _as_date(value) and _as_date(value) < audit_date
    }
    if not _is_near_market_close(sample_time):
        return {**base, "reason": f"中长期提前退出保护：条件已满足，等待尾盘确认（{len(prior_dates)}/{required}）"}
    if len(prior_dates) + 1 < required:
        return {**base, "reason": f"中长期提前退出保护：尾盘确认 {len(prior_dates) + 1}/{required}"}
    return {
        **base,
        "action": "trigger",
        "reason": f"待卖条件连续 {required} 个交易日尾盘确认：{reason}",
    }


def _audit_tracker_sells(
    db: Session,
    audit_date: date,
    state: dict[str, Any],
) -> dict[str, Any]:
    evidence = _sell_execution_evidence(state)
    rows: list[dict[str, Any]] = []
    counts = _empty_counts()
    audited_outbox_keys: set[str] = set()
    day_start = datetime.combine(audit_date, time.min)
    day_end = datetime.combine(audit_date, time.max)

    for item in _tracker_sell_items(audit_date, state, evidence):
        item_id = str(item.get("id") or "")
        code = str(item.get("code") or "")
        item_evidence = _matching_sell_execution_evidence(item, evidence.get(item_id, []))
        committed_execution = _same_day_committed_sell_execution(
            item, audit_date, item_evidence,
        )
        sample_start, sample_end, window_error = _candidate_window(item, audit_date)
        trigger = None
        late_execution = None
        evidence_issues: list[str] = []
        conclusive_seen = False
        rule_problem = None
        invalid_window_execution = _outside_trading_session_execution(
            item_evidence, audit_date,
        )
        if invalid_window_execution:
            late_execution = invalid_window_execution
            reason = "待卖项在非交易时段发生成交，违反交易窗口约束"
            state_name = "executed_outside_eligible_window"
            samples = []
        elif _not_eligible_today(item, audit_date):
            late_execution = _same_day_exact_execution(item_evidence, audit_date)
            if late_execution:
                reason = "待卖项在收盘后创建但当日仍发生成交，违反非交易窗口约束"
                state_name = "executed_outside_eligible_window"
            else:
                reason = "待卖项在收盘后创建，下一交易日才进入分钟触发监控"
                state_name = "not_eligible_today"
            samples = []
        elif item.get("is_reduce") and not str(item.get("reduce_to") or "").strip():
            reason = "减仓规则缺少唯一 reduce_to，无法安全执行"
            state_name = "evidence_insufficient"
            samples = []
        elif window_error:
            reason = (
                "待卖项标记当日已执行，但缺少可核对的精确成交时间"
                if _sell_has_date_only_execution(item, audit_date)
                else window_error
            )
            state_name = "evidence_insufficient"
            samples = []
        elif committed_execution and not (sample_start <= committed_execution["time"] <= sample_end):
            state_name = "executed_outside_eligible_window"
            reason = "成交报价时间不在该规则版本的有效区间内"
            late_execution = committed_execution
            samples = []
        elif committed_execution and not _is_auto_stop_loss_item(item) and _age_days(
            item.get("added_date"), as_of_date=audit_date,
        ) >= int(_f(item.get("candidate_valid_days") or item.get("max_active_days"), 21) or 21):
            state_name = "executed_outside_eligible_window"
            reason = "待卖规则已过期但仍存在成交"
            late_execution = committed_execution
            samples = []
        elif committed_execution and item.get("effective_at") and not item.get("early_exit_guard"):
            hit, proof, parsed = _pending_sell_condition_hit(item, {"price": committed_execution.get("price")})
            late_execution = committed_execution
            samples = []
            if committed_execution.get("legacy_time_only") or not parsed or item.get("early_exit_guard"):
                state_name, reason = "evidence_insufficient", "成交事实存在，但缺少完整触发保护条件证据"
            elif not hit:
                state_name, reason = "executed_without_confirmed_trigger", "成交价格未满足该版本结构化条件"
            else:
                state_name, reason = "triggered_and_executed", proof
                audited_outbox_keys.add(_sell_outbox_key(committed_execution))
        elif committed_execution and not (item.get("effective_at") and item.get("early_exit_guard")):
            state_name = "triggered_and_executed"
            reason = "已由 execution_outbox 的待卖项、持仓、股票和提交时间精确关联成交"
            late_execution = committed_execution
            audited_outbox_keys.add(_sell_outbox_key(committed_execution))
            samples = []
        else:
            samples = (
                db.query(LiveQuoteSample)
                .filter(LiveQuoteSample.code == code)
                .filter(or_(
                    and_(LiveQuoteSample.sampled_at >= max(day_start, sample_start),
                         LiveQuoteSample.sampled_at <= min(day_end, sample_end)),
                    and_(LiveQuoteSample.quote_at >= max(day_start, sample_start),
                         LiveQuoteSample.quote_at <= min(day_end, sample_end)),
                ))
                .order_by(LiveQuoteSample.sampled_at.asc(), LiveQuoteSample.id.asc())
                .all()
            )
            average_daily_volume = _average_daily_volume(db, code, audit_date)
            replay: dict[str, Any] = {}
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
                decision = _evaluate_sell_sample(
                    item, sample, audit_date=audit_date,
                    volume_ratio=volume_ratio, factor=factor, replay=replay,
                )
                if decision.get("action") == "trigger":
                    trigger = {
                        "time": (getattr(sample, "quote_at", None) or sample_time).isoformat(),
                        "price": sample.price,
                        "volume_ratio": round(volume_ratio, 4),
                        "reason": decision.get("reason", ""),
                    }
                    break
                decision_reason = str(decision.get("reason") or "")
                if decision.get("rule_status") in {"expired", "unparseable"}:
                    rule_problem = ("rule_" + decision["rule_status"], decision_reason)
                    continue
                if any(token in decision_reason for token in ("缺少", "样本不足", "无法机器", "不可安全")):
                    evidence_issues.append(decision_reason)
                else:
                    conclusive_seen = True

            if trigger:
                trigger_time = _as_datetime(trigger["time"])
                executed, ambiguous_execution, incomplete_execution_evidence = (
                    _sell_execution_after_trigger(item, trigger_time, audit_date, {item_id: item_evidence})
                    if trigger_time else (False, False, False)
                )
                if executed:
                    state_name, reason = "triggered_and_executed", trigger["reason"]
                    if committed_execution:
                        audited_outbox_keys.add(_sell_outbox_key(committed_execution))
                elif ambiguous_execution:
                    state_name, reason = (
                        "evidence_insufficient",
                        f"{trigger['reason']}；成交仅有秒级时间，无法证明同秒内先触发后成交",
                    )
                elif incomplete_execution_evidence:
                    state_name, reason = (
                        "evidence_insufficient",
                        f"{trigger['reason']}；成交只保留非交易时段的落库时间，缺少可信行情时间",
                    )
                elif _sell_has_date_only_execution(item, audit_date):
                    state_name, reason = (
                        "evidence_insufficient",
                        f"{trigger['reason']}；待卖项标记当日已执行，但缺少可核对的精确成交时间",
                    )
                else:
                    state_name, reason = (
                        "triggered_but_not_executed",
                        f"{trigger['reason']}；未找到同一待卖项、持仓和股票在触发后且审计截止前的执行证据",
                    )
            elif rule_problem:
                state_name, reason = rule_problem
            elif not samples:
                state_name, reason = "evidence_insufficient", "当日没有分钟行情样本"
            elif evidence_issues:
                state_name, reason = "evidence_insufficient", evidence_issues[-1]
            elif conclusive_seen:
                state_name, reason = "condition_not_met", "当日已有完整样本，但未满足待卖执行规则"
            else:
                state_name, reason = (
                    "evidence_insufficient",
                    evidence_issues[-1] if evidence_issues else "分钟证据不足，无法完整回放待卖规则",
                )

        counts[state_name] += 1
        rows.append({
            "scope": "tracker_sell", "pending_sell_id": item_id,
            "position_id": str(item.get("position_id") or ""),
            "code": code, "name": str(item.get("name") or ""),
            "state": state_name, "reason": reason, "trigger": trigger,
            "execution_evidence": late_execution,
            "is_reduce": bool(item.get("is_reduce")),
        })

    outbox_rows = [
        row
        for item_rows in evidence.values()
        for row in item_rows
        if str(row.get("source") or "") == "execution_outbox"
        and isinstance(row.get("time"), datetime)
        and row["time"].date() == audit_date
        and isinstance(row.get("committed_at"), datetime)
    ]
    outbox_keys = {_sell_outbox_key(row) for row in outbox_rows}
    outbox_consistency = {
        "execution_outbox_count": len(outbox_keys),
        "outbox_triggered_and_executed_count": len(audited_outbox_keys),
        "triggered_and_executed_count": counts["triggered_and_executed"],
        "consistent": outbox_keys == audited_outbox_keys,
        "unreconciled_outbox_count": len(outbox_keys - audited_outbox_keys),
    }
    status = (
        "error" if counts["triggered_but_not_executed"] or counts["executed_outside_eligible_window"] or counts["executed_without_confirmed_trigger"]
        or not outbox_consistency["consistent"]
        else "warning" if counts["evidence_insufficient"] or counts["rule_expired"] or counts["rule_unparseable"]
        else "ok"
    )
    return {
        "scope": "tracker_sell", "audit_date": str(audit_date), "status": status,
        "counts": counts, "items": rows,
        "outbox_consistency": outbox_consistency,
        "repair_required": bool(
            counts["triggered_but_not_executed"] or counts["executed_outside_eligible_window"]
            or counts["executed_without_confirmed_trigger"]
            or counts["rule_expired"] or counts["rule_unparseable"]
            or not outbox_consistency["consistent"]
        ),
        "message": "待卖 execution_outbox 与审计成功数量不一致" if not outbox_consistency["consistent"] else
                   "检测到待卖项在非交易窗口成交" if counts["executed_outside_eligible_window"] else
                   "检测到待卖条件满足但 tracker 未执行" if status == "error" else
                   "待卖规则已过期或不可解析，需人工修复" if counts["rule_expired"] or counts["rule_unparseable"] else
                   "部分待卖项缺少足够分钟或成交证据" if status == "warning" else
                   "tracker 待卖触发与执行一致",
    }


def audit_tracker_trigger_execution(db: Session, audit_date: date) -> dict[str, Any]:
    """Replay tracker candidates using only evidence available at each sample time."""
    tracker_state = position_repo.require_tracker_state_ready(
        db, operation="收盘触发执行审计",
    )
    execution_evidence = _buy_execution_evidence(db, audit_date, tracker_state)
    tracker_items = _tracker_items(audit_date, tracker_state)
    tracker_item_ids = {str(item.get("id") or "") for item in tracker_items}
    rows: list[dict[str, Any]] = []
    counts = _empty_counts()

    start = datetime.combine(audit_date, time.min)
    end = datetime.combine(audit_date, time.max)
    for item in tracker_items:
        item_id = str(item.get("id") or "")
        code = str(item.get("code") or "")
        invalid_window_execution = _outside_trading_session_execution(
            execution_evidence.get(item_id, []), audit_date,
        )
        not_eligible_today = _not_eligible_today(item, audit_date)
        same_day_ineligible_execution = (
            _same_day_exact_execution(execution_evidence.get(item_id, []), audit_date)
            if not_eligible_today else None
        )
        if invalid_window_execution or same_day_ineligible_execution or not_eligible_today:
            late_execution = invalid_window_execution or same_day_ineligible_execution
            state = (
                "executed_outside_eligible_window" if late_execution
                else "not_eligible_today"
            )
            counts[state] += 1
            rows.append({
                "scope": "tracker", "watchlist_item_id": item_id, "code": code,
                "name": str(item.get("name") or ""), "state": state,
                "reason": (
                    "候选在非交易时段发生成交，违反交易窗口约束"
                    if invalid_window_execution
                    else "候选在收盘后创建但当日已有成交证据，违反候选生命周期约束"
                    if same_day_ineligible_execution
                    else "候选在收盘后创建，下一交易日才进入分钟触发监控"
                ),
                "trigger": None,
                "execution_evidence": late_execution,
            })
            continue
        if _is_opening_expiry_archive(item, audit_date):
            counts["condition_not_met"] += 1
            rows.append({
                "scope": "tracker", "watchlist_item_id": item_id, "code": code,
                "name": str(item.get("name") or ""), "state": "condition_not_met",
                "reason": "候选在开盘有效期检查时到期归档，当日未进入触发监控，非漏单",
                "trigger": None, "archive_status": "expired_before_monitor",
            })
            continue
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
                    "time": sample_time.isoformat(),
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

        execution_without_trigger = _same_day_exact_execution(
            execution_evidence.get(item_id, []), audit_date,
        )
        if trigger:
            trigger_time = _as_datetime(trigger["time"])
            execution_cutoff = min(end, sample_end)
            executed, ambiguous_execution, incomplete_execution_evidence = (
                _buy_execution_after_trigger(
                    item, execution_evidence.get(item_id, []), trigger_time,
                    execution_cutoff, audit_date,
                ) if trigger_time else (False, False, False)
            )
            if executed:
                state, reason = "triggered_and_executed", trigger["reason"]
            elif ambiguous_execution:
                state, reason = (
                    "evidence_insufficient",
                    f"{trigger['reason']}；成交仅有秒级时间，无法证明同秒内先触发后成交",
                )
            elif incomplete_execution_evidence:
                state, reason = (
                    "evidence_insufficient",
                    f"{trigger['reason']}；成交只保留非交易时段的落库时间，缺少可信行情时间",
                )
            else:
                state, reason = (
                    "triggered_but_not_executed",
                    f"{trigger['reason']}；未找到同一待买项和股票在触发后且审计截止前的执行证据",
                )
        elif execution_without_trigger:
            state = "executed_without_confirmed_trigger"
            reason = (
                "候选当日已有精确成交证据，但审计未能复现完整触发条件；"
                + (
                    evidence_issues[-1]
                    if evidence_issues else
                    "当日样本未证明触发规则成立"
                )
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
            "execution_evidence": execution_without_trigger if state == "executed_without_confirmed_trigger" else None,
        })

    # Legacy versions can remove a successful candidate without preserving its
    # terminal archive row.  Recovery is intentionally stricter than ordinary
    # replay: an outbox write by itself cannot prove when a market condition was
    # observed, nor whether the candidate was eligible at that moment.
    for event in tracker_state.get("execution_outbox", []):
        if str(event.get("kind") or "") != "watchlist":
            continue
        item_id = str(event.get("item_id") or "")
        market_time, committed_at, market_time_source = _execution_times(event)
        event_date = (market_time or committed_at)
        if (
            not item_id
            or item_id in tracker_item_ids
            or not event_date
            or event_date.date() != audit_date
        ):
            continue
        result = event.get("result") if isinstance(event.get("result"), dict) else {}
        details = result.get("item") if isinstance(result.get("item"), dict) else result
        recovered_candidate = _recovered_candidate_from_event(event)
        execution_evidence = {
            "market_time": market_time.isoformat() if market_time else None,
            "market_time_source": market_time_source,
            "committed_at": committed_at.isoformat() if committed_at else None,
        }
        if market_time is None:
            state = "evidence_insufficient"
            reason = "历史终态候选缺失，outbox 仅保留落库时间，无法证明触发行情时间与候选资格"
        elif not _is_trading_session(market_time):
            state = "executed_outside_eligible_window"
            reason = "历史终态候选缺失，但可信行情时间位于非交易时段，不能认定为正常成交"
        elif recovered_candidate is None:
            state = "evidence_insufficient"
            reason = "历史终态候选缺失，outbox 未保留候选生命周期，无法证明成交时仍具备执行资格"
        else:
            window_start, window_end, window_error = _candidate_window(
                recovered_candidate, audit_date,
            )
            if (
                window_error
                or _not_eligible_today(recovered_candidate, audit_date)
                or not (window_start <= market_time <= window_end)
            ):
                state = "executed_outside_eligible_window"
                reason = (
                    "历史恢复的行情时间不在候选可执行生命周期内"
                    if not window_error else window_error
                )
            else:
                state = "triggered_and_executed"
                reason = "历史终态候选缺失，已由候选生命周期与可信行情/提交时间恢复成交事实"
        counts[state] += 1
        rows.append({
            "scope": "tracker", "watchlist_item_id": item_id,
            "code": str(event.get("code") or details.get("code") or ""),
            "name": str(details.get("name") or event.get("code") or ""),
            "state": state,
            "reason": reason,
            "trigger": {
                "time": market_time.isoformat() if market_time else None,
                "price": event.get("price"),
                "reason": str(
                    (event.get("notification_payload") or {}).get("reason")
                    if isinstance(event.get("notification_payload"), dict)
                    else ""
                ),
            },
            "evidence_source": "execution_outbox",
            "execution_evidence": execution_evidence,
            "lifecycle_recovered": True,
        })

    buy_status = (
        "error"
        if (
            counts["triggered_but_not_executed"]
            or counts["executed_outside_eligible_window"]
            or counts["executed_without_confirmed_trigger"]
        )
        else "warning" if counts["evidence_insufficient"] else "ok"
    )
    buy_report = {
        "scope": "tracker_buy", "audit_date": str(audit_date), "status": buy_status,
        "counts": counts, "items": rows,
        "repair_required": bool(
            counts["triggered_but_not_executed"]
            or counts["executed_outside_eligible_window"]
            or counts["executed_without_confirmed_trigger"]
        ),
    }
    sell_report = _audit_tracker_sells(db, audit_date, tracker_state)
    status = (
        "error" if "error" in (buy_status, sell_report["status"])
        else "warning" if "warning" in (buy_status, sell_report["status"])
        else "ok"
    )
    return {
        "scope": "tracker", "audit_date": str(audit_date), "status": status,
        # Backward-compatible aliases remain buy-only; never mix buy/sell statistics.
        "counts": counts, "items": rows,
        "scopes": {"tracker_buy": buy_report, "tracker_sell": sell_report},
        "counts_by_scope": {
            "tracker_buy": counts,
            "tracker_sell": sell_report["counts"],
        },
        "repair_required": bool(
            buy_report["repair_required"] or sell_report["repair_required"]
        ),
        "message": "检测到 tracker 未确认触发条件却已成交" if counts["executed_without_confirmed_trigger"] else
                   "检测到 tracker 在非交易窗口成交" if (
            counts["executed_outside_eligible_window"]
            or sell_report["counts"]["executed_outside_eligible_window"]
        ) else
                   "检测到 tracker 待买或待卖条件满足但未执行" if status == "error" else
                   "部分 tracker 待买或待卖项缺少足够证据" if status == "warning" else
                   "tracker 待买与待卖触发执行一致",
    }


def run_trigger_execution_audit(
    db: Session,
    audit_date: date | datetime | str | None,
    *,
    run_id: int | None = None,
) -> dict[str, Any]:
    """Run and persist the tracker audit without interrupting its caller."""
    normalized_date = _as_date(audit_date)
    if normalized_date is None:
        result: dict[str, Any] = {
            "scope": "tracker",
            "audit_date": str(audit_date or ""),
            "status": "warning",
            "counts": {},
            "items": [],
            "message": "审计运行失败：缺少有效 audit_date",
            "audit_completed": False,
            "audit_schema_version": TRIGGER_AUDIT_SCHEMA_VERSION,
        }
    else:
        try:
            result = audit_tracker_trigger_execution(db, normalized_date)
        except Exception as exc:
            logger.warning("[trigger-audit] 审计失败（不影响主流程）: %s", exc)
            result = {
                "scope": "tracker",
                "audit_date": str(normalized_date),
                "status": "warning",
                "counts": {},
                "items": [],
                "message": f"审计运行失败：{exc}",
                "audit_completed": False,
                "audit_schema_version": TRIGGER_AUDIT_SCHEMA_VERSION,
            }

    if "audit_completed" not in result:
        result = {
            **result,
            "audit_completed": True,
            "audit_schema_version": TRIGGER_AUDIT_SCHEMA_VERSION,
        }

    # Keep the in-memory result and the health record explicitly tied to the
    # run that requested the audit, so diagnostics can reject stale results.
    result = {**result, "run_id": run_id}
    try:
        record_operational_health("trigger_execution_audit", result, run_id=run_id)
    except Exception as exc:
        logger.warning("[trigger-audit] 健康记录失败（不影响主流程）: %s", exc)
    return result


def reconcile_latest_completed_trigger_audit(db: Session) -> dict[str, Any]:
    """Refresh a missing/stale audit record for the newest completed run."""
    try:
        run = (
            db.query(AnalysisRun)
            .filter(AnalysisRun.status == "completed")
            .order_by(AnalysisRun.id.desc())
            .first()
        )
        if run is None:
            return {"status": "noop", "message": "没有已完成的 pipeline run"}

        audit_date = market_snapshot_date_for_run(run)
        if audit_date is None:
            logger.warning("[trigger-audit] run#%s 缺少 market snapshot date，跳过启动对账", run.id)
            return {
                "status": "warning",
                "run_id": run.id,
                "message": "最新 completed run 缺少 market snapshot date",
            }

        record = load_operational_health().get("trigger_execution_audit") or {}
        value = record.get("value") if isinstance(record, dict) else {}
        recorded_at = _as_datetime(record.get("recorded_at")) if isinstance(record, dict) else None
        record_is_fresh = bool(
            recorded_at is not None
            and recorded_at <= local_now()
            and (run.completed_at is None or recorded_at >= run.completed_at)
        )
        completed_audit = bool(
            isinstance(value, dict)
            and value.get("audit_completed") is True
            and value.get("audit_schema_version") == TRIGGER_AUDIT_SCHEMA_VERSION
            and isinstance(value.get("scopes"), dict)
            and {"tracker_buy", "tracker_sell"}.issubset(value["scopes"])
            and isinstance(value.get("counts_by_scope"), dict)
            and {"tracker_buy", "tracker_sell"}.issubset(value["counts_by_scope"])
        )
        if (
            isinstance(value, dict)
            and record.get("run_id") == run.id
            and str(value.get("audit_date") or "") == str(audit_date)
            and record_is_fresh
            and completed_audit
        ):
            return {
                "status": "noop",
                "run_id": run.id,
                "audit_date": str(audit_date),
                "message": "最新 completed run 已有匹配审计记录",
            }
        return run_trigger_execution_audit(db, audit_date, run_id=run.id)
    except Exception as exc:
        logger.warning("[trigger-audit] 启动对账失败（不影响启动）: %s", exc)
        return {"status": "warning", "message": f"启动审计对账失败：{exc}"}
