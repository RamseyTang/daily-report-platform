from datetime import date, timedelta
import json
import os
import time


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


def test_low_value_prefilter_filters_routine_announcements():
    from legacy.collectors.news_collector import _is_low_value

    assert _is_low_value({"title": "某公司2025年年度股东大会法律意见书"})
    assert _is_low_value({"title": "某公司2024年年度权益分派实施公告"})
    assert _is_low_value({"title": "某公司关于募集资金年度存放与使用情况的专项报告"})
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
    monkeypatch.setattr(collector, "_collect_announcements_today", lambda: [
        {"title": "公告1", "url": "https://example.com/ann1", "source": "巨潮公告"},
    ])

    rows = collector.collect_news()

    assert [r["title"] for r in rows] == ["快讯1", "公告1"]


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

    assert pages_seen == [1, 2]
    assert len(rows) == 1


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


def test_price_history_tries_adata_after_tencent(tmp_path, monkeypatch):
    from legacy.collectors import stock_universe
    from legacy.collectors.stock_universe import StockUniverse

    monkeypatch.setattr(stock_universe, "DATA_DIR", str(tmp_path))
    universe = StockUniverse()
    calls = []

    def fake_tencent(code, days):
        calls.append("tencent")
        return []

    def fake_adata(code, days):
        calls.append("adata")
        return [{
            "date": "2026-01-02",
            "open": 9.0,
            "close": 10.0,
            "high": 10.5,
            "low": 8.8,
            "volume": 900.0,
            "change_pct": 1.0,
        }]

    def fake_sina(code, days):
        raise AssertionError("AData 命中后不应继续调用新浪兜底")

    monkeypatch.setattr(universe, "_history_from_tencent", fake_tencent)
    monkeypatch.setattr(universe, "_history_from_adata", fake_adata)
    monkeypatch.setattr(universe, "_history_from_sina", fake_sina)

    history = universe.get_price_history("000001", days=90, use_cache=False)

    assert calls == ["tencent", "adata"]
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
        }
    }, target_date=d)
    _save_snapshots(db, {
        "000001": {
            "name": "平安银行", "price": 11.0, "change_pct": 2.0,
            "volume": 200, "turnover": 3.0, "mkt_cap": 1100,
            "pe": 9.0, "pb": 0.9, "high_52w": 16.0, "low_52w": 8.5,
        }
    }, target_date=d)

    rows = db.query(StockSnapshot).filter_by(date=d, code="000001").all()
    assert len(rows) == 1
    assert rows[0].price == 11.0
    assert rows[0].turnover == 3.0
    assert rows[0].pe == 9.0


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
    assert "技近" in factor_brief(f)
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


def test_candidate_filter_treats_zero_valuation_as_missing(app_module):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.stock_recommender import StockRecommender

    rec = StockRecommender()
    snapshot = {
        "000001": {"name": "零估值", "price": 10, "mkt_cap": 100, "pe": 0, "pb": 0},
        "000002": {"name": "单缺失", "price": 10, "mkt_cap": 90, "pe": 0, "pb": 1.5},
        "000003": {"name": "高PE", "price": 10, "mkt_cap": 80, "pe": 120, "pb": 1.2},
    }

    codes = rec.select_candidate_codes(snapshot, [{"title": "银行利好", "brief": ""}])

    assert "000001" not in codes
    assert "000002" in codes
    assert "000003" not in codes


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
