from copy import deepcopy
from datetime import date, datetime

import pytest

from legacy.collectors.macro_collector import MacroCollector, macro_freshness


@pytest.mark.parametrize("key", ["cpi", "ppi"])
def test_july_live_value_warns_on_september_ninth_without_mutation(key):
    value = {"date": "2026-07", "value": 0.5, "source": "akshare",
             "fetched_at": "2026-09-09T10:00:00", "cached": False}
    original = deepcopy(value)
    result = macro_freshness(key, value, date(2026, 9, 9))
    assert result["status"] == "warning"
    assert result["reasons"] == ["report_period_behind"]
    assert result["expected_report_period"] == "2026-08"
    assert value == original


def test_metadata_does_not_invent_release_date():
    original = {"date": "2026-07", "value": 0.5}
    result = MacroCollector._with_metadata(
        "cpi", original, target_date=date(2026, 9, 9), cached=False,
    )
    assert result["released_at"] == ""
    assert result["availability_source"] == "inferred_release_schedule"
    assert result["report_period"] == "2026-07"
    assert result["as_of"] == result["fetched_at"]
    assert original == {"date": "2026-07", "value": 0.5}


@pytest.mark.parametrize("updates,reason", [
    ({"source": ""}, "source_unknown"),
    ({"fetched_at": ""}, "source_as_of_unknown"),
    ({"fetched_at": "2026-09-10"}, "source_as_of_future"),
    ({"fetched_at": "2026-09-01"}, "source_observation_stale"),
    ({"date": "invalid"}, "report_period_unknown"),
    ({"cached": True}, "cached_fallback"),
])
def test_source_and_period_evidence(updates, reason):
    value = {"date": "2026-08", "source": "akshare", "fetched_at": "2026-09-09"}
    assert macro_freshness("cpi", value, date(2026, 9, 9))["status"] == "ok"
    value.update(updates)
    assert reason in macro_freshness("cpi", value, date(2026, 9, 9))["reasons"]


def test_diagnostic_rechecks_old_frozen_metadata(client, db, auth_headers, monkeypatch):
    from app.api import diagnostics
    value = {"date": "2026-07", "value": 0.5, "manufacturing": 50,
             "1y_lpr": 3, "source": "akshare", "fetched_at": "2026-09-09",
             "freshness": {"status": "ok"}}
    frozen = {key: deepcopy(value) for key in ("cpi", "ppi", "pmi", "lpr")}
    original = deepcopy(frozen)
    monkeypatch.setattr(diagnostics, "local_now", lambda: datetime(2026, 9, 9, 12))
    monkeypatch.setattr(diagnostics, "load_operational_health", lambda: {"macro": {"value": frozen}})
    monkeypatch.setattr(diagnostics, "_latest_stage_cache", lambda db: (None, {}))
    response = client.get("/api/diagnostics", headers=auth_headers)
    check = next(row for row in response.json()["data"]["checks"] if row["id"] == "macro")
    assert check["status"] == "warning"
    assert "report_period_behind" in check["details"]["freshness"]["cpi"]["reasons"]
    assert frozen == original
