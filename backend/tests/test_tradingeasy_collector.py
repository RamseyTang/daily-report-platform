from datetime import datetime, timedelta


def test_report_parser_splits_h3_clues():
    from legacy.collectors.tradingeasy_collector import parse_report_sections

    html = """
    <h2>二、逐线索深度拆解</h2>
    <h3>🔴 线索1：存储芯片周期</h3>
    <p>需求提升</p><table><tr><td>标的A</td><td>设备</td></tr></table>
    <h3>🟡 线索2：黄金回落</h3>
    <p>仅观察，不推荐操作</p>
    <h2>三、汇总</h2>
    """
    sections = parse_report_sections(html)

    assert len(sections) == 2
    assert sections[0]["title"] == "🔴 线索1：存储芯片周期"
    assert "需求提升" in sections[0]["content"]
    assert "标的A" in sections[0]["content"]
    assert sections[1]["content"] == "仅观察，不推荐操作"


def test_report_collector_distinguishes_disabled_from_missing_credentials(monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path
    from legacy.collectors.tradingeasy_collector import TradingEasyCollector

    init_legacy_path()
    import config

    monkeypatch.delenv("TRADINGEASY_USERNAME", raising=False)
    monkeypatch.delenv("TRADINGEASY_PASSWORD", raising=False)

    monkeypatch.setitem(config.NEWS_SOURCES, "tradingeasy_report", True)
    collector = TradingEasyCollector()

    assert collector.collect() == []
    assert collector.last_health == {
        "status": "misconfigured", "reason": "credentials_not_configured",
    }

    monkeypatch.setitem(config.NEWS_SOURCES, "tradingeasy_report", False)
    collector = TradingEasyCollector()

    assert collector.collect() == []
    assert collector.last_health == {"status": "disabled", "reason": "disabled_by_config"}


def test_report_collector_distinguishes_auth_network_and_parser_failures(monkeypatch):
    from legacy.collectors import tradingeasy_collector as module

    class Response:
        def __init__(self, *, url="", payload=None):
            self.url = url
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class AuthSession:
        def post(self, url, **kwargs):
            return Response(url="https://report.tradingeasy.cn/login")

    class ParserSession:
        def post(self, url, **kwargs):
            return Response(url="https://report.tradingeasy.cn/")

        def get(self, url, **kwargs):
            return Response(payload=[])

    class NetworkSession:
        def post(self, url, **kwargs):
            raise OSError("offline")

    monkeypatch.setenv("TRADINGEASY_USERNAME", "user")
    monkeypatch.setenv("TRADINGEASY_PASSWORD", "secret")
    for session, expected in (
        (AuthSession(), ("auth_failed", "authentication_rejected")),
        (ParserSession(), ("parser_failed", "preview_payload_not_object")),
        (NetworkSession(), ("network_error", "OSError")),
    ):
        monkeypatch.setattr(module, "no_proxy_session", lambda session=session: session)
        collector = module.TradingEasyCollector()
        assert collector.collect() == []
        assert collector.last_health["status"] == expected[0]
        assert collector.last_health["reason"] == expected[1]


def test_report_collector_marks_reachable_empty_window_without_warning(monkeypatch):
    from legacy.collectors import tradingeasy_collector as module

    class Response:
        url = "https://report.tradingeasy.cn/"

        def raise_for_status(self):
            return None

        def json(self):
            return {"cn": [], "us": []}

    class Session:
        def post(self, url, **kwargs):
            return Response()

        def get(self, url, **kwargs):
            return Response()

    monkeypatch.setenv("TRADINGEASY_USERNAME", "user")
    monkeypatch.setenv("TRADINGEASY_PASSWORD", "secret")
    monkeypatch.setattr(module, "no_proxy_session", lambda: Session())

    collector = module.TradingEasyCollector()
    assert collector.collect() == []
    assert collector.last_health == {
        "status": "reachable_no_new",
        "reason": "no_report_in_collection_window",
        "report_count": 0,
        "structure_failed": False,
        "raw_report_count": 0,
        "parseable_date_count": 0,
        "invalid_date_count": 0,
        "invalid_container_keys": [],
        "unknown_nonempty_keys": [],
    }


def test_report_collector_rejects_unknown_preview_shape_and_unparseable_dates(monkeypatch):
    from legacy.collectors import tradingeasy_collector as module

    class Response:
        url = "https://report.tradingeasy.cn/"

        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Session:
        def __init__(self, payload):
            self.payload = payload

        def post(self, url, **kwargs):
            return Response({})

        def get(self, url, **kwargs):
            return Response(self.payload)

    monkeypatch.setenv("TRADINGEASY_USERNAME", "user")
    monkeypatch.setenv("TRADINGEASY_PASSWORD", "secret")
    for payload in (
        {"reports": [{"date": "2026-08-15", "filename": "x.html"}]},
        {"cn": [{"date": "新日期格式", "filename": "x.html"}], "us": []},
    ):
        monkeypatch.setattr(module, "no_proxy_session", lambda payload=payload: Session(payload))
        collector = module.TradingEasyCollector()
        assert collector.collect() == []
        assert collector.last_health["status"] == "parser_failed"
        assert collector.last_health["reason"] == "preview_structure_or_dates_unrecognized"


def test_report_collector_marks_present_but_unparsed_reports_as_parser_failure(monkeypatch):
    from legacy.collectors import tradingeasy_collector as module

    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    class Response:
        url = "https://report.tradingeasy.cn/"
        text = "<html><body>页面结构已变化</body></html>"

        def raise_for_status(self):
            return None

        def json(self):
            return {"cn": [{"date": now, "filename": "changed.html"}], "us": []}

    class Session:
        def post(self, url, **kwargs):
            return Response()

        def get(self, url, **kwargs):
            return Response()

    monkeypatch.setenv("TRADINGEASY_USERNAME", "user")
    monkeypatch.setenv("TRADINGEASY_PASSWORD", "secret")
    monkeypatch.setattr(module, "no_proxy_session", lambda: Session())

    collector = module.TradingEasyCollector()
    assert collector.collect() == []
    assert collector.last_health["status"] == "parser_failed"
    assert collector.last_health["reason"] == "reports_present_but_no_sections_parsed"
    assert collector.last_health["report_count"] == 1


def test_report_collector_filters_age_and_marks_secondary_source(monkeypatch):
    from legacy.collectors import tradingeasy_collector as module

    now = datetime.now()
    recent = now.strftime("%Y-%m-%d %H:%M")
    old = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M")

    class Response:
        def __init__(self, *, url="", payload=None, text=""):
            self.url = url
            self._payload = payload
            self.text = text

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class Session:
        def post(self, url, **kwargs):
            return Response(url="https://report.tradingeasy.cn/")

        def get(self, url, **kwargs):
            if url.endswith("/api/reports-preview"):
                return Response(payload={
                    "cn": [
                        {"date": recent, "filename": "recent.html", "insights": []},
                        {"date": old, "filename": "old.html", "insights": []},
                    ],
                    "us": [],
                })
            return Response(text="<h3>线索1：先进制造</h3><p>订单出现改善。</p>")

    monkeypatch.setenv("TRADINGEASY_USERNAME", "user")
    monkeypatch.setenv("TRADINGEASY_PASSWORD", "secret")
    monkeypatch.setattr(module, "no_proxy_session", lambda: Session())

    items = module.TradingEasyCollector().collect()

    assert len(items) == 1
    assert items[0]["title"] == "先进制造"
    assert items[0]["source"] == "TradingEasy研报"
    assert items[0]["source_type"] == "third_party_research"
    assert items[0]["trust_level"] == "secondary"
    assert items[0]["content"].startswith("[第三方研究观点")
    assert "old.html" not in items[0]["url"]


def test_report_collector_uses_caller_collection_window(monkeypatch):
    from legacy.collectors import tradingeasy_collector as module

    now = datetime.now().replace(microsecond=0)
    in_window = now - timedelta(days=2)
    out_of_window = now - timedelta(days=4)

    class Response:
        def __init__(self, *, url="", payload=None, text=""):
            self.url = url
            self._payload = payload
            self.text = text

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class Session:
        def post(self, url, **kwargs):
            return Response(url="https://report.tradingeasy.cn/")

        def get(self, url, **kwargs):
            if url.endswith("/api/reports-preview"):
                return Response(payload={
                    "cn": [
                        {"date": in_window.strftime("%Y-%m-%d %H:%M:%S"), "filename": "inside.html"},
                        {"date": out_of_window.strftime("%Y-%m-%d %H:%M:%S"), "filename": "outside.html"},
                    ],
                    "us": [],
                })
            return Response(text="<h3>线索1：统一时间窗</h3><p>仅窗口内报告。</p>")

    monkeypatch.setenv("TRADINGEASY_USERNAME", "user")
    monkeypatch.setenv("TRADINGEASY_PASSWORD", "secret")
    monkeypatch.setattr(module, "no_proxy_session", lambda: Session())

    items = module.TradingEasyCollector().collect(now - timedelta(days=3), now)

    assert len(items) == 1
    assert "inside.html" in items[0]["url"]


def test_scoring_prompt_keeps_source_trust_and_cross_confirmation():
    from legacy.analyzer.claude_analyzer import ClaudeAnalyzer

    text = ClaudeAnalyzer._format_news_for_scoring([{
        "title": "订单线索",
        "content": "仍需公告验证",
        "source": "TradingEasy研报",
        "source_type": "third_party_research",
        "trust_level": "secondary",
        "merged_sources": ["TradingEasy研报", "公司公告"],
        "source_count": 2,
        "pub_time": "2026-06-28 10:00:00",
    }])

    assert "类型:third_party_research" in text
    assert "信任:secondary" in text
    assert "多源确认:2(TradingEasy研报、公司公告)" in text


def test_preview_shallow_filename_resolution():
    from legacy.collectors.tradingeasy_collector import TradingEasyCollector as C
    assert C._resolve_filename({"filename": "original.html", "unknown": [{"file": "other.html"}]}) == "original.html"
    for key in ("filename", "file", "url", "path", "href"):
        assert C._resolve_filename({"unknown": [{key: "https://example.test/reports/report.html?x=1"}]}) == "report.html"
    assert C._resolve_filename({"unknown": [{"nested": {"filename": "deep.html"}}]}) == ""
    assert C._resolve_filename({"unknown": [{"file": "not-html.txt"}]}) == ""
