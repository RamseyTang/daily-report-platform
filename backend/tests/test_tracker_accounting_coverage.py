import json
from copy import deepcopy

from app.models.position import Position
from app.services.tracker_accounting_coverage import build_accounting_coverage


def _position(key, status, version="current", contribution=None, notes=None):
    return Position(
        id=key, code="600000", status=status, strategy_version=version,
        realized_account_contribution_pct=contribution,
        add_position_notes=json.dumps(notes or []),
    )


def _state(rows):
    return {
        status: [dict(id=p.id, code=p.code, strategy_version=p.strategy_version,
                      add_position_notes=json.loads(p.add_position_notes))
                 for p in rows if p.status == status]
        for status in ("open", "closed")
    }


def test_partial_exits_on_open_positions_are_included_without_closed_double_counting():
    note = dict(action="reduce", execution_status="executed", realized_account_contribution_pct=0.2)
    opened = _position("open", "open", notes=[note])
    closed = _position("closed", "closed", "legacy", contribution=0.5, notes=[note])
    state = _state([opened, closed])
    before = deepcopy(state)
    result = build_accounting_coverage([opened], [closed], state, "current")
    all_rows = result["all_positions"]
    assert all_rows["position_count"] == 2
    assert all_rows["static_weight_contribution_pct"] == 0.7
    assert all_rows["open_partial_exit_count"] == 1
    assert all_rows["closed_static_weight_contribution_pct"] == 0.5
    assert result["current_strategy_cohort"]["static_weight_contribution_pct"] == 0.2
    assert result["current_strategy_cohort"]["closed_count"] == 0
    assert result["actual_fees"] is result["dividends"] is result["complete_net_return_pct"] is None
    assert result["net_return_complete"] is False
    assert state == before


def test_missing_nonfinite_unknown_execution_and_zero_are_distinct():
    opened = _position("open", "open", notes=[
        dict(action="reduce", execution_status="executed", realized_account_contribution_pct=0),
        dict(action="reduce", execution_status="executed", realized_account_contribution_pct="NaN"),
        dict(action="reduce", realized_account_contribution_pct=0.8),
        dict(action="reduce", execution_status="noop", realized_account_contribution_pct=0.9),
        dict(action="reduce", execution_status="invalid"),
    ])
    closed = _position("closed", "closed", contribution=float("inf"))
    result = build_accounting_coverage([opened], [closed], _state([opened, closed]), "current")["all_positions"]
    assert result["open_partial_exit_count"] == 3
    assert result["open_partial_exit_covered_count"] == 1
    assert result["open_partial_exit_missing_count"] == 2
    assert result["open_partial_exit_unknown_execution_count"] == 1
    assert result["static_weight_contribution_pct"] == 0
    assert result["closed_static_weight_contribution_pct"] is None
    assert result["closed_contribution_missing_count"] == 1


def test_empty_cohort_and_unreconciled_json_are_visible():
    opened = _position("db", "open", "legacy")
    opened.add_position_notes = "broken json"
    state = {"open": [{"id": "json", "strategy_version": "legacy"},
                       {"id": "db", "strategy_version": "legacy", "add_position_notes": [dict(action="reduce")]}], "closed": []}
    result = build_accounting_coverage([opened], [], state, "current")
    assert result["all_positions"]["json_only_position_count"] == 1
    assert result["all_positions"]["open_notes_malformed_count"] == 1
    assert result["all_positions"]["open_notes_mismatch_count"] == 1
    assert result["current_strategy_cohort"]["sample_status"] == "no_samples"
    assert result["current_strategy_cohort"]["static_weight_contribution_pct"] is None
    assert build_accounting_coverage([], [], {}, "current")["status"] == "no_samples"


def test_stats_endpoint_adds_read_only_contract(db, client, monkeypatch):
    from app.repositories import position_repo
    from app.config import tracker_position_strategy_version

    row = _position("accounting-test", "open", tracker_position_strategy_version(), notes=[
        dict(action="reduce", execution_status="executed", realized_account_contribution_pct=0.12),
    ])
    db.add(row)
    db.commit()
    state = {**_state([row]), "watchlist": [], "pending_sells": [], "history_stats": {}}
    monkeypatch.setattr(position_repo, "require_tracker_state_ready", lambda *a, **kw: state)
    monkeypatch.setattr(position_repo, "counts", lambda: {"watchlist_active": 0, "pending_sells_pending": 0})
    try:
        before = row.add_position_notes
        response = client.get("/api/positions/stats")
        assert response.status_code == 200
        data = response.json()["data"]
        coverage = data["accounting_coverage"]
        assert coverage["current_strategy_cohort"]["open_partial_exit_static_weight_contribution_pct"] == 0.12
        assert coverage["net_return_complete"] is False
        assert "estimated_account_contribution_pct" in data
        db.refresh(row)
        assert row.add_position_notes == before
    finally:
        db.delete(row)
        db.commit()
