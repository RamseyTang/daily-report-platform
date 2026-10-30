"""Read-only coverage of persisted tracker statistics, not account NAV."""

import json
import math


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _notes(value):
    if value is None or value == "":
        return [], False
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return [], True
    if not isinstance(value, list) or any(not isinstance(n, dict) for n in value):
        return [], True
    return value, False


def _scope(rows, tracker_rows):
    opened = [p for p in rows if p.status == "open"]
    closed = [p for p in rows if p.status == "closed"]
    closed_values = [_number(p.realized_account_contribution_pct) for p in closed]
    values = [v for v in closed_values if v is not None]
    partial_values = []
    partial_count = unknown_execution = malformed = mismatch = 0
    db_keys = {(p.status, p.id) for p in rows}
    json_keys = {(status, p["id"]) for status, p in tracker_rows}
    json_index = {(status, p["id"]): p for status, p in tracker_rows}
    for position in opened:
        notes, invalid = _notes(position.add_position_notes)
        malformed += int(invalid)
        persisted = json_index.get(("open", position.id))
        if persisted is not None:
            json_notes, json_invalid = _notes(persisted.get("add_position_notes"))
            mismatch += int(json_invalid or notes != json_notes)
        for note in notes:
            if note.get("action") != "reduce":
                continue
            status = note.get("execution_status")
            if status in {"noop", "invalid"}:
                continue
            partial_count += 1
            if status != "executed":
                unknown_execution += 1
                continue
            value = _number(note.get("realized_account_contribution_pct"))
            if value is not None:
                partial_values.append(value)
    known = values + partial_values
    return {
        "sample_status": "available" if rows else "no_samples",
        "position_count": len(rows),
        "open_count": len(opened),
        "closed_count": len(closed),
        "closed_contribution_covered_count": len(values),
        "closed_contribution_missing_count": len(closed) - len(values),
        "open_unrealized_covered_count": sum(_number(p.unrealized_pnl) is not None for p in opened),
        "open_partial_exit_count": partial_count,
        "open_partial_exit_covered_count": len(partial_values),
        "open_partial_exit_missing_count": partial_count - len(partial_values),
        "open_partial_exit_unknown_execution_count": unknown_execution,
        "open_notes_malformed_count": malformed,
        "open_notes_mismatch_count": mismatch,
        "db_only_position_count": len(db_keys - json_keys),
        "json_only_position_count": len(json_keys - db_keys),
        "closed_static_weight_contribution_pct": round(sum(values), 6) if values else None,
        "open_partial_exit_static_weight_contribution_pct": round(sum(partial_values), 6) if partial_values else None,
        "static_weight_contribution_pct": round(sum(known), 6) if known else None,
    }


def build_accounting_coverage(open_positions, closed_positions, tracker_state, strategy_version):
    rows = [*open_positions, *closed_positions]
    tracker_rows = [(status, p) for status in ("open", "closed") for p in tracker_state.get(status, [])]
    return {
        "schema_version": "tracker-accounting-coverage-v1",
        "account_scope": "tracker",
        "status": "partial" if rows or tracker_rows else "no_samples",
        "source": "positions_db_with_tracker_json_reconciliation",
        "strategy_version": strategy_version,
        "all_positions": _scope(rows, tracker_rows),
        "current_strategy_cohort": _scope(
            [p for p in rows if p.strategy_version == strategy_version],
            [(s, p) for s, p in tracker_rows if p.get("strategy_version") == strategy_version],
        ),
        "contribution_basis": "persisted_static_weight_realized_gross_contribution_not_account_return",
        "unrealized_in_contribution": False,
        "actual_fees": None,
        "dividends": None,
        "actual_slippage": None,
        "cost_reconciliation_status": "unreconciled",
        "dividend_reconciliation_status": "unreconciled",
        "complete_net_return_pct": None,
        "net_return_complete": False,
    }
