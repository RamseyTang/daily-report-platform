"""Focused regression tests for manual stock-analysis DB-only context."""

from datetime import datetime, time, timedelta

from sqlalchemy import text


def _available_quote_time(target_date, now):
    close_time = datetime.combine(target_date, time(15, 0))
    return min(close_time, now.replace(microsecond=0))


def test_manual_stock_context_reads_only_persisted_same_day_evidence(app_module, db, monkeypatch):
    from app.models.analysis import AnalyzedNews
    from app.models.factor import StockFactor
    from app.models.snapshot import StockSnapshot
    from app.services.stock_analysis_service import StockAnalysisService
    from app.utils.trading_dates import latest_trading_day_on_or_before
    from app.utils.time_utils import local_now, local_today

    code = "CTX901"
    today = latest_trading_day_on_or_before(local_today())
    now = local_now()
    quote_at = _available_quote_time(today, now)
    db.add_all([
        StockSnapshot(
            date=today, code=code, name="同日快照", price=12.34, change_pct=1.2,
            quote_at=quote_at, source="persisted_quote",
        ),
        StockSnapshot(
            date=today + timedelta(days=1), code=code, name="未来快照", price=99.0,
            quote_at=now + timedelta(days=1), source="future_quote",
        ),
        StockFactor(
            date=today, code=code, name="同日快照", technical_score=71,
            source="persisted_factor", technical_as_of=today,
        ),
        StockFactor(
            date=today + timedelta(days=1), code=code, name="未来快照", technical_score=1,
            source="future_factor", technical_as_of=today + timedelta(days=1),
        ),
        AnalyzedNews(
            title=f"{code} 已落库新闻", content="已发布", score=8.1,
            pub_time=now - timedelta(minutes=1), brief="可读取",
        ),
        AnalyzedNews(
            title=f"{code} 未来新闻", content="不应读取", score=9.9,
            pub_time=now + timedelta(minutes=1), brief="未来",
        ),
    ])
    db.commit()

    service = StockAnalysisService()
    monkeypatch.setattr(
        service,
        "_collect_stock_context",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("manual path used collector")),
    )

    payload = service.prepare_manual_task_input(db, code, "测试")

    assert payload["basic_info"]["name"] == "同日快照"
    assert payload["basic_info"]["price"] == 12.34
    assert payload["basic_info"]["market_snapshot_date"] == str(today)
    assert payload["basic_info"]["price_source"] == "persisted_quote"
    assert payload["basic_info"]["factor_date"] == str(today)
    assert payload["factor"]["technical_score"] == 71
    assert [item["title"] for item in payload["related_news"]] == [f"{code} 已落库新闻"]


def test_manual_stock_context_never_mislabels_stale_or_future_factor(app_module, db):
    from app.models.factor import StockFactor
    from app.models.snapshot import StockSnapshot
    from app.services.stock_analysis_service import StockAnalysisService
    from app.utils.trading_dates import latest_trading_day_on_or_before
    from app.utils.time_utils import local_now, local_today

    code = "CTX902"
    today = latest_trading_day_on_or_before(local_today())
    now = local_now()
    db.add_all([
        StockSnapshot(
            date=today, code=code, name="因子测试", price=10.0,
            quote_at=_available_quote_time(today, now), source="snapshot_source",
        ),
        StockFactor(
            date=today - timedelta(days=1), code=code, technical_score=66,
            source="old_factor",
        ),
        StockFactor(
            date=today + timedelta(days=1), code=code, technical_score=99,
            source="future_factor",
        ),
    ])
    db.commit()

    payload = StockAnalysisService().prepare_manual_task_input(db, code)

    assert payload["factor"] == {}
    assert payload["basic_info"]["factor_date"] == ""
    assert "same_day_factor_missing" in payload["basic_info"]["data_warning"]


def test_manual_stock_context_exposes_missing_snapshot_without_code_only_fallback(app_module, db):
    from app.services.stock_analysis_service import StockAnalysisService

    payload = StockAnalysisService().prepare_manual_task_input(db, "CTX903")

    basic = payload["basic_info"]
    assert basic["data_status"] == "market_snapshot_missing"
    assert basic["price"] is None
    assert basic["market_snapshot_date"] == ""
    assert basic["factor_date"] == ""
    assert "未找到已落库" in basic["data_warning"]


def test_manual_stock_context_keeps_missing_quote_metadata_visible(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.stock_analysis_service import StockAnalysisService
    from app.utils.trading_dates import latest_trading_day_on_or_before
    from app.utils.time_utils import local_today

    code = "CTX904"
    target = latest_trading_day_on_or_before(local_today())
    db.add(StockSnapshot(date=target, code=code, name="元数据缺失", price=8.0))
    db.commit()

    basic = StockAnalysisService().prepare_manual_task_input(db, code)["basic_info"]

    assert basic["market_snapshot_date"] == str(target)
    assert basic["quote_at"] == ""
    assert basic["price_source"] == ""
    assert "quote_at_missing" in basic["data_warning"]
    assert "price_source_missing" in basic["data_warning"]


def test_sqlite_connections_wait_and_database_initialization_enables_wal(app_module, db):
    # app_module invokes init_db(), which must configure the shared test SQLite DB.
    assert db.execute(text("PRAGMA busy_timeout")).scalar() == 5000
    assert db.execute(text("PRAGMA wal_autocheckpoint")).scalar() == 1000
    assert db.execute(text("PRAGMA journal_size_limit")).scalar() == 268435456
    assert str(db.execute(text("PRAGMA journal_mode")).scalar()).lower() == "wal"


def test_manual_stock_context_honors_creation_cutoff_and_marks_stale(app_module, db):
    from app.models.analysis import AnalyzedNews
    from app.models.factor import StockFactor
    from app.models.snapshot import StockSnapshot
    from app.services.stock_analysis_service import StockAnalysisService

    code = "CTX905"
    target = datetime(2026, 7, 29, 18, 0)
    db.add_all([
        StockSnapshot(
            date=target.date() - timedelta(days=1), code=code, name="截止前快照",
            price=8.8, quote_at=target - timedelta(days=1, hours=3),
            captured_at=target - timedelta(days=1), created_at=target - timedelta(days=1),
            source="persisted_old",
        ),
        StockSnapshot(
            date=target.date(), code=code, name="截止后快照", price=9.9,
            quote_at=target + timedelta(minutes=1), captured_at=target + timedelta(minutes=1),
            created_at=target + timedelta(minutes=1), source="future_insert",
        ),
        StockFactor(
            date=target.date() - timedelta(days=1), code=code, technical_score=70,
            technical_as_of=target.date() + timedelta(days=1),
            created_at=target - timedelta(days=1), updated_at=target - timedelta(days=1),
        ),
        AnalyzedNews(
            title=f"{code} 截止后补录", content="不应进入", score=9,
            pub_time=target - timedelta(hours=1), created_at=target + timedelta(minutes=1),
        ),
    ])
    db.commit()

    basic, factors, news, _history = StockAnalysisService()._collect_persisted_stock_context(
        db, code, as_of_date=target.date(), news_window_end=target,
    )

    assert basic["price"] == 8.8
    assert basic["data_status"] == "market_snapshot_stale"
    assert "market_snapshot_stale" in basic["data_warning"]
    assert factors == {}
    assert "factor_as_of_future" in basic["data_warning"]
    assert news == []
