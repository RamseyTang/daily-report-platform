import copy
import json
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from app.services.strategy_research_eval import evaluate_artifact


NOW = datetime(2026, 9, 30, 16, tzinfo=timezone.utc)


def artifact():
    row = {"id": "example", "code": "600001", "feature_cohort": "local_v1",
           "market_date": "2026-09-15", "decision_available_at": "2026-09-15T16:00:00+08:00",
           "entry_at": "2026-09-16T10:00:30+08:00", "exit_at": "2026-09-17T10:00:30+08:00",
           "t_plus_one_date": "2026-09-17", "quantity": 100, "lot_size": 100, "capital_budget": 2000,
           "calendar": {"verified": True, "source": "test_calendar", "covered_from": "2026-09-16",
                        "covered_through": "2026-09-17", "sessions": ["2026-09-16", "2026-09-17"]}}
    for side, day, price in (("entry", "2026-09-16", 10), ("exit", "2026-09-17", 11)):
        row[f"{side}_snapshot"] = {"id": side, "code": row["code"], "date": day,
                                   "source": "tencent", "quote_at": f"{day}T10:00:00+08:00",
                                   "available_at": f"{day}T10:00:10+08:00", "price": price,
                                   "suspended": False, "limit_up": False, "limit_down": False,
                                   "can_buy": True, "can_sell": True}
    scenario = {"name": "explicit", "buy_fee_bps": 1, "sell_fee_bps": 1,
                "minimum_buy_fee": 5, "minimum_sell_fee": 5,
                "buy_slippage_bps": 10, "sell_slippage_bps": 10}
    return {"as_of": "2026-09-30T16:00:00+08:00", "trusted_sources": ["tencent"],
            "max_quote_age_seconds": 60, "scenarios": [scenario], "observations": [row]}


def test_explicit_cost_math_and_reference_separation():
    data = artifact()
    original = copy.deepcopy(data)
    result = evaluate_artifact(data, now=NOW)
    row = result["observations"][0]
    assert row["reference"]["gross_return_pct"] == pytest.approx(10)
    model = row["modeled_net"][0]
    assert model["buy_debit"] == pytest.approx(1006)
    assert model["sell_credit"] == pytest.approx(1093.9)
    assert model["modeled_net_return_pct"] == pytest.approx(87.9 / 1006 * 100)
    assert model["status"] == "modeled"
    assert data == original
    assert result["execution_claimed"] is result["auto_promote"] is False


@pytest.mark.parametrize("path,value,reason", [
    (("entry_snapshot", "can_buy"), None, "missing_entry_can_buy_flag"),
    (("exit_snapshot", "can_sell"), False, "exit_not_tradable"),
    (("entry_snapshot", "suspended"), True, "entry_suspended"),
    (("entry_snapshot", "limit_up"), True, "entry_limit_up_blocked"),
    (("exit_snapshot", "limit_down"), True, "exit_limit_down_blocked"),
    (("entry_snapshot", "source"), "unknown", "snapshot_source_not_allowed"),
    (("entry_snapshot", "price"), 0, "invalid_snapshot_price"),
    (("entry_snapshot", "price"), float("inf"), "invalid_snapshot_price"),
    (("entry_snapshot", "available_at"), "2026-09-16T15:01:00+08:00", "snapshot_unavailable_at_modeled_execution"),
    (("entry_snapshot", "quote_at"), "2026-09-16T09:58:00+08:00", "stale_snapshot"),
    (("entry_snapshot", "quote_at"), "2026-09-16T15:00:00", "invalid_or_missing_timestamp"),
    (("calendar", "verified"), False, "missing_verified_calendar_attestation"),
    (("t_plus_one_date",), "2026-09-16", "t_plus_one_not_satisfied"),
    (("decision_available_at",), "2026-09-17T10:00:00+08:00", "decision_or_execution_time_invalid"),
    (("lot_size",), None, "invalid_quantity_or_lot"),
    (("quantity",), 101, "invalid_quantity_or_lot"),
    (("capital_budget",), 1000, "insufficient_modeled_budget"),
])
def test_missing_or_blocked_conditions_exclude(path, value, reason):
    data = artifact()
    target = data["observations"][0]
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    result = evaluate_artifact(data, now=NOW)
    assert result["scenarios"][0]["exclusions"] == {reason: 1}
    assert result["observations"][0]["modeled_net"][0]["modeled_net_return_pct"] is None


def test_same_day_sale_and_missing_costs_do_not_default_to_feasible():
    data = artifact()
    row = data["observations"][0]
    row["exit_at"] = "2026-09-16T10:00:50+08:00"
    row["exit_snapshot"] = copy.deepcopy(row["entry_snapshot"])
    assert evaluate_artifact(data, now=NOW)["scenarios"][0]["exclusions"] == {"t_plus_one_not_satisfied": 1}
    data = artifact()
    del data["scenarios"][0]["sell_fee_bps"]
    assert evaluate_artifact(data, now=NOW)["scenarios"][0]["exclusions"] == {"missing_or_invalid_sell_fee_bps": 1}


def test_sensitivity_compares_only_common_feasible_sample():
    data = artifact()
    data["observations"][0]["capital_budget"] = 1010
    expensive = {**data["scenarios"][0], "name": "expensive", "minimum_buy_fee": 20}
    data["scenarios"].append(expensive)
    result = evaluate_artifact(data, now=NOW)
    assert [s["modeled_count"] for s in result["scenarios"]] == [1, 0]
    assert result["common_scenario_sample_count"] == 0
    assert all(value is None for value in result["common_sample_mean_modeled_net_pct"].values())


def test_cost_increase_reduces_common_sample_net_without_changing_reference():
    data = artifact()
    data["scenarios"].append({**data["scenarios"][0], "name": "higher_cost", "minimum_sell_fee": 15})
    result = evaluate_artifact(data, now=NOW)
    assert result["common_scenario_sample_count"] == 1
    common = result["common_sample_mean_modeled_net_pct"]
    assert common["explicit"] - common["higher_cost"] == pytest.approx(10 / 1006 * 100)
    assert result["observations"][0]["reference"]["gross_return_pct"] == pytest.approx(10)


def test_duplicates_exclude_all_and_future_asof_rejected():
    data = artifact()
    data["observations"].append(copy.deepcopy(data["observations"][0]))
    assert evaluate_artifact(data, now=NOW)["scenarios"][0]["exclusions"] == {"duplicate_observation": 2}
    data["as_of"] = "2026-10-01T16:00:00+08:00"
    with pytest.raises(ValueError, match="future_artifact_as_of"):
        evaluate_artifact(data, now=NOW)


def test_cli_reads_existing_artifact_without_modifying_it(tmp_path):
    path = tmp_path / "research.json"
    path.write_text(json.dumps(artifact()), encoding="utf-8")
    before = path.read_bytes()
    script = Path(__file__).resolve().parents[1] / "scripts" / "strategy_research_eval.py"
    run = subprocess.run([sys.executable, str(script), str(path)], capture_output=True, text=True, check=True)
    result = json.loads(run.stdout)
    assert result["scenarios"][0]["modeled_count"] == 1
    assert len(result["artifact_sha256"]) == 64
    assert result["output_mode"] == "summary" and "observations" not in result
    full = subprocess.run([sys.executable, str(script), str(path), "--full"],
                          capture_output=True, text=True, check=True)
    details = json.loads(full.stdout)
    assert len(details["observations"]) == 1 and details["output_mode"] == "full"
    assert details["scenarios"] == result["scenarios"]
    assert details["artifact_sha256"] == result["artifact_sha256"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("side", ["entry", "exit"])
@pytest.mark.parametrize("clock,reason", [
    ("20:00", "outside_continuous_session"), ("12:00", "outside_continuous_session"),
    ("09:20", "auction_not_supported"), ("14:58", "auction_not_supported"),
    ("15:00", "outside_continuous_session"),
])
def test_afterhours_lunch_and_auctions_are_reference_only(side, clock, reason):
    data = artifact()
    row = data["observations"][0]
    day = row[f"{side}_snapshot"]["date"]
    row[f"{side}_at"] = f"{day}T{clock}:30+08:00"
    row[f"{side}_snapshot"]["quote_at"] = f"{day}T{clock}:00+08:00"
    row[f"{side}_snapshot"]["available_at"] = f"{day}T{clock}:10+08:00"
    result = evaluate_artifact(data, now=NOW)
    assert result["scenarios"][0]["exclusions"] == {f"{side}_{reason}": 1}
    assert result["observations"][0]["reference"]["gross_return_pct"] == pytest.approx(10)
    assert result["observations"][0]["modeled_net"][0]["modeled_net_return_pct"] is None


def test_lunch_quote_cannot_be_reused_as_afternoon_execution():
    data = artifact()
    data["max_quote_age_seconds"] = 7200
    row = data["observations"][0]
    row["entry_at"] = "2026-09-16T13:00:30+08:00"
    row["entry_snapshot"]["quote_at"] = "2026-09-16T12:00:00+08:00"
    row["entry_snapshot"]["available_at"] = "2026-09-16T12:00:10+08:00"
    assert evaluate_artifact(data, now=NOW)["scenarios"][0]["exclusions"] == {
        "entry_outside_continuous_session": 1}
