from datetime import date, datetime

from app.models.snapshot import StockSnapshot
from app.schemas.stock_analysis import StockBasicInfo


def test_stock_basic_info_keeps_unknown_range_null():
    info = StockBasicInfo(code="600000")
    assert info.high_52w is None
    assert info.low_52w is None


def test_legacy_database_range_does_not_reenter_pipeline(app_module, db):
    from app.services.pipeline_service import _snapshot_from_db

    row = StockSnapshot(date=date(2026, 1, 7), code="RANGE01", price=10,
                        high_52w=10.5, low_52w=9.5, source="腾讯证券")
    try:
        db.add(row)
        db.flush()
        info = _snapshot_from_db(db, row.date)[row.code]
        assert info["high_52w"] is None
        assert info["low_52w"] is None
        assert info["price"] == 10
        assert row.high_52w == 10.5
        assert row.low_52w == 9.5
    finally:
        db.rollback()


def test_individual_stock_context_filters_range_without_rewriting_history(app_module, db):
    from app.services.stock_analysis_service import StockAnalysisService

    row = StockSnapshot(date=date(2026, 1, 8), code="RANGE02", price=10,
                        high_52w=11, low_52w=9, source="snapshot_file_cache",
                        quote_at=datetime(2026, 1, 8, 15))
    try:
        db.add(row)
        db.flush()
        info, _, _, _ = StockAnalysisService()._collect_persisted_stock_context(
            db, row.code, as_of_date=row.date, news_window_end=datetime(2026, 1, 8, 16))
        assert info["high_52w"] is None
        assert info["low_52w"] is None
        assert row.high_52w == 11
        assert row.source == "snapshot_file_cache"
    finally:
        db.rollback()


def test_new_persistence_drops_bad_range_without_relabeling_quote_source(app_module, db):
    from app.services.pipeline.persistence import _save_snapshots

    target = date(2026, 1, 9)
    code = "RANGE03"
    try:
        _save_snapshots(db, {code: {
            "price": 10, "high_52w": 11, "low_52w": 9,
            "source": "腾讯证券", "quote_source": "腾讯证券",
            "quote_at": "2026-01-09T15:00:00", "time_quality": "upstream",
        }}, target_date=target)
        row = db.query(StockSnapshot).filter_by(code=code, date=target).one()
        assert row.high_52w is None
        assert row.low_52w is None
        assert row.source == "腾讯证券"
        assert row.price == 10
    finally:
        db.query(StockSnapshot).filter_by(code=code, date=target).delete()
        db.commit()
