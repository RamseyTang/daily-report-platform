"""Audit regressions through real collectors and the two-pass factor builder.

Only network/DB/persistence boundaries are replaced; fixtures never access live data.
"""
from datetime import date, datetime, timedelta
import types

import pytest


def valid_factor():
    return {"date": "2026-10-20", "main_net_inflow": 0,
            "money_flow_as_of": "2026-10-20", "roe": 0,
            "finance_as_of": "2026-06-30", "flags_json": "[]",
            "source": "sina_moneyflow,sina_finance_summary"}


@pytest.mark.parametrize("mode,has_cache,status,expected_count", [
    ("timeout", True, "degraded_cache", 1),
    ("timeout", False, "failed", 0),
    ("missing", True, "degraded_cache", 1),
    ("normal", False, "ok", 1),
    ("empty", True, "ok", 1),
])
def test_real_global_collector_retains_transport_outcome(monkeypatch, mode, has_cache, status, expected_count):
    from legacy.collectors import news_collector as news
    import config
    import akshare
    now = datetime(2026, 10, 21, 12)
    item = {"title": "业绩公告fixture", "pub_time": "2026-10-21 10:00:00",
            "url": "https://example.test/bulletin", "content": "fixture"}
    monkeypatch.setattr(config, "NEWS_SOURCES", {key: key == "eastmoney_global_news" for key in config.NEWS_SOURCES})
    monkeypatch.setattr(news, "_load_cache", lambda *a, **kw: [dict(item)] if has_cache else [])
    monkeypatch.setattr(news, "_save_cache", lambda *a, **kw: None)
    monkeypatch.setattr(news, "_save_source_health", lambda *a: None)
    monkeypatch.setattr(news, "_source_health_baselines", lambda: {})
    if mode == "missing":
        monkeypatch.delattr(akshare, "stock_info_global_em", raising=False)
    else:
        monkeypatch.setattr(akshare, "stock_info_global_em", lambda: None)
    def fetch(*a, **kw):
        if mode == "timeout":
            raise TimeoutError("fixture timeout")
        import pandas as pd
        return pd.DataFrame([] if mode == "empty" else [{"标题": item["title"], "发布时间": item["pub_time"], "链接": item["url"]}])
    monkeypatch.setattr(news, "no_proxy_call", fetch)
    collector = news.NewsCollector()
    rows = collector.collect(window_start=now-timedelta(hours=5), window_end=now)
    health = next(row for row in collector.last_health["channels"] if row["name"] == "东方财富7x24")
    assert len(rows) == expected_count
    assert health["status"] == status
    assert health["fresh_count"] == (1 if mode == "normal" else 0)
    if mode in {"timeout", "missing"}:
        assert health["transport_status"] == "failed"
        assert collector.last_health["summary"]["has_warnings"]
        if has_cache:
            assert health["data_origin"] == "cache"
            assert health["available_in_window_count"] == 1
            assert health["latest_age_seconds"] == 7200
            assert health["transport_error"]
            assert health["window_end"] == now.isoformat()
    else:
        assert health["transport_status"] == "ok"
        assert not collector.last_health["summary"]["has_warnings"]


@pytest.mark.parametrize("failed_count", [0, 1, 2])
def test_real_two_pass_factor_build_counts_missing_rows(monkeypatch, failed_count):
    from app.services import factor_service as factors
    from app import database
    class DB:
        def add(self, row): row.id = 1
        def rollback(self): pass
        def commit(self): pass
        def close(self): pass
        def flush(self): pass
    monkeypatch.setattr(database, "SessionLocal", DB)
    monkeypatch.setattr(factors, "_remote_factor_cache_map", lambda *a: {})
    monkeypatch.setattr(factors, "prefetch_remote_factor_data", lambda *a, **kw: {
        "B": {"remote_status": {"money": "upstream_empty", "finance": "budget_exhausted"}},
    })
    def build(db, code, **kw):
        if code in ["A", "B"][:failed_count]:
            raise TimeoutError("fixture SQLite read deadline")
        return valid_factor()
    monkeypatch.setattr(factors, "_get_or_build_factor", build)
    local, enriched, summary = factors.build_enriched_factor_map(["A", "B"], target_date=date(2026,10,20))
    assert len(local) == len(enriched) == 2-failed_count
    for field in ("money_flow", "finance"):
        assert summary[f"{field}_complete_count"] == 2-failed_count
        assert summary[f"{field}_missing_count"] == failed_count
        assert summary[f"{field}_missing_reasons"] == ({"missing_factor_row": failed_count} if failed_count else {})
        assert summary[f"{field}_missing_source_causes"] == ({"build_exception:TimeoutError": failed_count} if failed_count else {})
    assert summary["remote_complete_count"] == 2-failed_count


def test_factor_summary_missing_base_partial_fields_and_dates():
    from app.services.factor_service import _enrichment_summary
    good = valid_factor()
    invalid = {**good, "money_flow_as_of": "2026-10-19", "finance_as_of": None}
    summary = _enrichment_summary({"A": good, "B": invalid, "C": {}}, ["A", "B", "C", "D"])
    assert summary["money_flow_complete_count"] == summary["finance_complete_count"] == 1
    assert summary["money_flow_missing_reasons"] == {"date_mismatch": 1, "missing_factor_row": 2}
    assert summary["finance_missing_reasons"] == {"date_missing": 1, "missing_factor_row": 2}
    assert summary["remote_complete_count"] == 1
    assert _enrichment_summary({}, ["A"])["finance_missing_count"] == 1


@pytest.mark.parametrize("mutation,expected", [
    ({}, "ok"), ({"target_date": "2026-10-16"}, "warning"),
    ({"source_market_date": "2026-10-16"}, "warning"),
    ({"source_run_id": 153}, "warning"), ({"candidate_pool_hash": "other"}, "warning"),
    ({"source_run_id": None}, "unknown"), ({"remote_complete": 0}, "warning"),
])
def test_warmup_health_requires_date_run_pool_and_coverage(mutation, expected):
    from app.api.diagnostics import _factor_warmup_health
    receipt = {"status": "completed", "target_date": "2026-10-20", "source_market_date": "2026-10-20",
               "source_run_id": 156, "source_stage_cache": "stages_run_156.pkl", "candidate_pool_hash": "pool",
               "requested_count": 80, "remote_complete": 80, "money_flow_complete": 80, "finance_complete": 80}
    receipt.update(mutation)
    check = _factor_warmup_health(receipt, expected_date="2026-10-20", run_id=156,
                                  candidate_hash="pool", source_market_date="2026-10-20")
    assert check["status"] == expected
    assert check["details"]["job_completed"] is True
    assert check["details"]["current_coverage_complete"] is (expected == "ok")


def test_warmup_unknown_without_source_identity():
    from app.api.diagnostics import _factor_warmup_health
    check = _factor_warmup_health({"status": "completed", "requested_count": 80, "remote_complete": 80},
                                  expected_date="2026-10-20", run_id=None, candidate_hash="", source_market_date="")
    assert check["status"] == "unknown"
    assert not check["details"]["current_coverage_complete"]


def test_real_factor_builder_none_keeps_missing_base_cause(monkeypatch):
    from app.services import factor_service as factors
    monkeypatch.setattr(factors, "_get_or_build_factor", lambda *a, **kw: None)
    errors = {}
    rows = factors.build_factor_map(None, ["A"], persist=False, build_errors=errors)
    summary = factors._enrichment_summary(rows, ["A"], build_errors=errors)
    assert summary["finance_missing_source_causes"] == {"missing_base_row": 1}
    assert summary["factor_build_errors"] == {"A": "missing_base_row"}


def test_warmup_receipt_separates_job_and_coverage(monkeypatch):
    from app.services import daily_kline_sync as sync, factor_service as factors
    from app.repositories import position_repo
    monkeypatch.setattr(sync.settings, "DAILY_KLINE_FACTOR_WARMUP_ENABLED", True)
    monkeypatch.setattr(sync, "_load_factor_warmup_state", lambda: {})
    monkeypatch.setattr(sync, "_save_factor_warmup_state", lambda *a: None)
    monkeypatch.setattr(sync, "_latest_stage_cache_data", lambda: (
        {"candidate_codes": ["A"], "market_data_date": "2026-10-20"}, "stages_run_156.pkl"))
    monkeypatch.setattr(position_repo, "list_open", lambda: [])
    monkeypatch.setattr(position_repo, "list_watchlist", lambda: [])
    monkeypatch.setattr(factors, "build_enriched_factor_map", lambda *a, **kw: ({}, {}, {"remote_complete_count": 0}))
    result = sync._warm_factors_after_kline_sync(None, date(2026,10,20))
    assert result["status"] == "completed"
    assert result["job_completed"] is True
    assert result["coverage_complete"] is False
    assert result["source_run_id"] == 156
    assert result["candidate_pool_hash"] == sync._candidate_pool_hash(["A"])


def test_waiting_close_is_pending_and_checks_previous_market_day(client, auth_headers, monkeypatch):
    from app.api import diagnostics
    monkeypatch.setattr(diagnostics, "_latest_stage_cache", lambda db: (None, {}))
    monkeypatch.setattr(diagnostics, "get_daily_kline_sync_status", lambda: {
        "status": "waiting_close", "target_date": "2026-10-21", "coverage_known": False,
        "last_error": "prior attempt error", "factor_warmup": {"status": "completed"},
    })
    monkeypatch.setattr(diagnostics, "_expected_target_date", lambda: date(2026,10,21))
    monkeypatch.setattr(diagnostics, "_after_run_time", lambda *a: False)
    monkeypatch.setattr(diagnostics, "latest_trading_day_on_or_before", lambda d: date(2026,10,20))
    monkeypatch.setattr(diagnostics, "_warmup_codes_from_cache", lambda *a: ([], {}))
    result = client.get("/api/diagnostics", headers=auth_headers)
    assert result.status_code == 200
    checks = {row["id"]: row for row in result.json()["data"]["checks"]}
    assert checks["kline_sync"]["status"] == "unknown"
    assert "等待收盘" in checks["kline_sync"]["message"]
    assert checks["factor_warmup"]["details"]["expected_market_date"] == "2026-10-20"
