"""Read-only tracker trigger/execution reconciliation for Phase C."""

from __future__ import annotations

from datetime import date, datetime, time
from copy import deepcopy
from typing import Any

from sqlalchemy.orm import Session

from app.models.live_trading import LiveQuoteSample
from app.models.position import Position
from app.models.recommendation_outcome import RecommendationOutcome
from app.repositories import position_repo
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
    _same_trading_session,
    _volume_ratio,
    evaluate_trigger_candidate,
    machine_condition_issue,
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


def _empty_counts() -> dict[str, int]:
    return {
        "triggered_and_executed": 0,
        "condition_not_met": 0,
        "triggered_but_not_executed": 0,
        "evidence_insufficient": 0,
    }


def _sell_execution_evidence(state: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Return exact pending-sell executions; date-only rows are not intraday proof."""
    mapping: dict[str, list[dict[str, Any]]] = {}
    for event in state.get("execution_outbox", []):
        if str(event.get("kind") or "") != "pending_sell":
            continue
        item_id = str(event.get("item_id") or "")
        executed_at = _as_datetime(event.get("created_at"))
        position_id = str(event.get("position_id") or "")
        code = str(event.get("code") or "")
        if not item_id or not executed_at or not position_id or not code:
            continue
        mapping.setdefault(item_id, []).append({
            "time": executed_at,
            "position_id": position_id,
            "code": code,
            "source": "execution_outbox",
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
            "time": executed_at,
            "position_id": position_id,
            "code": code,
            "source": "pending_sells_archive",
        })
    return mapping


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
                exact = [
                    row["time"] for row in evidence.get(item_id, [])
                    if row.get("time") and row["time"].date() == archived_date
                ]
                if exact:
                    item["archived_at"] = min(exact).isoformat(timespec="seconds")
        if _candidate_in_scope(item, audit_date):
            by_id[item_id] = item
    return list(by_id.values())


def _sell_execution_after_trigger(
    item: dict[str, Any],
    trigger_time: datetime,
    audit_date: date,
    evidence: dict[str, list[dict[str, Any]]],
) -> bool:
    item_id = str(item.get("id") or "")
    position_id = str(item.get("position_id") or "")
    code = str(item.get("code") or "")
    cutoff = datetime.combine(audit_date, time.max)
    return any(
        row.get("position_id") == position_id
        and row.get("code") == code
        and trigger_time <= row["time"] <= cutoff
        for row in evidence.get(item_id, [])
    )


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
    price = _f(sample.price)
    quote = {
        "price": price,
        "change_pct": sample.change_pct,
        "volume": sample.volume,
    }
    base = {"action": "pending", "reason": ""}
    max_days = int(_f(item.get("candidate_valid_days") or item.get("max_active_days"), 21) or 21)
    if max_days > 0 and _age_days(item.get("added_date"), as_of_date=audit_date) >= max_days:
        return {**base, "reason": f"超过待卖有效期 {max_days} 个交易日，需人工复核"}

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

    if item.get("execute_on_next_quote"):
        return {**base, "action": "trigger", "reason": f"下一有效行情退出：现价 {price:.2f}"}

    condition = _normalize_condition_text(
        item.get("trigger_condition") or _default_pending_sell_condition(item)
    )
    if not condition:
        return {**base, "reason": "缺少参考卖价/触发条件，暂不自动卖出"}
    issue = machine_condition_issue(condition, mode="trigger")
    if issue:
        return {**base, "reason": f"待卖条件不可安全自动判定：{issue}"}
    hit, reason, parsed = _condition_hit(
        condition,
        quote,
        volume_ratio=volume_ratio,
        factor=factor,
        mode="trigger",
    )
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
    day_start = datetime.combine(audit_date, time.min)
    day_end = datetime.combine(audit_date, time.max)

    for item in _tracker_sell_items(audit_date, state, evidence):
        item_id = str(item.get("id") or "")
        code = str(item.get("code") or "")
        sample_start, sample_end, window_error = _candidate_window(item, audit_date)
        trigger = None
        evidence_issues: list[str] = []
        conclusive_seen = False
        if item.get("is_reduce") and not str(item.get("reduce_to") or "").strip():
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
        else:
            samples = (
                db.query(LiveQuoteSample)
                .filter(LiveQuoteSample.code == code)
                .filter(LiveQuoteSample.sampled_at >= max(day_start, sample_start))
                .filter(LiveQuoteSample.sampled_at <= min(day_end, sample_end))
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
                        "time": sample_time.isoformat(timespec="seconds"),
                        "price": sample.price,
                        "volume_ratio": round(volume_ratio, 4),
                        "reason": decision.get("reason", ""),
                    }
                    break
                decision_reason = str(decision.get("reason") or "")
                if any(token in decision_reason for token in ("缺少", "样本不足", "无法机器", "不可安全")):
                    evidence_issues.append(decision_reason)
                else:
                    conclusive_seen = True

            if trigger:
                trigger_time = _as_datetime(trigger["time"])
                executed = bool(
                    trigger_time and _sell_execution_after_trigger(
                        item, trigger_time, audit_date, evidence,
                    )
                )
                if executed:
                    state_name, reason = "triggered_and_executed", trigger["reason"]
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
            elif not samples:
                state_name, reason = "evidence_insufficient", "当日没有分钟行情样本"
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
            "is_reduce": bool(item.get("is_reduce")),
        })

    status = (
        "error" if counts["triggered_but_not_executed"]
        else "warning" if counts["evidence_insufficient"]
        else "ok"
    )
    return {
        "scope": "tracker_sell", "audit_date": str(audit_date), "status": status,
        "counts": counts, "items": rows,
        "repair_required": bool(counts["triggered_but_not_executed"]),
        "message": "检测到待卖条件满足但 tracker 未执行" if status == "error" else
                   "部分待卖项缺少足够分钟或成交证据" if status == "warning" else
                   "tracker 待卖触发与执行一致",
    }


def audit_tracker_trigger_execution(db: Session, audit_date: date) -> dict[str, Any]:
    """Replay tracker candidates using only evidence available at each sample time."""
    position_repo.require_tracker_state_ready(db, operation="收盘触发执行审计")
    execution_times = _execution_times(db, audit_date)
    rows: list[dict[str, Any]] = []
    counts = _empty_counts()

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

    buy_status = "error" if counts["triggered_but_not_executed"] else "warning" if counts["evidence_insufficient"] else "ok"
    buy_report = {
        "scope": "tracker_buy", "audit_date": str(audit_date), "status": buy_status,
        "counts": counts, "items": rows,
        "repair_required": bool(counts["triggered_but_not_executed"]),
    }
    sell_report = _audit_tracker_sells(db, audit_date, position_repo.load_full())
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
        "message": "检测到 tracker 待买或待卖条件满足但未执行" if status == "error" else
                   "部分 tracker 待买或待卖项缺少足够证据" if status == "warning" else
                   "tracker 待买与待卖触发执行一致",
    }
