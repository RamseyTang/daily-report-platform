from datetime import date, datetime, timedelta
import json
import os
import time

import pytest
from sqlalchemy import event


@pytest.fixture(autouse=True)
def _isolate_factor_warmup_state_file(monkeypatch, tmp_path):
    """Keep daily-K tests from writing the service's durable warmup marker."""
    from app.services import daily_kline_sync

    monkeypatch.setattr(
        daily_kline_sync,
        "_FACTOR_WARMUP_STATE_FILE",
        str(tmp_path / "daily_factor_warmup.json"),
    )


def test_news_cache_respects_ttl(tmp_path, monkeypatch):
    from legacy.collectors import news_collector

    monkeypatch.setattr(news_collector, "DATA_DIR", str(tmp_path))
    news_collector._save_cache("测试源", [{"title": "old"}])
    path = news_collector._cache_path("测试源")

    old_ts = time.time() - 3600
    os.utime(path, (old_ts, old_ts))
    assert news_collector._load_cache("测试源", ttl_seconds=60) == []
    assert news_collector._load_cache("测试源", ttl_seconds=-1) == [{"title": "old"}]

    now = time.time()
    os.utime(path, (now, now))
    assert news_collector._load_cache("测试源", ttl_seconds=60) == [{"title": "old"}]
    assert news_collector._load_cache("测试源", ttl_seconds=0) == []


def test_wallstreetcn_items_keep_unique_article_urls(monkeypatch):
    from legacy.collectors import news_collector

    now = int(time.time())

    class Response:
        def json(self):
            return {"data": {"items": [
                {
                    "id": 1001, "title": "第一条", "content": "html-body",
                    "content_text": "plain-body", "display_time": now,
                    "uri": "https://wallstreetcn.com/livenews/1001",
                },
                {
                    "id": 1002, "title": "第二条", "content": "html-body-2",
                    "content_text": "plain-body-2", "display_time": now - 1,
                    "uri": "https://wallstreetcn.com/livenews/1002",
                },
            ], "next_cursor": 0}}

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(news_collector, "no_proxy_session", lambda: Session())
    collector = news_collector.NewsCollector()
    items = collector._collect_wallstreetcn()

    assert [item["url"] for item in items] == [
        "https://wallstreetcn.com/livenews/1001",
        "https://wallstreetcn.com/livenews/1002",
    ]
    assert [item["content"] for item in items] == ["plain-body", "plain-body-2"]


def test_industry_map_keeps_partial_local_cache(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    from legacy.collectors import stock_universe

    init_legacy_path()
    import config

    (tmp_path / "stock_industry.json").write_text(
        json.dumps({"600048": {"sector": "房地产"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TUSHARE_TOKEN", "", raising=False)
    with stock_universe._INDUSTRY_MEM_LOCK:
        stock_universe._INDUSTRY_MEM.update(key="", data={})

    result = stock_universe.StockUniverse()._load_industry_map()

    assert result["600048"] == "房地产"


def test_news_collector_marks_enabled_empty_source_unhealthy(tmp_path, monkeypatch):
    from legacy.collectors import news_collector
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import config

    monkeypatch.setattr(news_collector, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(news_collector, "_SOURCE_HEALTH_FILE", str(tmp_path / "health.json"))
    for key in list(config.NEWS_SOURCES):
        monkeypatch.setitem(config.NEWS_SOURCES, key, False)
    monkeypatch.setitem(config.NEWS_SOURCES, "ths_news", True)
    collector = news_collector.NewsCollector()
    monkeypatch.setattr(collector, "_collect_ths_news", lambda: [])

    assert collector.collect() == []
    row = next(x for x in collector.last_health["channels"] if x["name"] == "同花顺快讯")
    assert row["status"] == "empty"
    assert collector.last_health["summary"]["has_warnings"] is True


def test_news_collector_keeps_tradingeasy_reachable_empty_reason(tmp_path, monkeypatch):
    from legacy.collectors import news_collector
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import config

    monkeypatch.setattr(news_collector, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(news_collector, "_SOURCE_HEALTH_FILE", str(tmp_path / "health.json"))
    for key in list(config.NEWS_SOURCES):
        monkeypatch.setitem(config.NEWS_SOURCES, key, False)
    monkeypatch.setitem(config.NEWS_SOURCES, "tradingeasy_report", True)
    collector = news_collector.NewsCollector()

    def reachable_empty():
        collector._tradingeasy_health = {
            "status": "reachable_no_new", "reason": "no_report_in_collection_window",
        }
        return []

    monkeypatch.setattr(collector, "_collect_tradingeasy_reports", reachable_empty)

    assert collector.collect() == []
    row = next(x for x in collector.last_health["channels"] if x["name"] == "TradingEasy研报")
    assert row["status"] == "reachable_no_new"
    assert row["reason"] == "no_report_in_collection_window"
    assert collector.last_health["summary"]["has_warnings"] is False


def test_news_collector_marks_tradingeasy_parser_failure_with_fresh_cache_degraded(
    tmp_path, monkeypatch,
):
    from legacy.collectors import news_collector
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import config

    monkeypatch.setattr(news_collector, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(news_collector, "_SOURCE_HEALTH_FILE", str(tmp_path / "health.json"))
    for key in list(config.NEWS_SOURCES):
        monkeypatch.setitem(config.NEWS_SOURCES, key, False)
    monkeypatch.setitem(config.NEWS_SOURCES, "tradingeasy_report", True)
    now = datetime.now().replace(microsecond=0)
    news_collector._save_cache("TradingEasy研报", [{
        "title": "缓存研报",
        "pub_time": now.isoformat(sep=" "),
        "url": "https://example.test/report",
        "source": "TradingEasy研报",
    }])
    collector = news_collector.NewsCollector()

    def parser_failed():
        collector._tradingeasy_health = {
            "status": "parser_failed", "reason": "report_sections_empty",
        }
        return []

    monkeypatch.setattr(collector, "_collect_tradingeasy_reports", parser_failed)

    items = collector.collect(window_start=now - timedelta(hours=1), window_end=now)
    row = next(x for x in collector.last_health["channels"] if x["name"] == "TradingEasy研报")

    assert [item["title"] for item in items] == ["缓存研报"]
    assert row["status"] == "degraded_cache"
    assert row["reason"] == "parser_failed:report_sections_empty"
    assert row["count"] == 1
    assert collector.last_health["summary"]["has_warnings"] is True


def test_news_collector_marks_misconfigured_source_as_warning(tmp_path, monkeypatch):
    from legacy.collectors import news_collector
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import config

    monkeypatch.setattr(news_collector, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(news_collector, "_SOURCE_HEALTH_FILE", str(tmp_path / "health.json"))
    for key in list(config.NEWS_SOURCES):
        monkeypatch.setitem(config.NEWS_SOURCES, key, False)
    monkeypatch.setitem(config.NEWS_SOURCES, "tradingeasy_report", True)
    collector = news_collector.NewsCollector()

    def misconfigured():
        collector._tradingeasy_health = {
            "status": "misconfigured", "reason": "credentials_not_configured",
        }
        return []

    monkeypatch.setattr(collector, "_collect_tradingeasy_reports", misconfigured)

    assert collector.collect() == []
    assert collector.last_health["summary"] == {
        "enabled": 1, "healthy": 0, "warning": 1, "has_warnings": True,
    }


def test_news_with_unknown_publish_time_is_visible_but_not_fresh(tmp_path, monkeypatch):
    from legacy.collectors import news_collector
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import config

    monkeypatch.setattr(news_collector, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(news_collector, "_SOURCE_HEALTH_FILE", str(tmp_path / "health.json"))
    for key in list(config.NEWS_SOURCES):
        monkeypatch.setitem(config.NEWS_SOURCES, key, False)
    monkeypatch.setitem(config.NEWS_SOURCES, "ths_news", True)
    collector = news_collector.NewsCollector()
    monkeypatch.setattr(
        collector,
        "_collect_ths_news",
        lambda: [{"title": "时间未知", "content": "来源没有发布时间", "pub_time": "not-a-time"}],
    )

    assert collector.collect() == []
    row = next(x for x in collector.last_health["channels"] if x["name"] == "同花顺快讯")
    assert row["status"] == "unparseable"
    assert row["unparseable_count"] == 1
    item = {"pub_time": "not-a-time"}
    assert news_collector._annotate_news_time(item) == 0
    assert item["time_quality"] == "unparseable"
    assert not news_collector._is_in_collection_window(
        item["pub_time"], collector.window_start, collector.window_end
    )


def test_snapshot_keeps_upstream_quote_time_and_does_not_invent_one():
    from legacy.collectors.stock_universe import StockUniverse

    fields = [""] * 50
    fields[30] = "20260801"
    fields[31] = "145959"
    quote_at = StockUniverse._tencent_quote_at(fields)
    assert quote_at is not None
    assert quote_at.isoformat(timespec="seconds") == "2026-08-01T14:59:59"
    fields[30], fields[31] = "20260801145959", "1.22"
    assert StockUniverse._tencent_quote_at(fields) == quote_at
    assert StockUniverse._parse_quote_timestamp("2026-08-01T06:59:59Z") == quote_at

    upstream = StockUniverse._annotate_snapshot(
        {"000001": {"price": 10.0, "quote_at": quote_at.isoformat(), "time_quality": "upstream"}},
        1_700_000_000,
        "腾讯证券",
    )["000001"]
    assert upstream["quote_at"] == "2026-08-01T14:59:59"
    assert upstream["time_quality"] == "upstream"
    assert upstream["captured_at"]

    unknown = StockUniverse._annotate_snapshot(
        {"000002": {"price": 10.0}}, 1_700_000_000, "新浪财经"
    )["000002"]
    assert "quote_at" not in unknown
    assert unknown["captured_at"]
    assert unknown["time_quality"] == "unknown"

    cached = StockUniverse._annotate_snapshot(
        {"000003": {"price": 10.0, "quote_at": "2026-08-01T15:00:00"}},
        1_700_000_000,
        "snapshot_file_cache",
    )["000003"]
    assert cached["time_quality"] == "legacy_unverified"
    assert cached["captured_at"]

    typo_quality = StockUniverse._trusted_timestamped_snapshot({
        "000004": {
            "price": 10.0,
            "quote_at": "2026-08-01T14:59:59",
            "time_quality": "upsteam",
        }
    })
    assert typo_quality == {}


def test_newest_price_uses_timestamp_not_source_priority(app_module):
    from app.services.market_data import newest_price

    picked = newest_price(
        {"price": 10.0, "as_of": "2026-07-14 10:00:00", "source": "tracker"},
        {"price": 10.3, "as_of": "2026-07-14 14:59:00", "source": "snapshot"},
    )

    assert picked["price"] == 10.3
    assert picked["source"] == "snapshot"


def test_history_cache_refetches_when_last_bar_is_stale(tmp_path, monkeypatch):
    from datetime import date
    from legacy.collectors import stock_universe

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(stock_universe, "_today_num", lambda: "20260714")
    monkeypatch.setattr(stock_universe, "_required_history_date", lambda: date(2026, 7, 14))
    cache = tmp_path / "hist_000001_20260714.json"
    cache.write_text(json.dumps([{"date": "2026-07-09", "close": 10.0}]), encoding="utf-8")

    universe = stock_universe.StockUniverse()
    monkeypatch.setattr(universe, "_history_from_tushare", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_adata", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_akshare", lambda code, days: [])
    monkeypatch.setattr(
        universe,
        "_history_from_tencent",
        lambda code, days: [{"date": "2026-07-14", "close": 10.5}],
    )

    history = universe.get_price_history("000001", days=90, use_cache=True)

    assert history[-1]["date"] == "2026-07-14"


def test_kline_localizer_rejects_stale_remote_history(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors.stock_universe import StockUniverse
    from app.services.pattern_scan_service import _fetch_history_for_stock

    monkeypatch.setattr(
        StockUniverse,
        "get_price_history",
        lambda self, code, days, use_cache=True: [{"date": "2026-07-09", "close": 10.0}],
    )
    stock, history, error = _fetch_history_for_stock(
        {"code": "000001", "_required_date": date(2026, 7, 14)},
        45,
    )

    assert stock["code"] == "000001"
    assert history == []
    assert "目标 2026-07-14" in error


def test_kline_localizer_refetches_source_less_cache_before_assigning_basis(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors.stock_universe import StockUniverse
    from app.services.pattern_scan_service import _fetch_history_for_stock

    calls = []

    def fake_history(self, code, days, use_cache=True):
        calls.append(use_cache)
        rows = []
        for offset in range(40):
            day = date(2026, 7, 14) - timedelta(days=39 - offset)
            rows.append({
                "date": str(day), "open": 10.0, "high": 11.0,
                "low": 9.0, "close": 10.5, "volume": 100,
            })
        return rows if use_cache else [{**row, "_source": "akshare_qfq"} for row in rows]

    monkeypatch.setattr(StockUniverse, "get_price_history", fake_history)
    stock, history, error = _fetch_history_for_stock(
        {"code": "000001", "_required_date": date(2026, 7, 14)}, 45,
    )

    assert error == ""
    assert history[0]["_source"] == "akshare_qfq"
    assert stock["_adjustment_basis"] == "qfq"
    assert calls == [True, False]


def test_kline_localizer_rejects_short_fallback_before_dataset_switch(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors.stock_universe import StockUniverse
    from app.services.pattern_scan_service import _fetch_history_for_stock

    rows = [{
        "date": str(date(2026, 7, 10) + timedelta(days=i)),
        "open": 10, "high": 11, "low": 9, "close": 10,
        "volume": 100, "_source": "tencent_unadjusted",
    } for i in range(5)]
    monkeypatch.setattr(
        StockUniverse, "get_price_history", lambda *args, **kwargs: rows,
    )

    stock, history, error = _fetch_history_for_stock(
        {"code": "000001", "_required_date": date(2026, 7, 14), "_history_days": 420},
        420,
    )

    assert history == []
    assert "低于激活阈值" in error
    assert "_source_dataset_version" not in stock


def test_daily_kline_sync_waits_until_close(app_module, monkeypatch):
    from app.services import daily_kline_sync

    monkeypatch.setattr(
        daily_kline_sync,
        "_coverage",
        lambda db, target=None: {
            "target_date": target,
            "latest_kline_date": date(2026, 7, 13),
            "latest_snapshot_date": date(2026, 7, 13),
            "total": 2,
            "covered": 1,
            "missing": 1,
            "stale": True,
        },
    )
    monkeypatch.setattr(daily_kline_sync, "_expected_target_date", lambda: date(2026, 7, 14))
    monkeypatch.setattr(daily_kline_sync, "local_today", lambda: date(2026, 7, 14))
    monkeypatch.setattr(daily_kline_sync, "local_now", lambda: datetime(2026, 7, 14, 15, 0))

    status = daily_kline_sync.run_daily_kline_sync_once(run_after="15:30")

    assert status["status"] == "waiting_close"
    assert status["missing"] == 1


def test_daily_kline_sync_rechecks_only_missing_coverage(app_module, monkeypatch):
    from app.services import daily_kline_sync

    coverages = iter([
        {
            "target_date": date(2026, 7, 14),
            "latest_kline_date": date(2026, 7, 13),
            "latest_snapshot_date": date(2026, 7, 13),
            "total": 2,
            "covered": 1,
            "missing": 1,
            "stale": True,
        },
        {
            "target_date": date(2026, 7, 14),
            "latest_kline_date": date(2026, 7, 14),
            "latest_snapshot_date": date(2026, 7, 13),
            "total": 2,
            "covered": 2,
            "missing": 0,
            "stale": False,
        },
    ])
    calls = []
    monkeypatch.setattr(daily_kline_sync, "_coverage", lambda db, target=None: next(coverages))
    monkeypatch.setattr(daily_kline_sync, "_expected_target_date", lambda: date(2026, 7, 14))
    monkeypatch.setattr(
        daily_kline_sync,
        "ensure_local_klines_for_scan",
        lambda db, **kwargs: calls.append(kwargs) or {"fetched": 1},
    )
    monkeypatch.setattr(
        daily_kline_sync,
        "_sync_tushare_daily",
        lambda db, target: {"received": 2, "stored": 1},
    )

    status = daily_kline_sync.run_daily_kline_sync_once(force=True, workers=99)

    assert status["status"] == "completed"
    assert status["missing"] == 0
    assert calls[0]["max_stocks"] == 0
    assert calls[0]["workers"] == 16
    assert calls[0]["required_date"] == date(2026, 7, 14)
    assert calls[0]["include_st"] is True
    assert calls[0]["require_traded"] is True
    assert calls[0]["allow_short_history"] is True


def test_kline_localization_reports_new_listing_history_as_insufficient_not_error(
    app_module, db, monkeypatch,
):
    from app.services import pattern_scan_service

    target = date(2026, 7, 14)
    stock = {"code": "001399", "name": "新上市样本"}
    monkeypatch.setattr(
        pattern_scan_service,
        "_load_snapshot_stocks",
        lambda db, **kwargs: (target, [dict(stock)]),
    )
    monkeypatch.setattr(
        pattern_scan_service,
        "_codes_with_local_year_klines",
        lambda *args, **kwargs: set(),
    )
    monkeypatch.setattr(
        pattern_scan_service,
        "_fetch_history_for_stock",
        lambda item, days: (
            item,
            [],
            f"{pattern_scan_service._INSUFFICIENT_HISTORY_PREFIX}001399: K线仅 20 条",
        ),
    )
    monkeypatch.setattr(pattern_scan_service, "_local_kline_freshness", lambda *args, **kwargs: {})

    result = pattern_scan_service.ensure_local_klines_for_scan(db, workers=1)

    assert result["errors"] == 0
    assert result["insufficient_history"] == 1
    assert result["insufficient_history_samples"] == ["001399: K线仅 20 条"]


def test_daily_sync_may_activate_short_history_only_for_new_dataset(app_module):
    from app.services.pattern_scan_service import _may_activate_short_history

    history = [{"date": "2026-07-10"}, {"date": "2026-07-11"}]
    valid = {
        "_allow_short_history": True,
        "_has_active_dataset": False,
        "_listing_date": "20260710",
        "_listing_verification_source": "tushare_stock_basic",
        "_required_date": date(2026, 7, 14),
    }
    assert _may_activate_short_history(valid, history, None) is True
    assert _may_activate_short_history({**valid,
        "_allow_short_history": True,
        "_has_active_dataset": True,
    }, history, None) is False
    assert _may_activate_short_history({**valid,
        "_allow_short_history": False,
        "_has_active_dataset": False,
    }, history, None) is False
    assert _may_activate_short_history(valid, history, date(2025, 1, 1)) is False
    assert _may_activate_short_history({
        **valid, "_listing_date": "20100101",
    }, history, None) is False


def test_daily_sync_allows_validated_active_short_history_to_keep_updating(app_module, monkeypatch):
    from app.services.pattern_scan_service import _fetch_history_for_stock
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors.stock_universe import StockUniverse

    history = [
        {"date": "2026-08-06", "open": 10, "high": 10, "low": 10, "close": 10,
         "volume": 1, "change_pct": None, "_source": "tencent_unadjusted"},
        {"date": "2026-08-07", "open": 11, "high": 11, "low": 11, "close": 11,
         "volume": 1, "change_pct": 10, "_source": "tencent_unadjusted"},
    ]
    monkeypatch.setattr(StockUniverse, "get_price_history", lambda self, *args, **kwargs: history)
    stock, rows, error = _fetch_history_for_stock({
        "code": "NEW001",
        "name": "已验证新股",
        "_required_date": date(2026, 8, 7),
        "_required_start_date": None,
        "_history_days": 420,
        "_allow_short_history": True,
        "_has_active_dataset": True,
        "_short_history_verified": True,
        "_verified_listing_date": date(2026, 8, 6),
        "_verification_source": "tushare_stock_basic",
        "_listing_date": "",
    }, 420)

    assert error == ""
    assert rows == history
    assert stock["_short_history_update_rows"] == 2


def test_daily_sync_rejects_full_history_first_date_as_listing_proof(app_module, monkeypatch):
    from app.services.pattern_scan_service import _fetch_history_for_stock
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors.stock_universe import StockUniverse

    history = [{
        "date": "2026-08-07", "open": 10, "high": 10, "low": 10, "close": 10,
        "volume": 1, "change_pct": None, "_source": "tushare_daily", "_full_history": True,
    }]
    monkeypatch.setattr(StockUniverse, "get_price_history", lambda self, *args, **kwargs: history)
    stock, rows, error = _fetch_history_for_stock({
        "code": "OLD001", "_required_date": date(2026, 8, 7),
        "_required_start_date": None, "_history_days": 420,
        "_allow_short_history": True, "_has_active_dataset": False,
        "_short_history_verified": False, "_listing_date": "",
    }, 420)

    assert rows == []
    assert error.startswith("insufficient_history:")
    assert not stock.get("_short_history_rows")


def test_daily_sync_rejects_unverified_active_short_history(app_module, monkeypatch):
    from app.services.pattern_scan_service import _fetch_history_for_stock
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from collectors.stock_universe import StockUniverse

    history = [{
        "date": "2026-08-07", "open": 10, "high": 10, "low": 10, "close": 10,
        "volume": 1, "change_pct": None, "_source": "tencent_unadjusted",
    }]
    monkeypatch.setattr(StockUniverse, "get_price_history", lambda self, *args, **kwargs: history)
    _, rows, error = _fetch_history_for_stock({
        "code": "OLD002", "_required_date": date(2026, 8, 7),
        "_required_start_date": None, "_history_days": 420,
        "_allow_short_history": True, "_has_active_dataset": True,
        "_short_history_verified": False, "_listing_date": "",
    }, 420)

    assert rows == []
    assert error.startswith("insufficient_history:")


def test_daily_kline_sync_without_snapshot_denominator_never_completes_or_warms(
    app_module, monkeypatch,
):
    from app.services import daily_kline_sync

    unknown = {
        "target_date": date(2026, 8, 7), "latest_kline_date": date(2026, 8, 7),
        "latest_snapshot_date": None, "total": None, "covered": 1,
        "missing": None, "coverage_known": False, "stale": False,
    }
    warmed = []
    monkeypatch.setattr(daily_kline_sync, "_coverage", lambda db, target=None: unknown)
    monkeypatch.setattr(daily_kline_sync, "_expected_target_date", lambda: date(2026, 8, 7))
    monkeypatch.setattr(daily_kline_sync, "_sync_tushare_daily", lambda db, target: {"received": 1, "stored": 1})
    monkeypatch.setattr(daily_kline_sync, "ensure_local_klines_for_scan", lambda db, **kwargs: {"fetched": 0})
    monkeypatch.setattr(daily_kline_sync, "_warm_factors_after_kline_sync", lambda *args: warmed.append(True))

    status = daily_kline_sync.run_daily_kline_sync_once(force=True)

    assert status["status"] == "coverage_unknown"
    assert status["coverage_known"] is False
    assert status["total"] is None
    assert warmed == []


def test_daily_kline_coverage_requires_snapshot_from_the_target_date(app_module, db):
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services.daily_kline_sync import _coverage

    target = date(2100, 1, 2)
    previous = date(2100, 1, 1)
    code = "999998"
    db.query(StockKline).filter(StockKline.code == code).delete(synchronize_session=False)
    db.query(StockSnapshot).filter(StockSnapshot.code == code).delete(synchronize_session=False)
    db.add(StockSnapshot(
        date=previous, code=code, name="前日快照", price=10, volume=100, is_final=True,
    ))
    db.add(StockKline(
        code=code, name="目标日K线", date=target, year=target.year, close=10,
        is_active=True,
    ))
    db.commit()

    assert db.query(StockKline).filter(StockKline.code == code, StockKline.date == target).count() == 1

    coverage = _coverage(db, target)

    assert coverage["target_date"] == target
    assert coverage["coverage_known"] is False
    assert coverage["total"] is None
    assert coverage["covered"] == 1


def test_daily_kline_coverage_ignores_inactive_datasets(app_module, db):
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services.daily_kline_sync import _coverage

    target = date(2100, 1, 2)
    inactive_only = "999996"
    active = "999997"
    db.add_all([
        StockSnapshot(
            date=target, code=inactive_only, name="失效数据集", price=10, volume=100,
            is_final=True,
        ),
        StockSnapshot(
            date=target, code=active, name="活跃数据集", price=10, volume=100,
            is_final=True,
        ),
        StockKline(
            code=inactive_only, name="失效数据集", date=target + timedelta(days=1),
            year=target.year, close=10, is_active=False,
        ),
        StockKline(
            code=inactive_only, name="失效数据集", date=target,
            year=target.year, close=10, is_active=False,
        ),
        StockKline(
            code=active, name="活跃数据集", date=target,
            year=target.year, close=10, is_active=True,
        ),
    ])
    db.commit()

    coverage = _coverage(db, target)

    assert coverage["latest_kline_date"] == target
    assert coverage["covered"] == 1
    assert coverage["missing"] == 1
    assert coverage["stale"] is False


def test_stock_list_cache_is_singleflight_and_atomically_readable(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe
    from collectors.cninfo_collector import CninfoCollector

    stocks = (
        [{"code": f"{600000 + i:06d}", "name": "沪", "market": "沪市"} for i in range(1600)]
        + [{"code": f"{1 + i:06d}", "name": "深", "market": "深市"} for i in range(2200)]
        + [{"code": f"{920000 + i:06d}", "name": "北", "market": "北交所"} for i in range(200)]
    )
    calls = []
    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(stock_universe, "_today_num", lambda: "20260809")
    stock_universe._STOCK_LIST_MEM.update(key="", data=[])
    monkeypatch.setattr(
        CninfoCollector, "get_all_stocks",
        lambda self, exclude_st=True: calls.append(True) or list(stocks),
    )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: stock_universe.StockUniverse().get_all_stocks(), range(8)))

    assert len(calls) == 1
    assert all(len(result) == 4000 for result in results)
    assert len(json.loads((tmp_path / "stocks_20260809.json").read_text(encoding="utf-8"))) == 4000


def test_stock_list_cache_write_failure_keeps_healthy_remote_result(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe
    from collectors.cninfo_collector import CninfoCollector

    stocks = (
        [{"code": f"{600000 + i:06d}", "name": "沪", "market": "沪市"} for i in range(1600)]
        + [{"code": f"{1 + i:06d}", "name": "深", "market": "深市"} for i in range(2200)]
        + [{"code": f"{920000 + i:06d}", "name": "北", "market": "北交所"} for i in range(200)]
    )
    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(stock_universe, "_today_num", lambda: "20260809")
    stock_universe._STOCK_LIST_MEM.update(key="", data=[])
    monkeypatch.setattr(CninfoCollector, "get_all_stocks", lambda self, exclude_st=True: list(stocks))
    monkeypatch.setattr(stock_universe.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("disk full")))

    result = stock_universe.StockUniverse().get_all_stocks()

    assert len(result) == 4000
    assert stock_universe._STOCK_LIST_MEM["data"] == stocks
    assert stock_universe.get_stock_list_health()["status"] == "warning"
    assert stock_universe.get_stock_list_health()["source"] == "remote_memory_only"


def test_stock_list_historical_fallback_has_seven_day_limit(tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import collectors.stock_universe as stock_universe
    from collectors.cninfo_collector import CninfoCollector

    stocks = (
        [{"code": f"{600000 + i:06d}", "name": "沪", "market": "沪市"} for i in range(1600)]
        + [{"code": f"{1 + i:06d}", "name": "深", "market": "深市"} for i in range(2200)]
        + [{"code": f"{920000 + i:06d}", "name": "北", "market": "北交所"} for i in range(200)]
    )
    recent = tmp_path / "stocks_20260805.json"
    expired = tmp_path / "stocks_20260720.json"
    recent.write_text(json.dumps(stocks, ensure_ascii=False), encoding="utf-8")
    expired.write_text(json.dumps(stocks, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(stock_universe, "_today_num", lambda: "20260809")
    monkeypatch.setattr(stock_universe, "_stock_list_cache_age_days", lambda path: {
        str(recent): 4, str(expired): 20,
    }.get(str(path)))
    monkeypatch.setattr(CninfoCollector, "get_all_stocks", lambda self, exclude_st=True: [])
    monkeypatch.setattr(stock_universe.StockUniverse, "_get_stocks_akshare", lambda self: [])
    stock_universe._STOCK_LIST_MEM.update(key="", data=[])

    assert len(stock_universe.StockUniverse().get_all_stocks()) == 4000
    health = stock_universe.get_stock_list_health()
    assert health["status"] == "warning"
    assert health["fallback_file"] == recent.name
    assert health["fallback_age_days"] == 4

    recent.unlink()
    stock_universe._STOCK_LIST_MEM.update(key="", data=[])
    assert stock_universe.StockUniverse().get_all_stocks() == []
    assert stock_universe.get_stock_list_health()["status"] == "error"


def test_daily_kline_factor_warmup_is_bounded_and_idempotent(app_module, db, monkeypatch, tmp_path):
    from app.services import daily_kline_sync
    from app.services import factor_service
    from app.repositories import position_repo

    target = date(2026, 7, 14)
    calls = []
    monkeypatch.setattr(daily_kline_sync, "_FACTOR_WARMUP_STATE_FILE", str(tmp_path / "warmup.json"))
    monkeypatch.setattr(daily_kline_sync, "_latest_stage_cache_data", lambda: ({
        "candidate_codes": ["000001", "000002", "000001"],
        "market_data_date": "2026-07-13",
        "snapshot": {"000001": {"price": 99}},
    }, "stages_run_9.pkl"))
    monkeypatch.setattr(position_repo, "list_open", lambda: [{"code": "000003"}])
    monkeypatch.setattr(position_repo, "list_watchlist", lambda: [{"code": "000002"}])
    monkeypatch.setattr(daily_kline_sync.settings, "DAILY_KLINE_FACTOR_WARMUP_ENABLED", True)
    monkeypatch.setattr(daily_kline_sync.settings, "DAILY_KLINE_FACTOR_WARMUP_MAX_CODES", 2)

    def fake_build(codes, *, snapshot, target_date):
        calls.append((list(codes), snapshot, target_date))
        return ({code: {} for code in codes}, {code: {} for code in codes}, {
            "remote_complete_count": len(codes),
            "money_flow_complete_count": len(codes),
            "finance_complete_count": len(codes),
        })

    monkeypatch.setattr(factor_service, "build_enriched_factor_map", fake_build)

    first = daily_kline_sync._warm_factors_after_kline_sync(db, target)
    second = daily_kline_sync._warm_factors_after_kline_sync(db, target)

    assert calls == [(["000003", "000002"], {}, target)]
    assert first["status"] == "completed"
    assert first["requested_count"] == 2
    assert first["remote_complete"] == 2
    assert second["status"] == "already_completed"


def test_daily_kline_sync_stays_completed_when_factor_warmup_fails(app_module, monkeypatch):
    from app.services import daily_kline_sync

    complete_coverage = {
        "target_date": date(2026, 7, 14),
        "latest_kline_date": date(2026, 7, 14),
        "latest_snapshot_date": date(2026, 7, 14),
        "total": 2,
        "covered": 2,
        "missing": 0,
        "stale": False,
    }
    monkeypatch.setattr(daily_kline_sync, "_coverage", lambda db, target=None: complete_coverage)
    monkeypatch.setattr(daily_kline_sync, "_expected_target_date", lambda: date(2026, 7, 14))
    monkeypatch.setattr(daily_kline_sync, "_warm_factors_after_kline_sync", lambda db, target: {
        "status": "failed", "target_date": str(target), "error": "upstream down",
    })

    status = daily_kline_sync.run_daily_kline_sync_once(force=True)

    assert status["status"] == "completed"
    assert status["last_error"] == ""
    assert status["factor_warmup"]["status"] == "failed"


def test_daily_kline_sync_core_state_persists_and_recovers_interruption(app_module, monkeypatch, tmp_path):
    from app.services import daily_kline_sync

    state_file = tmp_path / "daily-kline-sync.json"
    monkeypatch.setattr(daily_kline_sync, "_KLINE_SYNC_STATE_FILE", str(state_file))
    daily_kline_sync._set_state(status="running", running=True, target_date="2026-07-31")

    recovered = daily_kline_sync._load_sync_state()

    assert recovered["running"] is False
    assert recovered["status"] == "failed"
    assert "服务重启" in recovered["last_error"]


def test_daily_kline_sync_guard_catches_top_level_error(app_module, monkeypatch, tmp_path):
    from app.services import daily_kline_sync

    monkeypatch.setattr(
        daily_kline_sync, "_KLINE_SYNC_STATE_FILE", str(tmp_path / "daily-kline-sync.json"),
    )
    monkeypatch.setattr(
        daily_kline_sync,
        "run_daily_kline_sync_once",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    status = daily_kline_sync._run_daily_kline_sync_guarded(run_after="15:30", workers=1)

    assert status["status"] == "failed"
    assert status["running"] is False
    assert status["last_error"] == "RuntimeError: boom"


def test_daily_kline_sync_new_target_bypasses_previous_retry_throttle(app_module, monkeypatch):
    from app.services import daily_kline_sync

    monkeypatch.setattr(
        daily_kline_sync, "local_now", lambda: datetime(2026, 8, 1, 18, 40),
    )
    state = {
        "target_date": "2026-07-14",
        "last_attempt_at": "2026-08-01T18:31:28",
    }

    assert daily_kline_sync._retry_ready_for_target(
        state, date(2026, 7, 31), retry_interval_sec=3600,
    ) is True
    assert daily_kline_sync._retry_ready_for_target(
        {**state, "target_date": "2026-07-31", "status": "failed"},
        date(2026, 7, 31),
        retry_interval_sec=3600,
    ) is False
    assert daily_kline_sync._retry_ready_for_target(
        {**state, "target_date": "2026-07-31", "status": "coverage_unknown"},
        date(2026, 7, 31),
        retry_interval_sec=3600,
    ) is False
    assert daily_kline_sync._retry_ready_for_target(
        {**state, "target_date": "2026-07-30", "status": "coverage_unknown"},
        date(2026, 7, 31),
        retry_interval_sec=3600,
    ) is True
    assert daily_kline_sync._retry_ready_for_target(
        {
            **state,
            "target_date": "2026-07-31",
            "status": "completed",
            "factor_warmup": {"status": "completed"},
        },
        date(2026, 7, 31),
        retry_interval_sec=3600,
    ) is False
    assert daily_kline_sync._retry_ready_for_target(
        {**state, "target_date": "2026-07-31", "status": "stopping"},
        date(2026, 7, 31),
        retry_interval_sec=3600,
    ) is False


def test_daily_kline_sync_concurrent_state_writes_are_atomic(app_module, monkeypatch, tmp_path):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from app.services import daily_kline_sync

    state_file = tmp_path / "daily-kline-sync.json"
    monkeypatch.setattr(daily_kline_sync, "_KLINE_SYNC_STATE_FILE", str(state_file))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda value: daily_kline_sync._save_sync_state({"value": value}), range(40)))

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["value"] in range(40)
    assert list(tmp_path.glob("*.tmp")) == []


def test_daily_kline_sync_universe_includes_traded_st_only(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pattern_scan_service import _load_snapshot_stocks

    # Keep this later than the synthetic dates used by other full-suite tests;
    # _load_snapshot_stocks intentionally selects the globally latest snapshot.
    target = date(2198, 12, 31)
    rows = [
        StockSnapshot(date=target, code="000001", name="普通股票", price=10, volume=100, is_final=True),
        StockSnapshot(date=target, code="000002", name="ST 测试", price=5, volume=100, is_final=True),
        StockSnapshot(date=target, code="000003", name="停牌股票", price=8, volume=0, is_final=True),
    ]
    db.add_all(rows)
    db.commit()
    try:
        latest, stocks = _load_snapshot_stocks(db, include_st=True, require_traded=True)
        assert latest == target
        assert {item["code"] for item in stocks} == {"000001", "000002"}
    finally:
        for row in rows:
            db.delete(row)
        db.commit()


def test_daily_kline_bulk_tushare_only_fills_missing_rows(app_module, db, monkeypatch):
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services import daily_kline_sync

    target = date(2097, 12, 31)
    snapshots = [
        StockSnapshot(date=target, code="000011", name="已有", price=10, volume=100, is_final=True),
        StockSnapshot(date=target, code="000012", name="缺失", price=20, volume=200, is_final=True),
    ]
    existing = StockKline(
        code="000011", name="已有", date=target, year=target.year,
        open=9, high=11, low=8, close=10, volume=100, source="keep_existing",
        adjustment_basis="unadjusted",
        source_dataset_version="cn_daily_unadjusted_v1",
        is_active=True,
    )
    db.add_all([*snapshots, existing])
    db.commit()
    monkeypatch.setattr(daily_kline_sync, "_fetch_tushare_daily", lambda day: [
        {"ts_code": "000011.SZ", "open": 99, "high": 99, "low": 99, "close": 99, "vol": 1},
        {"ts_code": "000012.SZ", "open": 19, "high": 21, "low": 18, "close": 20, "vol": 200},
    ])
    try:
        result = daily_kline_sync._sync_tushare_daily(db, target)
        kept = db.query(StockKline).filter_by(code="000011", date=target).one()
        added = (
            db.query(StockKline)
            .filter_by(code="000012", date=target)
            .execution_options(include_inactive_klines=True)
            .one()
        )
        assert result == {"received": 2, "stored": 1}
        assert kept.close == 10
        assert kept.source == "keep_existing"
        assert added.close == 20
        assert added.source == "tushare_daily"
        assert added.is_active is False
    finally:
        db.query(StockKline).filter(StockKline.date == target).delete(synchronize_session=False)
        db.query(StockSnapshot).filter(StockSnapshot.date == target).delete(synchronize_session=False)
        db.commit()


def test_daily_kline_bulk_tushare_does_not_require_same_day_snapshot(app_module, db, monkeypatch):
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services import daily_kline_sync

    snapshot_day = date(2097, 12, 29)
    target = date(2097, 12, 30)
    db.add(StockSnapshot(
        date=snapshot_day,
        code="000013",
        name="前日股票",
        price=10,
        volume=100,
        is_final=True,
    ))
    db.commit()
    monkeypatch.setattr(daily_kline_sync, "_fetch_tushare_daily", lambda day: [
        {"ts_code": "000013.SZ", "open": 10, "high": 11, "low": 9, "close": 10.5, "vol": 200},
    ])
    try:
        result = daily_kline_sync._sync_tushare_daily(db, target)
        added = (
            db.query(StockKline)
            .filter_by(code="000013", date=target)
            .execution_options(include_inactive_klines=True)
            .one()
        )
        assert result == {"received": 1, "stored": 1}
        assert added.name == "前日股票"
        assert added.close == 10.5
        assert added.is_active is False
    finally:
        db.query(StockKline).filter(StockKline.date == target).delete(synchronize_session=False)
        db.query(StockSnapshot).filter(StockSnapshot.date == snapshot_day).delete(synchronize_session=False)
        db.commit()


def test_daily_kline_expected_target_uses_latest_trading_day_on_weekend(app_module, monkeypatch):
    from app.services import daily_kline_sync

    monkeypatch.setattr(daily_kline_sync, "local_today", lambda: date(2026, 7, 19))
    monkeypatch.setattr(daily_kline_sync, "is_trading_day_safe", lambda day: False)
    monkeypatch.setattr(
        daily_kline_sync,
        "latest_trading_day_on_or_before",
        lambda day: date(2026, 7, 17),
    )

    assert daily_kline_sync._expected_target_date() == date(2026, 7, 17)


def test_sina_history_uses_json_endpoint(app_module, monkeypatch):
    from collectors import stock_universe

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return [{
                "day": "2026-07-14", "open": "10", "high": "11",
                "low": "9", "close": "10.5", "volume": "123",
            }]

    class Session:
        def get(self, url, **kwargs):
            assert "getKLineData" in url
            assert kwargs["params"]["symbol"] == "sz000001"
            return Response()

    monkeypatch.setattr(stock_universe, "no_proxy_session", lambda: Session())
    history = stock_universe.StockUniverse()._history_from_sina("000001", 45)

    assert history[0]["date"] == "2026-07-14"
    assert history[0]["close"] == 10.5
    assert history[0]["_source"] == "sina_unadjusted"


def test_no_proxy_call_forces_requests_sessions_direct(monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from utils.no_proxy_http import no_proxy_call

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:7897")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7897")
    seen = {}

    def third_party_fn():
        import requests

        session = requests.Session()
        seen["trust_env"] = session.trust_env
        seen["proxies"] = dict(session.proxies or {})
        seen["user_agent"] = session.headers.get("User-Agent", "")
        return "ok"

    assert no_proxy_call(third_party_fn) == "ok"
    assert seen["trust_env"] is False
    assert seen["proxies"] == {}
    assert "Mozilla" in seen["user_agent"]
    assert os.environ["http_proxy"] == "http://127.0.0.1:7897"


def test_news_pub_time_parser_uses_real_string_lengths():
    from legacy.collectors.news_collector import _parse_news_timestamp

    assert _parse_news_timestamp("2026-05-25 11:23:08") > 0
    assert _parse_news_timestamp("2026-05-25 11:23") > 0
    assert _parse_news_timestamp("2026-05-25") > 0
    assert _parse_news_timestamp("bad-time") == 0


def test_news_window_keeps_weekend_gap_without_fixed_24_hour_cutoff():
    from legacy.collectors.news_collector import _is_in_collection_window

    start = datetime(2026, 7, 10, 16, 0)
    end = datetime(2026, 7, 13, 17, 0)

    assert _is_in_collection_window("2026-07-10 19:10:41", start, end)
    assert not _is_in_collection_window("2026-07-10 15:59:59", start, end)


def test_low_value_prefilter_filters_routine_announcements():
    from legacy.collectors.news_collector import _is_low_value

    assert _is_low_value({"title": "某公司2025年年度股东大会法律意见书"})
    assert _is_low_value({"title": "某公司2024年年度权益分派实施公告"})
    assert _is_low_value({"title": "某公司关于募集资金年度存放与使用情况的专项报告"})
    assert _is_low_value({"title": "某公司H股公告：翌日披露报表"})
    assert not _is_low_value({"title": "早间提示：央行宣布降准"})
    assert not _is_low_value({"title": "盘前必读：重大产业政策发布"})
    assert not _is_low_value({"title": "公司债券回售实施结果公告"})
    assert not _is_low_value({"title": "债券兑付公告：本期兑付金额20亿元"})
    assert not _is_low_value({"title": "某公司签订重大算力合同"})


def test_news_duplicate_merge_keeps_source_confirmation():
    from legacy.collectors.news_collector import _merge_duplicate_news

    base = {
        "title": "某公司签订重大算力合同",
        "content": "短内容",
        "source": "东方财富",
        "pub_time": "2026-06-14 09:00:00",
        "url": "",
    }
    duplicate = {
        "title": "【快讯】某公司签订重大算力合同",
        "content": "更完整的合同金额、交付周期和客户信息",
        "source": "同花顺",
        "pub_time": "2026-06-14 10:00:00",
        "url": "https://example.com/news",
    }

    _merge_duplicate_news(base, duplicate)

    assert base["merged_sources"] == ["东方财富", "同花顺"]
    assert base["source_count"] == 2
    assert base["content"] == duplicate["content"]
    assert base["pub_time"] == duplicate["pub_time"]
    assert base["url"] == duplicate["url"]


def test_news_source_evidence_classification_is_conservative():
    from legacy.collectors.news_collector import _source_evidence_metadata

    assert _source_evidence_metadata("上交所") == {
        "source_type": "official_filing",
        "trust_level": "primary",
    }
    assert _source_evidence_metadata("TradingEasy研报") == {
        "source_type": "third_party_research",
        "trust_level": "secondary",
    }
    assert _source_evidence_metadata("财联社") == {
        "source_type": "market_news",
        "trust_level": "secondary",
    }


def test_stage_news_cache_ttl_invalidates_dependent_outputs(tmp_path):
    from app.services.pipeline.cache import StageCache
    from app.services.pipeline_service import (
        _invalidate_news_stage_cache,
        _is_news_stage_cache_stale,
    )

    cache = StageCache(str(tmp_path / "stage.pkl"))
    cache.set("raw_news", [{"title": "morning"}])
    cache.set("raw_news_collected_at", 1000)
    cache.set("analyzed_news", [{"title": "old scored"}])
    cache.set("summary", [{"title": "old summary"}])
    cache.set("snapshot", {"000001": {"price": 10.0}})

    ai_cache = tmp_path / "ai.json"
    ai_cache.write_text("{}", encoding="utf-8")

    assert _is_news_stage_cache_stale(cache, now_ts=5000, ttl_seconds=3600)
    _invalidate_news_stage_cache(cache, str(ai_cache))

    assert not cache.has("raw_news")
    assert not cache.has("analyzed_news")
    assert not cache.has("summary")
    assert cache.has("snapshot")
    assert not ai_cache.exists()


def test_pipeline_news_window_starts_from_previous_run_with_overlap(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.pipeline_service import _news_collection_window

    previous = AnalysisRun(
        run_date=date(2099, 1, 3),
        status="completed",
        started_at=datetime(2099, 1, 3, 16, 30),
    )
    current = AnalysisRun(
        run_date=date(2099, 1, 4),
        status="running",
        started_at=datetime(2099, 1, 4, 17, 0),
    )
    db.add_all([previous, current])
    db.commit()
    try:
        start, end = _news_collection_window(
            db, current, now=datetime(2099, 1, 4, 17, 5)
        )
        assert start == datetime(2099, 1, 3, 16, 0)
        assert end == datetime(2099, 1, 4, 17, 5)
    finally:
        db.delete(current)
        db.delete(previous)
        db.commit()


def test_stage_news_cache_negative_ttl_disables_stale_check(tmp_path):
    from app.services.pipeline.cache import StageCache
    from app.services.pipeline_service import _is_news_stage_cache_stale

    cache = StageCache(str(tmp_path / "stage.pkl"))
    cache.set("raw_news", [{"title": "morning"}])
    cache.set("raw_news_collected_at", 1000)

    assert not _is_news_stage_cache_stale(cache, now_ts=999999, ttl_seconds=-1)


def test_stage_news_cache_without_timestamp_falls_back_to_file_mtime(tmp_path):
    from app.services.pipeline.cache import StageCache
    from app.services.pipeline_service import _is_news_stage_cache_stale

    path = tmp_path / "stage.pkl"
    cache = StageCache(str(path))
    cache.set("raw_news", [{"title": "legacy"}])
    os.utime(path, (1000, 1000))

    assert _is_news_stage_cache_stale(cache, now_ts=5000, ttl_seconds=3600)


def test_latest_trading_day_on_or_before_weekend(monkeypatch):
    from app.utils import trading_dates

    monkeypatch.setattr(
        trading_dates,
        "is_trading_day_safe",
        lambda day=None: (day or date.today()).weekday() < 5,
    )

    assert trading_dates.latest_trading_day_on_or_before(date(2026, 6, 14)) == date(2026, 6, 12)
    assert trading_dates.latest_trading_day_on_or_before(date(2026, 6, 12)) == date(2026, 6, 12)


def test_local_kline_completion_requires_latest_date_and_enough_rows(app_module, db):
    from app.models.kline import StockKline
    from app.services.pattern_scan_service import _codes_with_local_year_klines

    db.query(StockKline).filter(StockKline.code.in_(["KLINE1", "KLINE2", "KLINE3"])).delete()
    latest = date(2026, 6, 12)
    rows = [
        StockKline(code="KLINE1", name="过少", date=latest, year=2026, close=10.0,
                   adjustment_basis="unadjusted", source_dataset_version="test_v1", is_active=True),
        StockKline(code="KLINE2", name="过旧", date=date(2026, 6, 3), year=2026, close=10.0,
                   adjustment_basis="unadjusted", source_dataset_version="test_v1", is_active=True),
    ]
    for i in range(35):
        rows.append(
            StockKline(
                code="KLINE3",
                name="完整",
                date=date(2026, 4, 1) + timedelta(days=i),
                year=2026,
                close=10.0 + i,
                adjustment_basis="unadjusted",
                source_dataset_version="test_v1",
                is_active=True,
            )
        )
    rows[-1].date = latest
    db.add_all(rows)
    db.commit()

    complete = _codes_with_local_year_klines(
        db,
        ["KLINE1", "KLINE2", "KLINE3"],
        2026,
        latest_date=latest,
        min_rows=35,
    )

    assert complete == {"KLINE3"}


def test_local_kline_freshness_reports_stale_coverage(app_module, db):
    from app.models.kline import StockKline
    from app.services.pattern_scan_service import _local_kline_freshness

    codes = ["FRESH1", "FRESH2", "FRESH3"]
    db.query(StockKline).filter(StockKline.code.in_(codes)).delete()
    latest = date(2026, 6, 12)
    db.add_all([
        StockKline(code="FRESH1", name="新", date=latest, year=2026, close=10.0,
                   adjustment_basis="unadjusted", source_dataset_version="test_v1", is_active=True),
        StockKline(code="FRESH2", name="旧", date=date(2026, 6, 11), year=2026, close=9.0,
                   adjustment_basis="unadjusted", source_dataset_version="test_v1", is_active=True),
    ])
    db.commit()

    freshness = _local_kline_freshness(db, codes, latest, target_year=2026)

    assert freshness["local_kline_up_to_date"] == 1
    assert freshness["local_kline_stale_count"] == 2
    assert freshness["local_kline_coverage_pct"] == 33.3
    assert freshness["local_kline_latest_date"] == "2026-06-12"
    assert "本地K线仅 1/3" in freshness["kline_warning"]


def test_factor_history_marks_local_kline_close_tail(app_module, db):
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot
    from app.services.factor_service import _compute_technical, _history_from_db

    code = "TAIL01"
    target = date(2026, 6, 26)
    db.query(StockKline).filter(StockKline.code == code).delete()
    db.query(StockSnapshot).filter(StockSnapshot.code == code).delete()
    start = date(2026, 4, 20)
    for i in range(45):
        day = start + timedelta(days=i)
        db.add(StockKline(
            code=code,
            name="尾部补齐",
            date=day,
            year=day.year,
            open=10 + i * 0.1,
            high=10.2 + i * 0.1,
            low=9.8 + i * 0.1,
            close=10 + i * 0.1,
            volume=1000 + i,
            adjustment_basis="unadjusted",
            source_dataset_version="test_v1",
            is_active=True,
        ))
    for day, price in ((date(2026, 6, 24), 15.0), (target, 15.5)):
        db.add(StockSnapshot(
            code=code,
            name="尾部补齐",
            date=day,
            price=price,
            change_pct=1.0,
            volume=2000,
        ))
    db.commit()

    history, source = _history_from_db(db, code, target_date=target, limit=90)
    technical = _compute_technical(history, source=source)

    assert source == "ohlc_local_close_tail"
    assert history[-1]["date"] == str(target)
    assert technical["macd"] is not None
    assert technical["kdj_k"] is None


def test_clear_date_cache_files_removes_daily_news_and_run_cache(tmp_path, monkeypatch):
    from datetime import date
    from app.config import settings
    from app.services.pipeline import cleanup

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    stage_dir = tmp_path / "stage_cache"
    ai_dir = tmp_path / "ai_cache"
    stage_dir.mkdir()
    ai_dir.mkdir()

    keep_file = data_dir / "news_score_cache.json"
    files_to_delete = [
        data_dir / "news_20260601_巨潮快讯.json",
        data_dir / "news_20260601_上市公司公告.json",
        data_dir / "snapshot_20260601.json",
        data_dir / "stocks_20260601.json",
        data_dir / "hist_000001_20260601.json",
        stage_dir / "stages_run_7.pkl",
        ai_dir / "ai_run_7.json",
    ]
    for path in [keep_file, *files_to_delete]:
        path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(settings, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cleanup, "_stage_cache_path", lambda rid: str(stage_dir / f"stages_run_{rid}.pkl"))
    monkeypatch.setattr(cleanup, "_ai_cache_path", lambda rid: str(ai_dir / f"ai_run_{rid}.json"))

    result = cleanup.clear_date_cache_files(date(2026, 6, 1), run_ids=[7])

    assert result["deleted_count"] == len(files_to_delete)
    assert all(not path.exists() for path in files_to_delete)
    assert keep_file.exists()


def test_cninfo_announcements_continue_after_single_empty_page(monkeypatch):
    from legacy.collectors import cninfo_collector
    from legacy.collectors.cninfo_collector import CninfoCollector

    collector = CninfoCollector()
    payloads = {
        1: [{"announcementId": "a1", "announcementTitle": "公告1", "secName": "甲", "secCode": "000001", "announcementTime": 1771776000000}],
        2: [],
        3: [{"announcementId": "a2", "announcementTitle": "公告2", "secName": "乙", "secCode": "000002", "announcementTime": 1771776000000}],
    }
    pages = []

    class Resp:
        def __init__(self, items):
            self._items = items

        def json(self):
            return {"announcements": self._items}

    def fake_post(url, data, timeout):
        pages.append(data["pageNum"])
        return Resp(payloads.get(data["pageNum"], []))

    monkeypatch.setattr(collector.session, "post", fake_post)
    monkeypatch.setattr(cninfo_collector.time, "sleep", lambda _: None)

    rows = collector._collect_announcements_today(pages=3)

    assert pages == [1, 2, 3]
    assert [r["title"] for r in rows] == [
        "【公告】甲(000001): 公告1",
        "【公告】乙(000002): 公告2",
    ]


def test_cninfo_collect_news_merges_quick_news_and_announcements(monkeypatch):
    from legacy.collectors.cninfo_collector import CninfoCollector

    collector = CninfoCollector()
    monkeypatch.delenv("CNINFO_INCLUDE_ANNOUNCEMENTS", raising=False)
    monkeypatch.setattr(collector, "_try_quick_news", lambda: [
        {"title": "快讯1", "url": "https://example.com/quick1", "source": "巨潮快讯"},
    ])
    monkeypatch.setattr(collector, "_collect_announcements_today", lambda *_: [
        {"title": "公告1", "url": "https://example.com/ann1", "source": "巨潮公告"},
    ])

    rows = collector.collect_news()

    assert [r["title"] for r in rows] == ["快讯1", "公告1"]


def test_cninfo_announcements_use_incremental_date_range(monkeypatch):
    from legacy.collectors.cninfo_collector import CninfoCollector

    collector = CninfoCollector()
    request_data = {}

    class Resp:
        def json(self):
            return {"announcements": [], "totalpages": 1, "hasMore": False}

    def fake_post(url, data, timeout):
        request_data.update(data)
        return Resp()

    monkeypatch.setattr(collector.session, "post", fake_post)
    collector._collect_announcements_today(
        datetime(2026, 7, 10, 16, 0),
        datetime(2026, 7, 13, 17, 0),
        pages=1,
    )

    assert request_data["seDate"] == "2026-07-10~2026-07-13"


def test_cninfo_announcements_use_page_size_30_and_stop_at_totalpages(monkeypatch):
    from legacy.collectors import cninfo_collector
    from legacy.collectors.cninfo_collector import CninfoCollector

    collector = CninfoCollector()
    requests_seen = []

    class Resp:
        def __init__(self, page):
            self.page = page

        def json(self):
            return {
                "announcements": [{
                    "announcementId": f"a{self.page}",
                    "announcementTitle": f"公告{self.page}",
                    "secName": "甲",
                    "secCode": "000001",
                    "announcementTime": 1771776000000,
                }],
                "totalpages": 2,
                "hasMore": self.page < 2,
            }

    def fake_post(url, data, timeout):
        requests_seen.append((data["pageNum"], data["pageSize"]))
        return Resp(data["pageNum"])

    monkeypatch.setattr(collector.session, "post", fake_post)
    monkeypatch.setattr(cninfo_collector.time, "sleep", lambda _: None)

    rows = collector._collect_announcements_today(pages=100)

    assert requests_seen == [(1, 30), (2, 30)]
    assert len(rows) == 2


def test_cninfo_announcements_stop_when_pages_repeat(monkeypatch):
    from legacy.collectors import cninfo_collector
    from legacy.collectors.cninfo_collector import CninfoCollector

    collector = CninfoCollector()
    pages_seen = []

    class Resp:
        def json(self):
            return {
                "announcements": [{
                    "announcementId": "same-page-item",
                    "announcementTitle": "第一页重复公告",
                    "secName": "甲",
                    "secCode": "000001",
                    "announcementTime": 1771776000000,
                }],
                "totalpages": 7,
                "hasMore": True,
            }

    def fake_post(url, data, timeout):
        pages_seen.append(data["pageNum"])
        return Resp()

    monkeypatch.setattr(collector.session, "post", fake_post)
    monkeypatch.setattr(cninfo_collector.time, "sleep", lambda _: None)

    rows = collector._collect_announcements_today(pages=100)

    assert pages_seen[:4] == [1, 2, 2, 2]
    assert len(rows) == 1
    assert collector.last_announcement_meta["complete"] is False
    assert collector.last_announcement_meta["stop_reason"] == "repeated_page"


def test_cninfo_announcements_recover_by_market_partition(monkeypatch):
    from legacy.collectors import cninfo_collector
    from legacy.collectors.cninfo_collector import CninfoCollector

    collector = CninfoCollector()

    class Resp:
        def __init__(self, data):
            self.data = data

        def json(self):
            plate = self.data["plate"]
            page = self.data["pageNum"]
            if not plate:
                item_id = "same" if page > 1 else "root"
                return {
                    "announcements": [{
                        "announcementId": item_id,
                        "announcementTitle": item_id,
                        "secCode": "000001",
                        "announcementTime": 1771776000000,
                    }],
                    "totalpages": 7,
                    "hasMore": True,
                }
            return {
                "announcements": [{
                    "announcementId": f"{plate}-1",
                    "announcementTitle": f"{plate}公告",
                    "secCode": "000001",
                    "announcementTime": 1771776000000,
                }],
                "totalpages": 1,
                "hasMore": False,
            }

    monkeypatch.setattr(collector.session, "post", lambda url, data, timeout: Resp(data))
    monkeypatch.setattr(cninfo_collector.time, "sleep", lambda _: None)

    rows = collector._collect_announcements_today(pages=100)

    assert collector.last_announcement_meta["complete"] is True
    assert collector.last_announcement_meta["stop_reason"] == "partition_recovery"
    assert {p["label"] for p in collector.last_announcement_meta["partitions"]} == {"全市场", "深市", "沪市", "北交所"}
    assert len(rows) == 5


def test_adata_snapshot_parser_normalizes_codes_and_filters_st(monkeypatch):
    import pandas as pd
    from legacy.collectors.stock_universe import StockUniverse

    universe = StockUniverse()
    df = pd.DataFrame([
        {
            "stock_code": "SZ000001",
            "short_name": "平安银行",
            "price": 10.5,
            "change_pct": 1.2,
            "volume": 12345,
        },
        {
            "stock_code": "600000.SH",
            "short_name": "浦发银行",
            "price": 8.8,
            "change_pct": -0.5,
        },
        {
            "stock_code": "000002",
            "short_name": "ST测试",
            "price": 1.0,
        },
    ])

    snapshot = universe._parse_adata_snapshot_df(df)

    assert snapshot["000001"]["name"] == "平安银行"
    assert snapshot["000001"]["price"] == 10.5
    assert snapshot["600000"]["change_pct"] == -0.5
    assert "000002" not in snapshot


def test_adata_history_parser_sorts_and_maps_fields():
    import pandas as pd
    from legacy.collectors.stock_universe import StockUniverse

    universe = StockUniverse()
    df = pd.DataFrame([
        {"trade_date": "2026-01-03", "open": 10, "close": 11, "high": 12, "low": 9, "volume": 1000, "change_pct": 3},
        {"trade_date": "2026-01-02", "open": 9, "close": 10, "high": 10.5, "low": 8.8, "volume": 900, "change_pct": 1},
    ])

    history = universe._parse_adata_history_df(df)

    assert [row["date"] for row in history] == ["2026-01-02", "2026-01-03"]
    assert history[0]["close"] == 10.0
    assert history[1]["volume"] == 1000.0


def test_adata_snapshot_rejects_partial_coverage(monkeypatch):
    import sys
    import types
    import pandas as pd
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse

    universe = StockUniverse()
    stocks = [{"code": f"{i:06d}", "name": f"股票{i}"} for i in range(3000)]

    def fake_current(code_list=None):
        return pd.DataFrame([{
            "stock_code": "000001",
            "short_name": "平安银行",
            "price": 10.5,
        }])

    fake_adata = types.SimpleNamespace(
        stock=types.SimpleNamespace(
            market=types.SimpleNamespace(list_market_current=fake_current)
        )
    )
    monkeypatch.setitem(sys.modules, "adata", fake_adata)
    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: stocks)
    monkeypatch.setattr(stock_universe.time, "sleep", lambda _: None)

    assert universe._snapshot_from_adata() == {}


def test_market_snapshot_uses_tencent_without_futile_sina_attempt(tmp_path, monkeypatch):
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    universe = StockUniverse()
    stocks = [{"code": f"{i:06d}", "name": f"股票{i}"} for i in range(5000)]
    calls = []

    def full_enough():
        calls.append("full")
        quote_at = datetime.now().isoformat(timespec="seconds")
        return {f"{i:06d}": {
            "name": f"股票{i}", "price": 10.0,
            "quote_at": quote_at, "time_quality": "upstream",
        } for i in range(4600)}

    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: stocks)
    monkeypatch.setattr(
        universe, "_snapshot_from_sina",
        lambda: (_ for _ in ()).throw(AssertionError("执行级快照不应调用新浪")),
    )
    monkeypatch.setattr(universe, "_snapshot_from_tencent", full_enough)
    monkeypatch.setattr(universe, "_snapshot_from_adata", lambda: (_ for _ in ()).throw(AssertionError("不应继续调用")))
    monkeypatch.setattr(universe, "_snapshot_from_em_all", lambda: {})
    monkeypatch.setattr(universe, "_snapshot_from_em_split", lambda: {})

    snapshot = universe.get_market_snapshot(use_cache=False)

    assert calls == ["full"]
    assert len(snapshot) == 4600


def test_snapshot_coverage_uses_expected_intersection_and_each_market(monkeypatch):
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse, get_snapshot_coverage_health

    monkeypatch.setattr(stock_universe, "_MIN_SNAPSHOT_ABSOLUTE", 1)
    monkeypatch.setattr(stock_universe, "_MIN_SNAPSHOT_HIGH_COVERAGE_ACCEPT", 1)
    universe = StockUniverse()
    expected = {
        *{f"600{i:03d}" for i in range(10)},
        *{f"000{i:03d}" for i in range(10)},
        *{f"920{i:03d}" for i in range(10)},
    }
    without_bse = {
        code: {"price": 10, "quote_at": "2026-08-07T15:01:00", "time_quality": "upstream"}
        for code in expected if not code.startswith("92")
    }
    without_bse["999999"] = {
        "price": 10, "quote_at": "2026-08-07T15:01:00", "time_quality": "upstream",
    }

    assert universe._snapshot_has_enough_coverage(without_bse, expected, "missing-bse") is False
    health = get_snapshot_coverage_health()
    assert health["actual_count"] == 20
    assert health["unexpected_count"] == 1
    assert health["market_coverage"]["bse"]["ratio"] == 0.0

    complete = {
        code: {"price": 10, "quote_at": "2026-08-07T15:01:00", "time_quality": "upstream"}
        for code in expected
    }
    assert universe._snapshot_has_enough_coverage(complete, expected, "complete") is True


def test_snapshot_coverage_does_not_hide_nontradable_expected_codes(monkeypatch):
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse, get_snapshot_coverage_health

    monkeypatch.setattr(stock_universe, "_MIN_SNAPSHOT_ABSOLUTE", 1)
    monkeypatch.setattr(stock_universe, "_MIN_SNAPSHOT_HIGH_COVERAGE_ACCEPT", 9999)
    monkeypatch.setattr(stock_universe, "_MIN_SNAPSHOT_COVERAGE_RATIO", 0.97)
    universe = StockUniverse()
    expected = {f"600{i:03d}" for i in range(100)}
    snapshot = {
        code: {
            "price": 10,
            "volume": 1000,
            "tradability_status": "tradable",
            "quote_at": "2026-08-07T15:01:00",
            "time_quality": "upstream",
        }
        for code in expected
    }
    for code in ("600098", "600099"):
        snapshot[code]["volume"] = 0
        snapshot[code]["tradability_status"] = "suspended_or_inactive"
    snapshot["600097"]["volume"] = 0
    snapshot["600097"]["tradability_status"] = "invalid_or_delisted"

    assert universe._snapshot_has_enough_coverage(snapshot, expected, "suspended") is True
    health = get_snapshot_coverage_health()
    assert health["actual_count"] == 97
    assert health["expected_count"] == 100
    assert health["coverage_ratio"] == 0.97
    assert health["excluded_nontrading"] == 3
    assert health["excluded_from_expected"] == 0


def test_expected_snapshot_codes_add_independent_named_active_master(tmp_path, monkeypatch):
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(stock_universe, "_MIN_SNAPSHOT_ABSOLUTE", 1)
    stocks = [
        {"code": f"{600000 + index:06d}", "name": f"上市公司{index:04d}"}
        for index in range(1000)
    ]
    master = {
        f"{600000 + index:06d}": {
            "name": f"上市公司{index:04d}",
            "listing_source": "tushare_stock_basic",
        }
        for index in range(1001)
    }
    master["601001"] = {
        "name": "*ST排除项", "listing_source": "tushare_stock_basic",
    }
    (tmp_path / "stock_basic_20260815.json").write_text(
        json.dumps(master, ensure_ascii=False), encoding="utf-8",
    )

    universe = StockUniverse()
    expected = universe._current_expected_snapshot_codes(stocks)

    assert "601000" in expected
    assert "601001" not in expected
    assert universe._expected_master_health["status"] == "ok"
    assert universe._expected_master_health["scoped_active_count"] == 1001


def test_market_snapshot_skips_full_sina_without_upstream_time(tmp_path, monkeypatch):
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse, get_snapshot_coverage_health

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    universe = StockUniverse()
    stocks = [{"code": f"{i:06d}", "name": f"股票{i}"} for i in range(5000)]
    quote_at = datetime.now().isoformat(timespec="seconds")
    calls = []

    def tencent_with_time():
        calls.append("tencent")
        return {f"{i:06d}": {
            "name": f"股票{i}", "price": 10.0,
            "quote_at": quote_at, "time_quality": "upstream",
        } for i in range(4600)}

    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: stocks)
    monkeypatch.setattr(
        universe, "_snapshot_from_sina",
        lambda: (_ for _ in ()).throw(AssertionError("执行级快照不应调用新浪")),
    )
    monkeypatch.setattr(universe, "_snapshot_from_tencent", tencent_with_time)

    snapshot = universe.get_market_snapshot(use_cache=False)

    assert calls == ["tencent"]
    assert len(snapshot) == 4600
    assert all(row["time_quality"] == "upstream" for row in snapshot.values())
    attempts = get_snapshot_coverage_health()["source_attempts"]
    assert attempts[0]["source"] == "新浪财经"
    assert attempts[0]["status"] == "skipped"
    assert attempts[0]["reason"] == "display_only_no_upstream_timestamp"
    assert attempts[1]["source"] == "腾讯证券"
    assert attempts[1]["selected"] is True


def test_akshare_collector_fallback_does_not_emit_fake_market_values():
    from legacy.collectors.akshare_collector import AkshareCollector

    collector = AkshareCollector()

    assert collector._fallback("indices") == {}
    assert collector._fallback("margin") == {}
    assert collector._fallback("north_south") == {}
    assert collector._fallback("commodities") == {}
    assert collector._fallback("forex") == {}


def test_price_history_tries_sina_after_tencent(tmp_path, monkeypatch):
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    universe = StockUniverse()
    calls = []

    def fake_tencent(code, days):
        calls.append("tencent")
        return []

    def fake_sina(code, days):
        calls.append("sina")
        return [{
            "date": "2026-01-02",
            "open": 9.0,
            "close": 10.0,
            "high": 10.5,
            "low": 8.8,
            "volume": 900.0,
            "change_pct": 1.0,
        }]

    def fake_adata(code, days):
        raise AssertionError("新浪命中后不应继续调用 AData 兜底")

    monkeypatch.setattr(universe, "_history_from_tencent", fake_tencent)
    monkeypatch.setattr(universe, "_history_from_tushare", lambda code, days: [])
    monkeypatch.setattr(universe, "_history_from_adata", fake_adata)
    monkeypatch.setattr(universe, "_history_from_sina", fake_sina)

    history = universe.get_price_history("000001", days=90, use_cache=False)

    assert calls == ["tencent", "sina"]
    assert history[0]["close"] == 10.0


def test_deep_analysis_length_split_batch(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from analyzer.claude_analyzer import AIEmptyLengthError, ClaudeAnalyzer

    analyzer = ClaudeAnalyzer()
    analyzer.BATCH_DEEP_SIZE = 5
    calls = []

    def fake_call(prompt, **kwargs):
        calls.append((prompt, kwargs))
        assert kwargs.get("raise_on_length") is True
        assert kwargs.get("max_tokens") == analyzer.DEEP_MAX_TOKENS
        count = prompt.count("<news ")
        if count == 5:
            raise AIEmptyLengthError("truncated")
        return json.dumps([
            {
                "idx": i,
                "market_stance": "偏多",
                "facts": "事实",
                "inference": "推论",
                "core_logic": "逻辑",
                "operation": "关注",
                "risk": "风险",
            }
            for i in range(count)
        ], ensure_ascii=False)

    monkeypatch.setattr(analyzer, "_call_api", fake_call)
    news = [
        {"title": f"高价值新闻{i}", "content": "内容", "source": "test", "sector": "AI/科技", "score": 9.0}
        for i in range(5)
    ]

    results = analyzer._batch_deep_analyze(news, cache={})

    assert len(results) == 5
    assert len(calls) == 3  # 5条截断后拆成 2+3
    assert results[0]["market_stance"] == "偏多"


def test_save_snapshots_updates_existing_rows(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    db.query(StockSnapshot).delete()
    db.commit()
    d = date(2026, 5, 16)

    _save_snapshots(db, {
        "000001": {
            "name": "平安银行", "price": 10.0, "change_pct": 1.0,
            "volume": 100, "turnover": 2.0, "mkt_cap": 1000,
            "pe": 8.0, "pb": 0.8, "high_52w": 15.0, "low_52w": 8.0,
            "quote_at": "2026-05-16T14:59:00",
            "time_quality": "upstream",
        }
    }, target_date=d)
    _save_snapshots(db, {
        "000001": {
            "name": "平安银行", "price": 11.0, "change_pct": 2.0,
            "volume": 200, "turnover": 3.0, "mkt_cap": 1100,
            "pe": 9.0, "pb": 0.9, "high_52w": 16.0, "low_52w": 8.5,
            "quote_at": "2026-05-16T15:00:00",
            "time_quality": "upstream",
        }
    }, target_date=d)

    rows = db.query(StockSnapshot).filter_by(date=d, code="000001").all()
    assert len(rows) == 1
    assert rows[0].price == 11.0
    assert rows[0].turnover == 3.0
    assert rows[0].pe == 9.0


def test_save_snapshots_uses_atomic_upsert_for_mixed_batch_with_one_commit(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 17)
    db.query(StockSnapshot).filter(StockSnapshot.date == target_date).delete()
    db.commit()

    def quote(code, price):
        return {
            "name": f"测试{code}", "price": price,
            "quote_at": "2026-07-17T15:00:00", "time_quality": "upstream",
        }

    _save_snapshots(db, {"000001": quote("000001", 10.0)}, target_date=target_date)
    statements = []
    commits = []

    def count_snapshot_selects(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "select" in sql and "stock_snapshots" in sql:
            statements.append(statement)

    def count_commits(session):
        commits.append(session)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", count_snapshot_selects)
    event.listen(db, "after_commit", count_commits)
    try:
        _save_snapshots(db, {
            "000001": quote("000001", 11.0),
            # 65 rows exceed SQLite's per-statement bind chunk for this model.
            **{f"000{code:03d}": quote(f"000{code:03d}", float(code)) for code in range(2, 66)},
        }, target_date=target_date)
    finally:
        event.remove(engine, "before_cursor_execute", count_snapshot_selects)
        event.remove(db, "after_commit", count_commits)

    rows = db.query(StockSnapshot).filter(StockSnapshot.date == target_date).all()
    assert len(rows) == 65
    assert next(row for row in rows if row.code == "000001").price == 11.0
    assert statements == []
    assert len(commits) == 1


def test_save_snapshots_never_rewinds_a_newer_quote(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 17)
    _save_snapshots(db, {"OLD1": {
        "name": "新报价", "price": 11.0,
        "quote_at": "2026-07-17T15:00:00", "time_quality": "upstream",
    }}, target_date=target_date)
    row = db.query(StockSnapshot).filter_by(date=target_date, code="OLD1").one()
    original_id, original_created_at = row.id, row.created_at

    _save_snapshots(db, {"OLD1": {
        "name": "旧报价", "price": 9.0,
        "quote_at": "2026-07-17T14:59:00", "time_quality": "upstream",
    }}, target_date=target_date)

    row = db.query(StockSnapshot).filter_by(date=target_date, code="OLD1").one()
    assert (row.price, row.id, row.created_at) == (11.0, original_id, original_created_at)


def test_save_snapshots_repairs_legacy_row_without_quote_timestamp(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 17)
    row = StockSnapshot(
        date=target_date, code="NULL_TS", name="历史缺时记录", price=8.0,
        quote_at=None, is_final=False,
    )
    db.add(row)
    db.commit()
    original_id = row.id

    _save_snapshots(db, {"NULL_TS": {
        "name": "可信新行情", "price": 11.0,
        "quote_at": "2026-07-17T15:00:00", "time_quality": "upstream",
    }}, target_date=target_date)

    row = db.query(StockSnapshot).filter_by(date=target_date, code="NULL_TS").one()
    assert row.id == original_id
    assert row.name == "可信新行情"
    assert row.price == 11.0
    assert row.quote_at == datetime(2026, 7, 17, 15, 0)


def test_save_snapshots_never_downgrades_final_quote(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 17)
    _save_snapshots(db, {"FINAL1": {
        "name": "收盘价", "price": 11.0, "is_final": True,
        "quote_at": "2026-07-17T15:00:00", "time_quality": "upstream",
    }}, target_date=target_date)
    _save_snapshots(db, {"FINAL1": {
        "name": "盘中回写", "price": 12.0, "is_final": False,
        "quote_at": "2026-07-17T15:01:00", "time_quality": "upstream",
    }}, target_date=target_date)

    row = db.query(StockSnapshot).filter_by(date=target_date, code="FINAL1").one()
    assert row.price == 11.0
    assert row.is_final is True


def test_save_snapshots_sequential_sessions_cannot_roll_back_same_code(app_module):
    from app.database import SessionLocal
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 17)
    first, second = SessionLocal(), SessionLocal()
    try:
        _save_snapshots(first, {"RACE1": {
            "name": "较新", "price": 11.0,
            "quote_at": "2026-07-17T15:00:00", "time_quality": "upstream",
        }}, target_date=target_date)
        _save_snapshots(second, {"RACE1": {
            "name": "较旧", "price": 9.0,
            "quote_at": "2026-07-17T14:59:00", "time_quality": "upstream",
        }}, target_date=target_date)
        second.expire_all()
        row = second.query(StockSnapshot).filter_by(date=target_date, code="RACE1").one()
        assert row.price == 11.0
    finally:
        first.close()
        second.close()


def test_save_snapshots_preserves_intraday_cache_provenance(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    d = date(2026, 7, 16)
    db.query(StockSnapshot).filter_by(date=d, code="QUOTE1").delete()
    _save_snapshots(db, {"QUOTE1": {
        "name": "旧缓存", "price": 10, "volume": 100,
        "quote_at": "2026-07-16T13:00:00",
        "captured_at": "2026-07-16T13:00:05",
        "quote_source": "snapshot_file_cache",
        "time_quality": "upstream",
        "market_phase": "intraday",
        "is_final": False,
    }}, target_date=d)

    row = db.query(StockSnapshot).filter_by(date=d, code="QUOTE1").one()
    assert row.quote_at == datetime(2026, 7, 16, 13, 0)
    assert row.captured_at == datetime(2026, 7, 16, 13, 0, 5)
    assert row.is_final is False
    assert row.source == "snapshot_file_cache"


def test_save_snapshots_rejects_mismatched_quote_date_without_relabeling(app_module, db, caplog):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 16)
    db.query(StockSnapshot).filter_by(date=target_date, code="STALE1").delete()
    _save_snapshots(db, {"STALE1": {
        "name": "有效快照", "price": 10.0,
        "quote_at": "2026-07-16T14:30:00",
        "time_quality": "upstream",
    }}, target_date=target_date)

    _save_snapshots(db, {"STALE1": {
        "name": "陈旧上游", "price": 88.0,
        "quote_at": "2026-07-15T15:00:00",
        "quote_source": "stale_cache",
        "time_quality": "upstream",
    }}, target_date=target_date)

    row = db.query(StockSnapshot).filter_by(date=target_date, code="STALE1").one()
    assert row.price == 10.0
    assert row.quote_at == datetime(2026, 7, 16, 14, 30)
    assert "reject quote with mismatched market date" in caplog.text


def test_save_snapshots_rejects_missing_quote_timestamp_without_overwriting(app_module, db, caplog):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 16)
    db.query(StockSnapshot).filter_by(date=target_date, code="MISSING_TS").delete()
    _save_snapshots(db, {"MISSING_TS": {
        "name": "可靠快照", "price": 10.0,
        "quote_at": "2026-07-16T14:55:00",
        "time_quality": "upstream",
    }}, target_date=target_date)

    _save_snapshots(db, {"MISSING_TS": {
        "name": "无时间戳上游", "price": 88.0,
        "captured_at": "2026-07-16T15:01:00",
        "quote_source": "incomplete_provider",
    }}, target_date=target_date)

    row = db.query(StockSnapshot).filter_by(date=target_date, code="MISSING_TS").one()
    assert row.name == "可靠快照"
    assert row.price == 10.0
    assert row.quote_at == datetime(2026, 7, 16, 14, 55)
    assert "reject quote without trusted market timestamp" in caplog.text


def test_save_snapshots_rejects_unknown_time_quality(app_module, db, caplog):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_snapshots

    target_date = date(2026, 7, 16)
    db.query(StockSnapshot).filter_by(date=target_date, code="BADQUALITY").delete()
    _save_snapshots(db, {"BADQUALITY": {
        "name": "拼写错误质量",
        "price": 88.0,
        "quote_at": "2026-07-16T14:55:00",
        "time_quality": "upsteam",
    }}, target_date=target_date)

    assert db.query(StockSnapshot).filter_by(date=target_date, code="BADQUALITY").count() == 0
    assert "quality=upsteam" in caplog.text


def test_tencent_snapshot_parses_valuation_fields(monkeypatch):
    from legacy.collectors import stock_universe

    fields = [""] * 88
    fields[1], fields[2], fields[3] = "保利发展", "600048", "4.97"
    fields[6], fields[32], fields[38] = "100", "1.22", "1.27"
    fields[39], fields[41], fields[42] = "-326.41", "5.00", "4.87"
    fields[45], fields[46] = "594.93", "0.31"
    fields[30], fields[31] = "20260801145959", "1.22"

    class Response:
        text = f'v_sh600048="{"~".join(fields)}";'

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    universe = stock_universe.StockUniverse()
    monkeypatch.setattr(stock_universe, "no_proxy_session", lambda: Session())
    monkeypatch.setattr(stock_universe.time, "sleep", lambda *_: None)
    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: [{"code": "600048"}])

    row = universe._snapshot_from_tencent()["600048"]
    assert row["pe"] == -326.41
    assert row["pb"] == 0.31
    assert row["quote_at"] == "2026-08-01T14:59:59"
    assert row["time_quality"] == "upstream"


def test_tencent_snapshot_requests_bse_with_bj_prefix(monkeypatch):
    from legacy.collectors import stock_universe

    fields = [""] * 50
    fields[1], fields[2], fields[3] = "北交样本", "920002", "56.60"
    fields[6], fields[30], fields[32] = "100", "20260807153531", "0.91"
    requested = []

    class Response:
        text = f'v_bj920002="{"~".join(fields)}";'

    class Session:
        def get(self, url, **kwargs):
            requested.append(url)
            return Response()

    universe = stock_universe.StockUniverse()
    monkeypatch.setattr(stock_universe, "no_proxy_session", lambda: Session())
    monkeypatch.setattr(stock_universe.time, "sleep", lambda *_: None)
    monkeypatch.setattr(universe, "get_all_stocks", lambda use_cache=True: [{"code": "920002"}])

    row = universe._snapshot_from_tencent()["920002"]

    assert requested == ["https://qt.gtimg.cn/q=bj920002"]
    assert row["price"] == 56.6


def test_snapshot_industry_enrichment_uses_market_wide_map(monkeypatch):
    from legacy.collectors.stock_universe import StockUniverse

    universe = StockUniverse()
    monkeypatch.setattr(universe, "_load_industry_map", lambda: {"600048": "全国地产"})
    snapshot = universe._enrich_snapshot_industry({"600048": {"name": "保利发展"}})
    assert snapshot["600048"]["industry"] == "全国地产"


def test_factor_map_computes_local_technical_indicators(app_module, db):
    from app.models.factor import StockFactor
    from app.models.snapshot import StockSnapshot
    from app.services.factor_service import build_factor_map, factor_brief

    db.query(StockFactor).delete()
    db.query(StockSnapshot).delete()
    db.commit()

    start = date(2026, 4, 1)
    for i in range(45):
        close = 10 + i * 0.1
        db.add(StockSnapshot(
            date=start + timedelta(days=i),
            code="000001",
            name="平安银行",
            price=close,
            change_pct=1.0,
            volume=1000 + i * 10,
            turnover=2.0,
            mkt_cap=1000,
            pe=8.0,
            pb=0.8,
        ))
    db.commit()

    target = start + timedelta(days=44)
    factors = build_factor_map(
        db, ["000001"],
        snapshot={"000001": {
            "name": "平安银行", "price": 14.4, "change_pct": 1.0,
            "turnover": 2.0, "mkt_cap": 1000, "pe": 8.0, "pb": 0.8,
        }},
        target_date=target,
        allow_remote=False,
        force=True,
    )

    f = factors["000001"]
    assert f["rsi_14"] is not None
    assert f["macd_hist"] is not None
    assert f["technical_score"] > 50
    assert f["valuation_score"] > 50
    assert f["data_confidence"] < 80
    assert "技近" in factor_brief(f)
    assert "信" in factor_brief(f)
    assert f["kdj_k"] is None
    row = db.query(StockFactor).filter_by(date=target, code="000001").first()
    assert row is not None


def test_factor_brief_marks_missing_money_and_finance(app_module):
    from app.services.factor_service import factor_brief

    brief = factor_brief({
        "technical_score": 61,
        "money_flow_score": 50,
        "quality_score": 50,
        "composite_score": 55,
        "flags_json": '["money_flow_missing", "finance_missing"]',
    })

    assert "资缺" in brief
    assert "质缺" in brief
    assert "资50" not in brief
    assert "质50" not in brief


def test_factor_parses_adata_finance_fields(app_module):
    import pandas as pd
    from app.services.factor_service import _parse_finance_df

    parsed = _parse_finance_df(pd.DataFrame([
        {
            "report_date": "2025-12-31",
            "roe_wtd": 13.2,
            "gross_margin": 23.0,
            "total_rev_yoy_gr": 8.0,
            "net_profit_yoy_gr": 10.0,
            "asset_liab_ratio": 56.0,
        },
        {
            "report_date": "2026-03-31",
            "roe_wtd": 7.8,
            "gross_margin": 24.6,
            "total_rev_yoy_gr": 12.3,
            "net_profit_yoy_gr": 18.4,
            "asset_liab_ratio": 55.2,
        },
    ]))

    assert parsed == {
        "roe": 13.2,
        "roe_as_of": date(2025, 12, 31),
        "gross_margin": 24.6,
        "revenue_yoy": 12.3,
        "net_profit_yoy": 18.4,
        "debt_to_asset": 55.2,
        "finance_as_of": date(2026, 3, 31),
    }


def test_factor_adata_interim_roe_is_missing_without_annual_comparator(app_module):
    import pandas as pd
    from app.services.factor_service import _parse_finance_df

    parsed = _parse_finance_df(pd.DataFrame([{
        "report_date": "2026-03-31",
        "roe_wtd": 7.8,
        "gross_margin": 24.6,
    }]))

    assert parsed["roe"] is None
    assert parsed["roe_as_of"] is None
    assert parsed["finance_as_of"] == date(2026, 3, 31)


def test_factor_finance_invalid_date_stays_missing_and_blocks_remote_ranking(app_module, db):
    import pandas as pd
    from app.services.factor_service import build_factor_map, ranking_factor_map, _parse_finance_df

    finance = _parse_finance_df(pd.DataFrame([{
        "report_date": "invalid",
        "gross_margin": 24.6,
    }]))
    assert finance["finance_as_of"] is None

    code = "DATE001"
    local = build_factor_map(
        db, [code],
        snapshot={code: {"name": "日期测试", "price": 10, "pe": 10, "pb": 1}},
        target_date=date.today(), force=True, persist=False,
    )
    enriched = build_factor_map(
        db, [code],
        snapshot={code: {"name": "日期测试", "price": 10, "pe": 10, "pb": 1}},
        target_date=date.today(), force=True, persist=False,
        remote_enrichment={code: {
            "money": {
                "main_net_inflow": 1, "money_flow_as_of": date.today(),
                "money_source": "test",
            },
            "finance": finance,
        }},
    )
    ranking, meta = ranking_factor_map(local, enriched, [code])
    assert "finance_date_missing" in enriched[code]["flags_json"]
    assert ranking is local
    assert meta["ranking_mode"] == "local_uniform_fallback"


def test_factor_parses_sina_main_money_flow(app_module):
    from app.services.factor_service import _parse_sina_money_flow

    parsed = _parse_sina_money_flow([
        {"opendate": "2026-07-16", "r0_net": "1200", "r0_ratio": "0.02"},
        {"opendate": "2026-07-17", "r0_net": "-69447039", "r0_ratio": "-0.09747681"},
    ])

    assert parsed["main_net_inflow"] == -69447039.0
    assert parsed["main_net_inflow_pct"] == -9.7477
    assert parsed["money_flow_as_of"] == date(2026, 7, 17)


def test_factor_parses_lightweight_sina_finance_summary(app_module):
    from app.services.factor_service import _parse_sina_finance_summary

    payload = {
        "result": {"data": {"report_list": {
            "20260331": {"publish_date": "20260428", "data": [
                {"item_field": "SGPMARGIN", "item_value": "24.5"},
                {"item_field": "ASSLIABRT", "item_value": "55.2"},
                {"item_field": "BIZTOTINCO", "item_tongbi": "0.123"},
                {"item_field": "PARENETP", "item_tongbi": "-0.456"},
            ]},
            "20251231": {"publish_date": "20260418", "data": [
                {"item_field": "ROEWEIGHTED", "item_value": "12.8"},
            ]},
            "20261231": {"publish_date": "20270418", "data": [
                {"item_field": "ROEWEIGHTED", "item_value": "99"},
            ]},
        }}},
    }

    parsed = _parse_sina_finance_summary(payload, target_date=date(2026, 7, 24))

    assert parsed == {
        "roe": 12.8,
        "roe_as_of": date(2025, 12, 31),
        "gross_margin": 24.5,
        "revenue_yoy": 12.3,
        "net_profit_yoy": -45.6,
        "debt_to_asset": 55.2,
        "finance_as_of": date(2026, 3, 31),
        "finance_published_at": date(2026, 4, 28),
        "roe_published_at": date(2026, 4, 18),
    }

    assert _parse_sina_finance_summary(payload, target_date=date(2026, 1, 15)) == {}


def test_factor_summary_counts_live_and_cache_sources(app_module):
    from app.services.factor_service import _enrichment_summary

    complete = {"money_flow_as_of": "2026-07-14", "main_net_inflow": 0,
                "finance_as_of": "2026-03-31", "roe": 0}
    summary = _enrichment_summary({
        "LIVE": {**complete, "flags_json": "[]", "source": "sina_moneyflow,sina_finance_summary"},
        "CACHE": {**complete, "flags_json": "[]", "source": "money_cache,finance_cache"},
        "MISSING": {"flags_json": '["money_flow_missing", "finance_missing"]'},
    }, ["LIVE", "CACHE", "MISSING"])

    assert summary["money_flow_source_counts"] == {"sina_moneyflow": 1, "money_cache": 1}
    assert summary["finance_source_counts"] == {"sina_finance_summary": 1, "finance_cache": 1}


def test_remote_prefetch_concurrently_covers_independent_sina_sources(app_module, monkeypatch):
    from app.services import factor_service
    from app.utils.trading_dates import latest_trading_day_on_or_before

    target = latest_trading_day_on_or_before(date.today())
    calls = []

    def fake_pair(code, **kwargs):
        calls.append((code, kwargs["wanted"]))
        return {
            "money": {"money_flow_as_of": target, "money_source": "sina_moneyflow"},
            "finance": {"finance_as_of": date(2026, 3, 31), "finance_source": "sina_finance_summary"},
        }

    monkeypatch.setattr(factor_service, "_fetch_sina_remote_pair", fake_pair)
    codes = [f"C{i:03d}" for i in range(12)]
    result = factor_service.prefetch_remote_factor_data(
        codes,
        target_date=target,
        local_factor_map={code: {"flags_json": "[]"} for code in codes},
        budget_seconds=10,
        workers=4,
    )

    assert len(calls) == len(codes)
    assert all(result[code]["money"]["money_source"] == "sina_moneyflow" for code in codes)
    assert all(result[code]["finance"]["finance_source"] == "sina_finance_summary" for code in codes)


def test_concurrent_prefetch_does_not_cross_stock_circuit_on_out_of_order_failures(
    app_module, monkeypatch,
):
    from app.services import factor_service
    from app.utils.trading_dates import latest_trading_day_on_or_before

    target = latest_trading_day_on_or_before(date.today())
    codes = [f"P{i:03d}" for i in range(6)]

    monkeypatch.setattr(
        factor_service,
        "_fetch_sina_remote_pair",
        lambda code, **kwargs: {
            "money": {"money_flow_as_of": target, "money_source": "sina_moneyflow"},
            "finance": {},
        },
    )
    result = factor_service.prefetch_remote_factor_data(
        codes,
        target_date=target,
        local_factor_map={code: {"flags_json": "[]"} for code in codes},
        budget_seconds=10,
        failure_limit=2,
        workers=2,
    )

    assert all(result[code]["money"]["money_flow_as_of"] == target for code in codes)
    assert all(
        result[code]["remote_status"]["finance"] == "upstream_empty"
        for code in codes
    )
    assert all("remote_skip_sources" not in result[code] for code in codes)


def test_sina_market_prefix_and_bse_finance_limitation_are_explicit(app_module):
    from legacy.collectors.stock_universe import StockUniverse
    from app.services import factor_service
    from app.utils.trading_dates import latest_trading_day_on_or_before

    target = latest_trading_day_on_or_before(date.today())

    assert factor_service._sina_market_code("430047") == "bj430047"
    assert factor_service._sina_market_code("600048") == "sh600048"
    assert factor_service._sina_market_code("000001") == "sz000001"
    assert StockUniverse._tencent_market_prefix("430047") == "bj"
    assert StockUniverse._tencent_market_prefix("920002") == "bj"
    assert StockUniverse._tencent_market_prefix("600048") == "sh"
    assert StockUniverse._tencent_market_prefix("000001") == "sz"
    assert StockUniverse._is_supported_a_share_code("920002") is True
    assert StockUniverse._is_supported_a_share_code("600048") is True
    assert StockUniverse._is_supported_a_share_code("200002") is False
    assert StockUniverse._is_supported_a_share_code("900901") is False

    result = factor_service.prefetch_remote_factor_data(
        ["430047"],
        target_date=target,
        local_factor_map={"430047": {"flags_json": "[]"}},
        cached_remote={"430047": {
            "money": {
                "money_flow_as_of": target,
                "money_source": "sina_moneyflow",
            },
        }},
        budget_seconds=1,
        workers=2,
    )

    assert result["430047"]["remote_status"]["finance"] == "unsupported_market"
    assert "finance_unsupported_market" in result["430047"]["remote_skip_sources"]


def test_concurrent_prefetch_respects_batch_deadline(app_module, monkeypatch):
    from app.services import factor_service
    from app.utils.trading_dates import latest_trading_day_on_or_before

    target = latest_trading_day_on_or_before(date.today())

    def slow_pair(*args, **kwargs):
        time.sleep(0.2)
        return {}

    monkeypatch.setattr(factor_service, "_fetch_sina_remote_pair", slow_pair)
    started = time.monotonic()
    result = factor_service.prefetch_remote_factor_data(
        ["D001", "D002", "D003"],
        target_date=target,
        local_factor_map={code: {"flags_json": "[]"} for code in ("D001", "D002", "D003")},
        budget_seconds=0.03,
        workers=2,
    )

    assert time.monotonic() - started < 0.15
    assert all(row["remote_skip_reason"] == "remote_budget_exhausted" for row in result.values())


def test_factor_reuses_recent_quarterly_finance(app_module, db):
    from app.models.factor import StockFactor
    from app.services.factor_service import _recent_finance_from_db

    db.query(StockFactor).filter(StockFactor.code == "FIN001").delete()
    db.add(StockFactor(
        date=date(2026, 7, 14), code="FIN001", finance_as_of=date(2026, 3, 31),
        roe=8.2, gross_margin=31.0, revenue_yoy=12.0, net_profit_yoy=18.0,
        debt_to_asset=42.0, source="ohlc_local,adata",
    ))
    db.commit()

    recent = _recent_finance_from_db(db, "FIN001", date(2026, 7, 15))

    assert recent["finance_as_of"] == date(2026, 3, 31)
    assert recent["finance_source"] == "finance_cache"
    assert recent["net_profit_yoy"] == 18.0

    # 报告期数据不是日频数据，最多复用七天但必须保留 cache 来源标识。
    assert _recent_finance_from_db(db, "FIN001", date(2026, 7, 21))["finance_source"] == "finance_cache"
    assert _recent_finance_from_db(db, "FIN001", date(2026, 7, 22)) == {}

    db.add(StockFactor(
        date=date(2026, 6, 10), code="FIN002", finance_as_of=date(2026, 3, 31),
        roe=9.1, gross_margin=30.0, revenue_yoy=10.0, net_profit_yoy=16.0,
        debt_to_asset=40.0, source="ohlc_local,adata",
    ))
    db.commit()
    # 非披露密集期保留最长 7 天复用窗口，但第 8 天必须重新补齐。
    assert _recent_finance_from_db(db, "FIN002", date(2026, 6, 17))["finance_as_of"] == date(2026, 3, 31)
    assert _recent_finance_from_db(db, "FIN002", date(2026, 6, 18)) == {}


def test_factor_enrichment_summary_splits_money_and_finance_missing_reasons(app_module):
    from app.services.factor_service import _enrichment_summary

    complete = {"money_flow_as_of": "2026-07-14", "main_net_inflow": 0,
                "finance_as_of": "2026-03-31", "roe": 0}
    summary = _enrichment_summary({
        "FULL": {**complete, "flags_json": "[]"},
        "MONEY": {**complete, "flags_json": '["money_flow_missing", "money_circuit_open"]'},
        "FINANCE": {**complete, "flags_json": '["finance_missing", "remote_budget_exhausted"]'},
        "EMPTY": {**complete, "flags_json": '["money_flow_missing", "finance_missing", "money_upstream_empty", "finance_upstream_empty"]'},
        "FINANCE_DATE": {**complete, "flags_json": '["finance_date_missing"]'},
    }, ["FULL", "MONEY", "FINANCE", "EMPTY", "FINANCE_DATE"])

    assert summary["money_flow_complete_count"] == 3
    assert summary["money_flow_missing_reasons"] == {
        "circuit_open": 1,
        "upstream_empty": 1,
    }
    assert summary["finance_complete_count"] == 2
    assert summary["finance_missing_reasons"] == {
        "budget_exhausted": 1,
        "upstream_empty": 1,
        "date_missing": 1,
    }
    assert summary["money_flow_source_counts"] == {}
    assert summary["finance_source_counts"] == {}


def test_factor_summary_keeps_per_source_remote_missing_reason(app_module, db):
    from app.services.factor_service import _enrichment_summary, build_factor_map

    code = "SPLIT001"
    factors = build_factor_map(
        db,
        [code],
        snapshot={code: {"name": "分项原因", "price": 10.0, "pe": 10.0, "pb": 1.0}},
        target_date=date(2026, 7, 20),
        force=True,
        persist=False,
        remote_enrichment={code: {
            "money": {},
            "finance": {},
            "remote_skip_reason": "remote_budget_exhausted",
            "remote_status": {
                "money": "upstream_empty",
                "finance": "budget_exhausted",
            },
        }},
    )

    flags = factors[code]["flags_json"]
    assert "money_upstream_empty" in flags
    assert "finance_budget_exhausted" in flags
    summary = _enrichment_summary(factors, [code])
    assert summary["money_flow_missing_reasons"] == {"upstream_empty": 1}
    assert summary["finance_missing_reasons"] == {"budget_exhausted": 1}


def test_factor_rejects_stale_sina_money_flow(app_module):
    from app.services.factor_service import _parse_sina_money_flow

    parsed = _parse_sina_money_flow([
        {"opendate": "2026-07-16", "r0_net": "1200", "r0_ratio": "0.02"},
    ], target_date=date(2026, 7, 17))

    assert parsed == {}


def test_factor_ranking_uses_uniform_local_map_on_partial_remote(app_module):
    from app.services.factor_service import ranking_factor_map

    local = {
        "000001": {
            "composite_score": 51, "money_flow_score": 49,
            "quality_score": 48, "data_confidence": 55, "flags_json": "[]",
        },
        "000002": {"composite_score": 52, "flags_json": "[]"},
    }
    enriched = {
        "000001": {
            "composite_score": 90, "money_flow_score": 99,
            "quality_score": 98, "data_confidence": 100, "flags_json": "[]",
        },
        "000002": {"composite_score": 40, "flags_json": '["finance_missing"]'},
    }

    ranking, meta = ranking_factor_map(local, enriched, ["000001", "000002"])

    assert ranking is local
    assert ranking["000001"]["composite_score"] == 51
    assert ranking["000001"]["money_flow_score"] == 49
    assert ranking["000001"]["quality_score"] == 48
    assert ranking["000001"]["data_confidence"] == 55
    assert "ranking_remote_evidence" not in ranking["000001"]
    assert ranking["000002"]["composite_score"] == 52
    assert meta == {
        "ranking_mode": "local_uniform_fallback",
        "remote_complete_count": 1,
        "remote_expected_count": 2,
        "remote_tiebreak_max_points": 0.0,
    }


def test_local_factor_map_strips_but_persistence_preserves_valid_same_day_remote_cache(app_module, db):
    from app.models.factor import StockFactor
    from app.services import factor_service
    from app.services.factor_service import build_factor_map

    code = "CLR001"
    target = date(2026, 7, 17)
    db.query(StockFactor).filter(StockFactor.code == code).delete()
    db.add(StockFactor(
        date=target, code=code, name="旧远程因子", price=10.0,
        main_net_inflow=1234.0, main_net_inflow_pct=8.0, roe=15.0,
        gross_margin=30.0, revenue_yoy=20.0, net_profit_yoy=20.0,
        debt_to_asset=40.0, source="ohlc_local,sina_moneyflow,adata",
        money_flow_as_of=target, finance_as_of=date(2026, 3, 31),
        roe_as_of=date(2025, 12, 31),
        flags_json="[]", data_quality="full",
    ))
    db.commit()
    snapshot = {code: {
        "name": "旧远程因子", "price": 10.0, "change_pct": 0.0,
        "turnover": 1.0, "mkt_cap": 100, "pe": 10, "pb": 1,
    }}

    local = build_factor_map(
        db, [code], snapshot=snapshot, target_date=target,
        force=True, persist=False,
    )[code]
    assert local["main_net_inflow"] is None
    assert local["roe"] is None
    assert "money_flow_missing" in local["flags_json"]
    assert "finance_missing" in local["flags_json"]

    cached = factor_service._remote_factor_cache_map(db, [code], target)
    assert cached[code]["money"]["money_flow_as_of"] == target
    assert cached[code]["finance"]["finance_as_of"] == date(2026, 3, 31)

    build_factor_map(
        db, [code], snapshot=snapshot, target_date=target, force=True,
        remote_enrichment={code: {"money": {}, "finance": {}}},
    )
    db.commit()
    row = db.query(StockFactor).filter_by(date=target, code=code).one()
    assert row.main_net_inflow == 1234.0
    assert row.main_net_inflow_pct == 8.0
    assert row.roe == 15.0
    assert row.roe_as_of == date(2025, 12, 31)
    assert row.finance_as_of == date(2026, 3, 31)
    assert "sina_moneyflow" in row.source
    assert "finance_cache" in row.source
    assert "money_flow_missing" not in row.flags_json
    assert "finance_missing" not in row.flags_json


def test_remote_prefetch_budget_marks_remaining_candidates_missing(app_module, monkeypatch):
    from app.services import factor_service
    from app.utils.trading_dates import latest_trading_day_on_or_before

    monkeypatch.setattr(
        factor_service, "_fetch_money_flow",
        lambda code, target_date, **kwargs: {
            "main_net_inflow": 1, "money_flow_as_of": target_date,
            "money_source": "test",
        },
    )
    monkeypatch.setattr(
        factor_service, "_fetch_finance_quality",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("budget should stop finance")),
    )

    result = factor_service.prefetch_remote_factor_data(
        ["B001", "B002"],
        target_date=latest_trading_day_on_or_before(date.today()),
        local_factor_map={"B001": {"flags_json": "[]"}, "B002": {"flags_json": "[]"}},
        budget_seconds=0,
        failure_limit=5,
        workers=1,
        clock=lambda: 0.,
    )

    assert not result["B001"].get("money")
    assert result["B001"]["remote_skip_reason"] == "remote_budget_exhausted"
    assert result["B002"]["remote_skip_reason"] == "remote_budget_exhausted"
    assert not result["B002"].get("money")


def test_remote_prefetch_circuits_each_source_independently(app_module, monkeypatch):
    from app.services import factor_service
    from app.utils.trading_dates import latest_trading_day_on_or_before

    calls = []
    monkeypatch.setattr(
        factor_service, "_fetch_money_flow",
        lambda code, target_date, **kwargs: calls.append((code, "money")) or factor_service._SourceResult({}, {'status': 'provider_failure'}),
    )
    monkeypatch.setattr(
        factor_service, "_fetch_sina_finance_quality",
        lambda code, **kwargs: calls.append((code, "finance")) or factor_service._SourceResult({}, {'status': 'provider_failure'}),
    )

    result = factor_service.prefetch_remote_factor_data(
        ["F001", "F002", "F003"],
        target_date=latest_trading_day_on_or_before(date.today()),
        local_factor_map={code: {"flags_json": "[]"} for code in ("F001", "F002", "F003")},
        budget_seconds=100,
        failure_limit=2,
        workers=1,
        clock=lambda: 0.0,
    )

    assert calls == [
        ("F001", "money"), ("F001", "finance"),
        ("F002", "money"), ("F002", "finance"),
    ]
    assert "money_circuit_open" in result["F003"]["remote_skip_sources"]
    assert "finance_circuit_open" in result["F003"]["remote_skip_sources"]


def test_remote_prefetch_keeps_money_running_after_finance_circuit(app_module, monkeypatch):
    from app.services import factor_service
    from app.utils.trading_dates import latest_trading_day_on_or_before

    calls = []
    target = latest_trading_day_on_or_before(date.today())
    monkeypatch.setattr(
        factor_service, "_fetch_money_flow",
        lambda code, target_date, **kwargs: calls.append((code, "money")) or {
            "main_net_inflow": 1.0,
            "money_flow_as_of": target_date,
            "money_source": "test",
        },
    )
    monkeypatch.setattr(
        factor_service, "_fetch_sina_finance_quality",
        lambda code, **kwargs: calls.append((code, "finance")) or factor_service._SourceResult({}, {'status': 'provider_failure'}),
    )
    codes = [f"S{i:03d}" for i in range(6)]

    result = factor_service.prefetch_remote_factor_data(
        codes,
        target_date=target,
        local_factor_map={code: {"flags_json": "[]"} for code in codes},
        budget_seconds=100,
        failure_limit=2,
        workers=1,
        clock=lambda: 0.0,
    )

    assert [row for row in calls if row[1] == "money"] == [(code, "money") for code in codes]
    assert [row for row in calls if row[1] == "finance"] == [
        ("S000", "finance"), ("S001", "finance"),
    ]
    assert result["S005"]["money"]["money_flow_as_of"] == target
    assert "finance_circuit_open" in result["S005"]["remote_skip_sources"]


def test_finance_deadline_does_not_start_abstract_after_indicator_uses_budget(app_module, monkeypatch):
    import sys
    import types

    from app.services import factor_service
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from utils import no_proxy_http

    calls = []
    fake_akshare = types.SimpleNamespace(
        stock_financial_analysis_indicator=lambda **kwargs: calls.append("indicator") or None,
        stock_financial_abstract=lambda **kwargs: calls.append("abstract") or None,
    )
    monkeypatch.setitem(sys.modules, "akshare", fake_akshare)
    monkeypatch.setattr(no_proxy_http, "no_proxy_call", lambda fn, *args, **kwargs: fn(*args, **kwargs))
    ticks = iter([0.0, 0.0, 11.0])

    parsed = factor_service._fetch_finance_quality(
        "000001", timeout_seconds=10, deadline=10,
        clock=lambda: next(ticks), allow_adata=False,
    )

    assert parsed == {}
    assert calls == ["indicator"]


def test_remote_prefetch_reuses_exact_historical_db_cache(app_module, db, monkeypatch):
    from app.models.factor import StockFactor
    from app.services import factor_service

    code = "HIST01"
    target = date(2020, 1, 2)
    db.query(StockFactor).filter(StockFactor.code == code).delete()
    db.add(StockFactor(
        date=target, code=code,
        main_net_inflow=100.0, main_net_inflow_pct=2.0, money_flow_as_of=target,
        roe=12.0, roe_as_of=date(2019, 12, 31), gross_margin=20.0,
        finance_as_of=date(2019, 12, 31), source="sina_moneyflow,akshare_indicator",
    ))
    db.commit()
    cached = factor_service._remote_factor_cache_map(db, [code], target)
    monkeypatch.setattr(factor_service, "_fetch_money_flow", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must reuse cache")))
    monkeypatch.setattr(factor_service, "_fetch_finance_quality", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must reuse cache")))

    result = factor_service.prefetch_remote_factor_data(
        [code], target_date=target, local_factor_map={code: {"flags_json": "[]"}},
        cached_remote=cached, budget_seconds=1,
    )

    assert result[code]["money"]["money_flow_as_of"] == target
    assert result[code]["finance"]["finance_as_of"] == date(2019, 12, 31)


def test_remote_factor_cache_rejects_db_money_from_another_date(app_module, db):
    from app.models.factor import StockFactor
    from app.services.factor_service import _remote_factor_cache_map

    code = "OLDMON"
    target = date(2026, 7, 16)
    db.query(StockFactor).filter(StockFactor.code == code).delete()
    db.add(StockFactor(
        date=target, code=code, main_net_inflow=100.0, main_net_inflow_pct=2.0,
        money_flow_as_of=target - timedelta(days=1), source="sina_moneyflow",
    ))
    db.commit()

    assert "money" not in _remote_factor_cache_map(db, [code], target).get(code, {})


def test_build_factor_map_rejects_implicit_remote_mode(app_module, db):
    import pytest
    from app.services.factor_service import build_factor_map

    with pytest.raises(ValueError, match="build_enriched_factor_map"):
        build_factor_map(db, ["000001"], allow_remote=True)


def test_adata_requires_explicit_enable(app_module, monkeypatch):
    from app.services import factor_service
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import config as legacy_config
    monkeypatch.setattr(legacy_config, "ADATA_ENABLED", False, raising=False)
    assert factor_service._adata_enabled() is False
    monkeypatch.setattr(legacy_config, "ADATA_ENABLED", True, raising=False)
    assert factor_service._adata_enabled() is True


def test_enriched_factor_prefetch_does_not_write_while_external_session_holds_lock(
    app_module, db, monkeypatch,
):
    import pytest
    from sqlalchemy import event
    from app.database import engine
    from app.models.config import SystemConfig
    from app.services import factor_service

    class StopAfterNetwork(Exception):
        pass

    lock_row = SystemConfig(
        key="test.factor.write_lock", value="true", category="test", description="write lock probe",
    )
    db.add(lock_row)
    db.flush()  # 保持 SQLite 外部写锁，模拟主流程已有 flush 未提交。
    network_started = False
    writes_before_network = []

    def observe_sql(conn, cursor, statement, parameters, context, executemany):
        if not network_started and statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes_before_network.append(statement)

    def stop_at_network(*args, **kwargs):
        nonlocal network_started
        network_started = True
        raise StopAfterNetwork()

    event.listen(engine, "before_cursor_execute", observe_sql)
    monkeypatch.setattr(factor_service, "prefetch_remote_factor_data", stop_at_network)
    try:
        with pytest.raises(StopAfterNetwork):
            factor_service.build_enriched_factor_map(
                ["SAFE001"],
                snapshot={"SAFE001": {
                    "name": "隔离测试", "price": 10.0, "change_pct": 0.0,
                    "turnover": 1.0, "mkt_cap": 100, "pe": 10, "pb": 1,
                }},
                target_date=date.today(),
            )
    finally:
        event.remove(engine, "before_cursor_execute", observe_sql)
        db.rollback()

    assert network_started is True
    assert writes_before_network == []


def test_existing_sparse_factor_confidence_is_corrected_on_read(app_module, db):
    from app.models.factor import StockFactor
    from app.services.factor_service import build_factor_map, factor_brief

    db.query(StockFactor).filter(StockFactor.code == "CONF01").delete()
    target = date(2026, 6, 18)
    db.add(StockFactor(
        date=target,
        code="CONF01",
        name="旧因子",
        price=10.0,
        technical_score=60,
        money_flow_score=50,
        quality_score=50,
        composite_score=55,
        data_quality="sparse",
        data_confidence=100,
        flags_json='["money_flow_missing", "finance_missing", "valuation_partial"]',
    ))
    db.commit()

    factors = build_factor_map(db, ["CONF01"], target_date=target, allow_remote=False)
    factor = factors["CONF01"]

    assert factor["data_confidence"] == 60.0
    assert "信60" in factor_brief(factor)


def test_scoring_weights_compute_backend_score(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    import config as legacy_config
    from analyzer.claude_analyzer import ClaudeAnalyzer

    monkeypatch.setattr(legacy_config, "SCORE_WEIGHTS", {
        "market_impact": 1.0,
        "certainty": 0.0,
        "timeliness": 0.0,
        "actionability": 0.0,
        "scarcity": 0.0,
    }, raising=False)
    analyzer = ClaudeAnalyzer()

    normalized = analyzer._normalize_scoring_item({
        "score": 1,
        "score_factors": {
            "market_impact": 10,
            "certainty": 1,
            "timeliness": 1,
            "actionability": 1,
            "scarcity": 1,
        },
        "sector": "AI/科技",
        "sentiment": "利好",
        "brief": "高影响事件",
    }, {"title": "fallback"}, 5)

    assert normalized["score"] == 10
    assert normalized["score_factors"]["market_impact"] == 10


def test_compact_scoring_schema_is_supported(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    import config as legacy_config
    from analyzer.claude_analyzer import ClaudeAnalyzer

    monkeypatch.setattr(legacy_config, "SCORE_WEIGHTS", {
        "market_impact": 0.5,
        "certainty": 0.5,
        "timeliness": 0.0,
        "actionability": 0.0,
        "scarcity": 0.0,
    }, raising=False)
    analyzer = ClaudeAnalyzer()

    normalized = analyzer._normalize_scoring_item({
        "i": 2,
        "f": [8, 6, 10, 1, 1],
        "s": "AI/科技",
        "e": "利好",
        "b": "订单超预期",
        "d": "关注算力链",
    }, {"title": "fallback"}, 5)

    assert normalized["score"] == 7
    assert normalized["sector"] == "AI/科技"
    assert normalized["sentiment"] == "利好"
    assert normalized["score_factors"]["certainty"] == 6


def test_scoring_length_empty_splits_batch(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from analyzer.claude_analyzer import AIEmptyLengthError, ClaudeAnalyzer

    analyzer = ClaudeAnalyzer()
    calls = []

    def fake_call(prompt, **kwargs):
        calls.append(prompt)
        if "共4条" in prompt:
            raise AIEmptyLengthError("too much reasoning")
        return '[{"i":0,"f":[9,9,9,9,9],"s":"AI/科技","e":"利好","b":"高价值","d":"关注龙头"}]'

    monkeypatch.setattr(analyzer, "_call_api", fake_call)
    news = [{"title": f"新闻{i}", "content": "", "source": "test", "pub_time": "2026-05-16 09:00"} for i in range(4)]

    results = analyzer._score_news_subset(news, "test")

    assert len(results) == 4
    assert len(calls) == 3  # 4条失败后拆成 2+2
    assert results[0]["score"] >= 8
    assert results[2]["score"] >= 8


def test_scoring_length_truncated_splits_before_json_fallback(app_module, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from analyzer.claude_analyzer import AIEmptyLengthError, ClaudeAnalyzer

    analyzer = ClaudeAnalyzer()
    calls = []

    def fake_call(prompt, **kwargs):
        calls.append(kwargs)
        assert kwargs.get("raise_on_length") is True
        if "共4条" in prompt:
            raise AIEmptyLengthError("truncated json")
        return '[{"i":0,"f":[9,9,9,9,9],"s":"AI/科技","e":"利好","b":"高价值","d":"关注龙头"}]'

    monkeypatch.setattr(analyzer, "_call_api", fake_call)
    news = [{"title": f"新闻{i}", "content": "", "source": "test", "pub_time": "2026-05-16 09:00"} for i in range(4)]

    results = analyzer._score_news_subset(news, "test")

    assert len(results) == 4
    assert len(calls) == 3
    assert results[0]["score"] >= 8
    assert results[2]["score"] >= 8


def test_call_api_can_raise_on_non_empty_length_output(app_module, monkeypatch):
    from types import SimpleNamespace

    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    import utils.ai_usage as ai_usage
    from analyzer.claude_analyzer import AIEmptyLengthError, ClaudeAnalyzer

    monkeypatch.setattr(ai_usage, "ensure_budget_available", lambda *args, **kwargs: None)
    monkeypatch.setattr(ai_usage, "record_usage", lambda *args, **kwargs: None)

    analyzer = ClaudeAnalyzer()
    analyzer.request_interval = 0
    analyzer.retry_max = 0
    analyzer._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kwargs: SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content='[{"i":0'),
                            finish_reason="length",
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=10,
                        completion_tokens=4000,
                        total_tokens=4010,
                    ),
                )
            )
        )
    )

    try:
        analyzer._call_api("prompt", system="system", max_tokens=4000, raise_on_length=True)
    except AIEmptyLengthError:
        pass
    else:
        raise AssertionError("finish_reason=length should trigger split/retry signal")


def test_candidate_filter_keeps_risky_valuation_as_auditable_penalty(app_module):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.stock_recommender import StockRecommender

    rec = StockRecommender()
    snapshot = {
        "000001": {"name": "零估值", "price": 10, "mkt_cap": 100, "pe": 0, "pb": 0},
        "000002": {"name": "单缺失", "price": 10, "mkt_cap": 90, "pe": 0, "pb": 1.5},
        "000003": {"name": "高PE", "price": 10, "mkt_cap": 80, "pe": 120, "pb": 1.2},
    }

    details = rec.select_candidate_details(snapshot, [{"title": "高PE签订重大订单", "brief": ""}])
    by_code = {item["code"]: item for item in details}

    assert set(by_code) == {"000001", "000002", "000003"}
    assert "pe_missing" in by_code["000001"]["valuation_flags"]
    assert "pb_missing" in by_code["000001"]["valuation_flags"]
    assert "high_pe" in by_code["000003"]["valuation_flags"]


def test_candidate_ranking_prioritizes_direct_news_and_forced_codes(app_module):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.stock_recommender import StockRecommender

    rec = StockRecommender()
    snapshot = {
        "000001": {"name": "普通大盘", "price": 10, "mkt_cap": 2000, "pe": 10, "pb": 1},
        "000002": {"name": "订单科技", "price": 10, "mkt_cap": 80, "pe": 120, "pb": 9},
        "000003": {"name": "当前持仓", "price": 10, "mkt_cap": 10, "pe": 0, "pb": 0},
    }
    details = rec.select_candidate_details(
        snapshot,
        [{"title": "订单科技签订重大订单", "brief": "业绩可验证", "score": 9.2}],
        forced_codes=["000003"],
    )

    assert details[0]["code"] == "000003"
    assert details[1]["code"] == "000002"
    assert details[1]["mkt_cap_yi"] < details[2]["mkt_cap_yi"]


def test_nontradable_snapshot_rows_are_visible_but_not_new_candidates(app_module):
    from legacy.collectors.stock_universe import StockUniverse
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from tracker.stock_recommender import StockRecommender

    snapshot = StockUniverse._annotate_tradability({
        "000001": {"name": "正常股票", "price": 10, "volume": 1000, "mkt_cap": 100},
        "000002": {"name": "暂停交易", "price": 8, "volume": 0, "turnover": 0, "mkt_cap": 100},
        "000003": {"name": "无效测试", "price": 6, "volume": 0, "turnover": 0, "mkt_cap": 100},
    })

    assert snapshot["000002"]["tradability_status"] == "suspended_or_inactive"
    assert snapshot["000003"]["tradability_status"] == "invalid_or_delisted"
    normal = StockRecommender().select_candidate_details(snapshot, [])
    forced = StockRecommender().select_candidate_details(snapshot, [], forced_codes=["000002"])

    assert {item["code"] for item in normal} == {"000001"}
    assert {item["code"] for item in forced} == {"000001"}


def test_candidate_pool_preserves_size_diversity_and_global_rank_order(app_module):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.stock_recommender import StockRecommender

    rec = StockRecommender()
    snapshot = {}
    for idx, cap in enumerate(([50] * 60) + ([200] * 60) + ([1000] * 60)):
        snapshot[f"{idx:06d}"] = {
            "name": f"候选{idx}",
            "price": 10,
            "change_pct": (idx % 5) * 0.5,
            "turnover": 2,
            "mkt_cap": cap,
            "pe": 20,
            "pb": 2,
        }

    details = rec.select_candidate_details(snapshot, [])
    bucket_counts = {
        bucket: sum(1 for item in details if item["size_bucket"] == bucket)
        for bucket in ("small", "mid", "large")
    }

    assert len(details) == rec.MAX_STOCKS_IN_PROMPT
    assert all(count >= 20 for count in bucket_counts.values())
    assert [item["score"] for item in details] == sorted(
        (item["score"] for item in details), reverse=True
    )


def test_ai_usage_budget_and_record(tmp_path, monkeypatch):
    from legacy.utils import ai_usage

    monkeypatch.setattr(ai_usage, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AI_DAILY_TOKEN_BUDGET", "100")

    ai_usage.record_usage(
        source="test", stage="scoring", model="m", prompt_chars=20, max_tokens=10,
        prompt_tokens=10, completion_tokens=5, total_tokens=15,
    )
    assert ai_usage.used_today() == 15
    ai_usage.ensure_budget_available(80, source="ok")

    try:
        ai_usage.ensure_budget_available(90, source="boom")
    except RuntimeError as e:
        assert "AI_DAILY_TOKEN_BUDGET exceeded" in str(e)
    else:
        raise AssertionError("budget guard should raise")

    data = json.loads((tmp_path / f"ai_usage_{time.strftime('%Y%m%d')}.json").read_text())
    assert data["calls"][0]["source"] == "test"
    assert data["calls"][0]["stage"] == "scoring"


def test_stock_analysis_history_context_is_compact(app_module, db):
    from app.models.stock_analysis import StockAnalysis
    from app.services.stock_analysis_service import StockAnalysisService

    code = "999999"
    db.query(StockAnalysis).filter(StockAnalysis.code == code).delete()
    db.add(StockAnalysis(
        code=code,
        name="测试股份",
        analysis_date=date.today() - timedelta(days=1),
        request_context="",
        ai_result=json.dumps({
            "recommendation": "持有",
            "confidence": "中",
            "target_price": 12.5,
            "stop_loss": 9.2,
            "core_logic": "订单修复但估值仍需观察" * 5,
            "catalysts": ["订单落地", "行业景气回升", "第三条不会进入"],
        }, ensure_ascii=False),
        related_news="[]",
        snapshot_data=json.dumps({"price": 10.0}, ensure_ascii=False),
    ))
    db.commit()

    text = StockAnalysisService()._build_history_context(db, code, 11.0)

    assert "价格10.00->11.00(+10.0%)" in text
    assert "建议:持有/中" in text
    assert "催化:订单落地、行业景气回升" in text


@pytest.mark.parametrize("leftover", ["running", "starting", "stopping", "failed", "partial", "coverage_unknown"])
def test_daily_kline_restart_first_loop_respects_cooldown(app_module, monkeypatch, tmp_path, leftover):
    from app.services import daily_kline_sync as sync
    from types import SimpleNamespace
    import threading
    now = datetime(2026, 11, 13, 15, 44)
    monkeypatch.setattr(sync, "_KLINE_SYNC_STATE_FILE", str(tmp_path / "sync.json"))
    monkeypatch.setattr(sync, "_state", dict(sync._STATE_DEFAULTS, status=leftover,
        target_date="2026-11-13", last_attempt_at="2026-11-13T15:43:32", last_error="preserve"))
    monkeypatch.setattr(sync, "_thread", None)
    event = threading.Event()
    monkeypatch.setattr(sync, "_stop_event", event)
    monkeypatch.setattr(event, "wait", lambda seconds: event.set())
    monkeypatch.setattr(sync, "local_now", lambda: now)
    monkeypatch.setattr(sync, "_expected_target_date", lambda: now.date())
    monkeypatch.setattr(sync.threading, "Thread", lambda **kw: SimpleNamespace(start=kw["target"]))
    monkeypatch.setattr(sync, "run_daily_kline_sync_once", lambda **kw: pytest.fail("cooldown bypass"))
    sync.start_daily_kline_sync()
    assert sync.get_daily_kline_sync_status()["last_error"] == "preserve"


@pytest.mark.parametrize("message", ["抱歉，频率超限", "daily限制50次/分钟"])
def test_daily_kline_rate_limit_skips_backfill(app_module, monkeypatch, tmp_path, message):
    from app.services import daily_kline_sync as sync
    from types import SimpleNamespace
    target = date(2026, 11, 13)
    monkeypatch.setattr(sync, "_KLINE_SYNC_STATE_FILE", str(tmp_path / "sync.json"))
    monkeypatch.setattr(sync, "_state", dict(sync._STATE_DEFAULTS))
    monkeypatch.setattr(sync, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(sync, "_expected_target_date", lambda: target)
    monkeypatch.setattr(sync, "_after_run_time", lambda *a: True)
    monkeypatch.setattr(sync, "local_now_iso", lambda: "2026-11-13T15:43:32")
    monkeypatch.setattr(sync, "_coverage", lambda *a: dict(target_date=target,
        latest_kline_date=None, latest_snapshot_date=None, total=0, covered=0,
        missing=None, coverage_known=False, stale=True))
    monkeypatch.setattr(sync, "_fetch_tushare_daily", lambda *a: (_ for _ in ()).throw(RuntimeError(message)))
    monkeypatch.setattr(sync, "ensure_local_klines_for_scan", lambda *a, **k: pytest.fail("rate-limit backfill"))
    result = sync.run_daily_kline_sync_once()
    assert result["status"] == "failed"
    assert result["last_attempt_at"] == "2026-11-13T15:43:32"
    import json
    assert json.loads((tmp_path / "sync.json").read_text(encoding="utf-8"))["status"] == "failed"
