import sys
import time


def test_cls_telegraph_hard_timeout(monkeypatch):
    legacy_root = "/Users/ramsey/Downloads/daily_reportplatform/backend/legacy"
    if legacy_root not in sys.path:
        sys.path.insert(0, legacy_root)

    from collectors import news_collector

    collector = news_collector.NewsCollector()

    def slow_fetch():
        time.sleep(1.0)
        return [{"title": "late"}]

    monkeypatch.setattr(collector, "_collect_cls_telegraph_direct", slow_fetch)
    monkeypatch.setattr(news_collector, "CLS_TELEGRAPH_TIMEOUT_SECONDS", 0.05)

    started = time.time()
    items = collector._collect_cls_telegraph()

    assert items == []
    assert time.time() - started < 0.5
