"""Position-weighted tracker NAV with forward-only modeled trading costs."""

import json
from datetime import date, datetime
from typing import Any

from sqlalchemy import asc
from sqlalchemy.orm import Session

from app.config import settings, tracker_position_strategy_version
from app.models.kline import StockKline
from app.models.position import Position
from app.models.snapshot import StockSnapshot
from app.models.strategy_metrics import TrackerDailyNav
from app.services.tracker_asof import position_as_of, number


def tracker_cost_assumptions() -> dict:
    return {
        "commission_bps_each_side": float(settings.TRACKER_COMMISSION_BPS),
        "sell_tax_bps": float(settings.TRACKER_SELL_TAX_BPS),
        "slippage_bps_each_side": float(settings.TRACKER_SLIPPAGE_BPS),
        "minimum_fee_included": False,
        "basis": "model_portfolio_position_percent",
    }


def _number(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if number == number else default
    except (TypeError, ValueError):
        return default


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _notes(position: Position) -> list[dict]:
    value = position.add_position_notes
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            value = []
    return [item for item in (value or []) if isinstance(item, dict)]


def _note_date(note: dict) -> date | None:
    return _as_date(note.get("date") or note.get("execution_date"))


def _position_weight_as_of(position: Position, target_date: date) -> float:
    return position_as_of(position, target_date)["weight"] or 0.0


def _realized_reduction_contribution(position: Position, target_date: date) -> float:
    total = 0.0
    for note in _notes(position):
        event_date = _note_date(note)
        if event_date and event_date <= target_date and note.get("action") == "reduce":
            total += _number(note.get("realized_account_contribution_pct"))
    return total


def _price_on_date(db: Session, code: str, target_date: date) -> tuple[float | None, str]:
    snapshot = (
        db.query(StockSnapshot)
        .filter(
            StockSnapshot.code == code,
            StockSnapshot.date == target_date,
            StockSnapshot.is_final.is_(True),
        )
        .first()
    )
    if snapshot and _number(snapshot.price) > 0:
        return _number(snapshot.price), f"stock_snapshot:{snapshot.source or 'unknown'}"
    kline = (
        db.query(StockKline)
        .filter(StockKline.code == code, StockKline.date == target_date)
        .first()
    )
    if kline and _number(kline.close) > 0:
        return _number(kline.close), f"stock_kline:{kline.source or 'unknown'}"
    return None, "missing"


def _strategy_contract(strategy_version: str) -> tuple[str, str, str]:
    parts = str(strategy_version or "").split("|")
    for index, part in enumerate(parts):
        if part in {"gross-v1", "net-v1"}:
            cost = parts[index + 1] if len(parts) > index + 1 else "unknown"
            benchmark = parts[index + 2] if len(parts) > index + 2 else "unknown"
            return part, cost, benchmark
    return "unknown", "unknown", "unknown"


def _transaction_cost_pct(position: Position, target_date: date, *, include_costs: bool) -> float:
    if not include_costs or not position.entry_date or position.entry_date > target_date:
        return 0.0
    assumptions = tracker_cost_assumptions()
    buy_rate = (
        assumptions["commission_bps_each_side"] + assumptions["slippage_bps_each_side"]
    ) / 10000.0
    sell_rate = (
        assumptions["commission_bps_each_side"]
        + assumptions["sell_tax_bps"]
        + assumptions["slippage_bps_each_side"]
    ) / 10000.0
    cost = max(0.0, _number(position.initial_position_pct)) * buy_rate
    for note in _notes(position):
        event_date = _note_date(note)
        if not event_date or event_date > target_date:
            continue
        if str(note.get("execution_status") or "") in {"noop", "invalid"}:
            continue
        action = str(note.get("action") or "")
        previous = _number(note.get("previous_position_pct"))
        new = _number(note.get("new_position_pct"), previous)
        if action == "add":
            turnover = _number(note.get("added_position_pct"), max(0.0, new - previous))
            cost += max(0.0, turnover) * buy_rate
        elif action == "reduce":
            turnover = _number(note.get("reduced_position_pct"), max(0.0, previous - new))
            cost += max(0.0, turnover) * sell_rate
    if position.exit_date and position.exit_date <= target_date:
        cost += _position_weight_as_of(position, position.exit_date) * sell_rate
    return cost


def _benchmark_contribution(
    db: Session,
    position: Position,
    target_date: date,
    terminal_weight: float,
) -> tuple[float | None, int, int]:
    from app.services.outcome_backfill import _benchmark_name_for_code, _benchmark_return

    if not position.entry_date:
        return None, 0, 1
    benchmark_name = _benchmark_name_for_code(position.code)
    contribution = 0.0
    coverage = 0
    missing = 0
    for note in _notes(position):
        event_date = _note_date(note)
        if not event_date or event_date > target_date or note.get("action") != "reduce":
            continue
        weight = _number(note.get("reduced_position_pct"))
        value, _quality = _benchmark_return(db, benchmark_name, position.entry_date, event_date)
        if value is None:
            missing += 1
        else:
            contribution += weight * value / 100.0
            coverage += 1
    terminal_date = position.exit_date if position.exit_date and position.exit_date <= target_date else target_date
    value, _quality = _benchmark_return(db, benchmark_name, position.entry_date, terminal_date)
    if value is None:
        missing += 1
    else:
        contribution += terminal_weight * value / 100.0
        coverage += 1
    return contribution, coverage, missing


def _upsert_nav_row(
    db: Session,
    *,
    target_date: date,
    run_id: int | None,
    strategy_version: str,
    pending_exit_ids=(),
) -> TrackerDailyNav:
    metric_version, cost_policy, benchmark_policy = _strategy_contract(strategy_version)
    include_costs = metric_version == "net-v1"
    positions = (
        db.query(Position)
        .filter(
            Position.strategy_version == strategy_version,
            Position.entry_date.isnot(None),
            Position.entry_date <= target_date,
        )
        .order_by(asc(Position.entry_date), asc(Position.id))
        .all()
    )
    gross_contribution = 0.0
    costs = 0.0
    benchmark_contribution = 0.0
    open_weight = 0.0
    open_count = 0
    closed_count = 0
    price_coverage = 0
    price_missing = 0
    benchmark_coverage = 0
    benchmark_missing = 0
    evidence = []

    for position in positions:
        if str(position.id) in {str(i) for i in pending_exit_ids}:
            price_missing += 1
            evidence.append({'position_id': position.id, 'status': 'queued_exit_pending_official_open',
                             'price': None, 'contribution': None})
            continue
        closed = bool(position.exit_date and position.exit_date <= target_date)
        state = position_as_of(position, target_date)
        terminal_weight = state["weight"] or 0.0
        errors = list(state["errors"])
        contribution = None
        if closed:
            closed_count += 1
            price = number(position.exit_price)
            source = "position_exit"
            contribution = number(position.realized_account_contribution_pct)
            if contribution is None and not errors:
                # realized_pnl covers the whole lifecycle, so multiplying by
                # the final tail weight would undercount prior reductions.
                lifecycle_weight = number(position.closed_position_weight_pct)
                if lifecycle_weight is None and not _notes(position):
                    lifecycle_weight = terminal_weight
                pnl = number(position.realized_pnl)
                if pnl is not None and lifecycle_weight is not None:
                    contribution = lifecycle_weight * pnl / 100.0
                elif price is not None and price > 0 and state["entry"]:
                    contribution = state["realized"] + terminal_weight * (price / state["entry"] - 1)
            if price is None or price <= 0:
                errors.append("exit_price_unknown")
            if contribution is None:
                errors.append("closed_pnl_unknown")
        else:
            open_count += 1
            open_weight += terminal_weight
            price, source = _price_on_date(db, position.code, target_date)
            if price is None:
                errors.append("mark_price_unknown")
            if not errors and price is not None and state["entry"]:
                contribution = state["realized"] + terminal_weight * (price / state["entry"] - 1)
        if errors or contribution is None:
            price_missing += 1
        else:
            price_coverage += 1
        # The row retains a known subtotal for compatibility; unknown positions
        # are disclosed, excluded from coverage, and cannot imply zero return.
        if contribution is not None:
            gross_contribution += contribution
        terminal_weight_for_benchmark = terminal_weight

        costs += _transaction_cost_pct(position, target_date, include_costs=include_costs)
        benchmark_value, covered, missing = _benchmark_contribution(
            db, position, target_date, terminal_weight_for_benchmark,
        )
        if benchmark_value is not None:
            benchmark_contribution += benchmark_value
        benchmark_coverage += covered
        benchmark_missing += missing
        evidence.append({
            "position_id": position.id,
            "code": position.code,
            "closed": closed,
            "weight_pct": round(terminal_weight, 4),
            "contribution_pct": round(contribution, 6) if contribution is not None else None,
            "entry_price_as_of": state["entry"],
            "accounting_errors": sorted(set(errors)),
            "measurement_version": state["version"],
            "price": round(price, 4) if price else None,
            "price_source": source,
        })

    gross_nav = 100.0 + gross_contribution
    net_contribution = gross_contribution - costs
    net_nav = 100.0 + net_contribution
    benchmark_nav = 100.0 + benchmark_contribution if not benchmark_missing else None
    previous = (
        db.query(TrackerDailyNav)
        .filter(
            TrackerDailyNav.strategy_version == strategy_version,
            TrackerDailyNav.trade_date < target_date,
        )
        .order_by(TrackerDailyNav.trade_date.desc())
        .first()
    )
    daily_return = (
        (net_nav / previous.net_nav - 1.0) * 100.0
        if previous and previous.net_nav and previous.data_quality == "ok" and not price_missing else None
    )
    benchmark_daily = (
        (benchmark_nav / previous.benchmark_nav - 1.0) * 100.0
        if previous and previous.benchmark_nav and benchmark_nav is not None else None
    )
    peak_row = (
        db.query(TrackerDailyNav.net_nav)
        .filter(
            TrackerDailyNav.strategy_version == strategy_version,
            TrackerDailyNav.trade_date < target_date,
            TrackerDailyNav.data_quality == "ok",
            TrackerDailyNav.price_missing_count == 0,
        )
        .order_by(TrackerDailyNav.net_nav.desc())
        .first()
    )
    peak_nav = max(100.0, net_nav, _number(peak_row[0]) if peak_row else 100.0)
    drawdown = (net_nav / peak_nav - 1.0) * 100.0 if peak_nav else 0.0
    quality = "ok"
    if price_missing or benchmark_missing:
        quality = "partial"
    if positions and price_coverage == 0:
        quality = "missing"
    if any(e.get("status") == "queued_exit_pending_official_open" for e in evidence):
        quality = "partial"

    row = (
        db.query(TrackerDailyNav)
        .filter(
            TrackerDailyNav.trade_date == target_date,
            TrackerDailyNav.strategy_version == strategy_version,
        )
        .first()
    )
    if not row:
        row = TrackerDailyNav(trade_date=target_date, strategy_version=strategy_version)
        db.add(row)
    else:
        from app.services.postclose_audit import check_nav_repeat
        check_nav_repeat(row, {
            'gross_nav': round(gross_nav, 6), 'net_nav': round(net_nav, 6),
            'evidence_json': json.dumps(evidence, ensure_ascii=False, sort_keys=True),
        })
        return row
    row.run_id = run_id
    row.metric_version = metric_version
    row.cost_policy = cost_policy
    row.benchmark_policy = benchmark_policy
    row.gross_nav = round(gross_nav, 6)
    row.net_nav = round(net_nav, 6)
    row.benchmark_nav = round(benchmark_nav, 6) if benchmark_nav is not None else None
    row.gross_contribution_pct = round(gross_contribution, 6)
    row.estimated_cost_pct = round(costs, 6)
    row.net_contribution_pct = round(net_contribution, 6)
    row.daily_return_pct = round(daily_return, 6) if daily_return is not None else None
    row.benchmark_daily_return_pct = round(benchmark_daily, 6) if benchmark_daily is not None else None
    row.excess_daily_return_pct = (
        round(daily_return - benchmark_daily, 6)
        if daily_return is not None and benchmark_daily is not None else None
    )
    row.peak_nav = round(peak_nav, 6)
    row.drawdown_pct = round(drawdown, 6) if quality == "ok" else 0.0
    row.open_position_weight_pct = round(open_weight, 6)
    row.cash_weight_pct = round(max(0.0, 100.0 - open_weight), 6)
    row.open_count = open_count
    row.closed_count = closed_count
    row.price_coverage_count = price_coverage
    row.price_missing_count = price_missing
    row.benchmark_coverage_count = benchmark_coverage
    row.benchmark_missing_count = benchmark_missing
    row.data_quality = quality
    row.assumptions_json = json.dumps(
        {**(tracker_cost_assumptions() if include_costs else {"costs_included": False}),
         "measurement_version": "tracker-asof-v2",
         "provenance": "tracker_reconstructed_estimate",
         "nav_basis": "known_contribution_subtotal" if price_missing else "covered_positions"},
        ensure_ascii=False,
        sort_keys=True,
    )
    row.evidence_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    db.flush()
    return row


def record_tracker_daily_nav(
    db: Session,
    target_date: date,
    *,
    run_id: int | None = None,
    pending_exit_ids=(),
) -> list[TrackerDailyNav]:
    """Record separate NAV rows for recognized active and forward strategy cohorts."""
    versions = {tracker_position_strategy_version()}
    rows = (
        db.query(Position.strategy_version)
        .filter(Position.entry_date.isnot(None), Position.entry_date <= target_date)
        .distinct()
        .all()
    )
    for (version,) in rows:
        version = str(version or "")
        if version.startswith(f"{settings.STRATEGY_VERSION}|") and (
            "|gross-v1|" in version or "|net-v1|" in version
        ):
            versions.add(version)
    nav_rows = [
        _upsert_nav_row(
            db,
            target_date=target_date,
            run_id=run_id,
            strategy_version=version,
            pending_exit_ids=pending_exit_ids,
        )
        for version in sorted(versions)
    ]
    from pathlib import Path
    from app.services.immutable_audit import queue_snapshot
    from app.utils.time_utils import local_now_iso
    root = Path(settings.LEGACY_DIR) / 'data' / 'tracker_equity_snapshots'
    for row in nav_rows:
        queue_snapshot(db, root, {
            'trade_date': str(row.trade_date), 'run_id': row.run_id,
            'strategy_version': row.strategy_version, 'recorded_at': local_now_iso(),
            'source': 'tracker_daily_nav', 'reconstructed': True, 'estimated': True,
            'unit': 'nav_index_base_100_not_account_cny',
            'net_nav': row.net_nav, 'gross_nav': row.gross_nav,
            'data_quality': row.data_quality, 'assumptions_json': row.assumptions_json,
            'evidence_json': row.evidence_json,
        })
    return nav_rows


def nav_accounting_coverage(row: TrackerDailyNav) -> dict:
    sample_count = (row.open_count or 0) + (row.closed_count or 0)
    return {
        "scope": "single_strategy_cohort_not_all_tracker",
        "sample_count": sample_count,
        "sample_status": "observed" if sample_count else "no_positions",
        "cost_basis": "modeled_not_actual" if row.metric_version == "net-v1" else "excluded",
        "dividend_status": "unreconciled",
        "actual_fees_status": "unreconciled",
        "complete_net_return_pct": None,
        "complete_net_return_ready": False,
    }


def nav_payload(row: TrackerDailyNav) -> dict:
    complete = row.data_quality == "ok" and not row.price_missing_count
    return {
        "label": "tracker 重建估计净值（非账户权益）",
        "reconstructed": True,
        "estimated": True,
        "id": row.id,
        "trade_date": str(row.trade_date),
        "run_id": row.run_id,
        "strategy_version": row.strategy_version,
        "metric_version": row.metric_version,
        "cost_policy": row.cost_policy,
        "benchmark_policy": row.benchmark_policy,
        "gross_nav": row.gross_nav if complete else None,
        "net_nav": row.net_nav if complete else None,
        "benchmark_nav": row.benchmark_nav,
        "gross_contribution_pct": row.gross_contribution_pct if complete else None,
        "estimated_cost_pct": row.estimated_cost_pct,
        "net_contribution_pct": row.net_contribution_pct if complete else None,
        "daily_return_pct": row.daily_return_pct if complete else None,
        "benchmark_daily_return_pct": row.benchmark_daily_return_pct,
        "excess_daily_return_pct": row.excess_daily_return_pct if complete else None,
        "peak_nav": row.peak_nav if complete else None,
        "drawdown_pct": row.drawdown_pct if complete else None,
        "open_position_weight_pct": row.open_position_weight_pct,
        "cash_weight_pct": row.cash_weight_pct,
        "open_count": row.open_count,
        "closed_count": row.closed_count,
        "price_coverage_count": row.price_coverage_count,
        "price_missing_count": row.price_missing_count,
        "benchmark_coverage_count": row.benchmark_coverage_count,
        "benchmark_missing_count": row.benchmark_missing_count,
        "data_quality": row.data_quality,
        "known_net_nav_subtotal": row.net_nav if not complete else None,
        "accounting_coverage": nav_accounting_coverage(row),
        "assumptions": json.loads(row.assumptions_json or "{}"),
    }
