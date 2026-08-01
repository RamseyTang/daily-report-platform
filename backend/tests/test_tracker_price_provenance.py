from datetime import date, datetime
from unittest.mock import patch


def test_tracker_price_refresh_requires_new_complete_provenance(app_module, tmp_path):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as position_tracker

    with patch.object(position_tracker, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tracker = position_tracker.PositionTracker()
        position = tracker.open_position(
            code="PRV0001", name="测试股", entry_price=10,
            reason="测试", target_price=12, stop_loss=9,
            position_size="3%", holding_type="短线",
        )
        tracker._data["open"][0].update({
            "current_price": 10.0,
            "current_price_at": "2026-07-24T15:00:00",
            "current_price_source": "old_snapshot",
        })
        tracker._save()

        tracker.update_prices({
            "PRV0001": {
                "price": 10.6,
                "quote_at": "2026-07-28T15:00:00",
                "quote_source": "market_snapshot",
            }
        })
        refreshed = next(row for row in tracker.get_open_positions() if row["id"] == position["id"])

        assert refreshed["current_price"] == 10.6
        assert refreshed["current_price_at"] == "2026-07-28T15:00:00"
        assert refreshed["current_price_source"] == "market_snapshot"

        tracker.update_prices({
            "PRV0001": {"price": 11.0, "quote_at": "2026-07-29T15:00:00"}
        })
        tracker.update_prices({
            "PRV0001": {
                "price": 11.1,
                "quote_at": "2026-07-27T15:00:00",
                "quote_source": "stale_snapshot",
            }
        })
        unchanged = next(row for row in tracker.get_open_positions() if row["id"] == position["id"])

        assert unchanged["current_price"] == 10.6
        assert unchanged["current_price_at"] == "2026-07-28T15:00:00"
        assert unchanged["current_price_source"] == "market_snapshot"

        tracker.update_prices({
            "PRV0001": {
                "price": 10.8,
                "quote_at": "2026-07-28T07:01:00Z",
                "quote_source": "utc_feed",
            }
        })
        utc_refreshed = next(row for row in tracker.get_open_positions() if row["id"] == position["id"])
        assert utc_refreshed["current_price"] == 10.8
        assert utc_refreshed["current_price_at"] == "2026-07-28T15:01:00"
        assert utc_refreshed["current_price_source"] == "utc_feed"


def test_db_snapshot_fallback_preserves_quote_provenance_and_cleans_up(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline_service import _snapshot_from_db

    snapshot_date = date(2026, 7, 28)
    code = "PRV0002"
    db.query(StockSnapshot).filter_by(date=snapshot_date, code=code).delete()
    db.add(StockSnapshot(
        date=snapshot_date,
        code=code,
        name="测试股",
        price=10.6,
        quote_at=datetime(2026, 7, 28, 15),
        captured_at=datetime(2026, 7, 28, 15, 1),
        source="db_snapshot",
        market_phase="close",
        is_final=True,
    ))
    db.commit()
    try:
        recovered = _snapshot_from_db(db, snapshot_date)[code]

        assert recovered["quote_at"] == "2026-07-28T15:00:00"
        assert recovered["captured_at"] == "2026-07-28T15:01:00"
        assert recovered["quote_source"] == "db_snapshot"
        assert recovered["source"] == "db_snapshot"
    finally:
        db.query(StockSnapshot).filter_by(date=snapshot_date, code=code).delete()
        db.commit()


def test_position_sync_keeps_tracker_quote_tuple_and_only_falls_back_on_price_match(app_module, db):
    from app.models.position import Position
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline_service import _sync_positions_to_db

    class Tracker:
        def __init__(self, position):
            self.position = position

        def get_open_positions(self):
            return [self.position]

        def get_closed_positions(self):
            return []

    snapshot_date = date(2026, 7, 28)
    code = "PRV0003"
    position_id = "price-provenance-position"
    db.query(Position).filter_by(id=position_id).delete()
    db.query(StockSnapshot).filter_by(date=snapshot_date, code=code).delete()
    db.add_all([
        Position(
            id=position_id, code=code, name="测试股", status="open",
            current_price=9.0,
            current_price_at=datetime(2026, 7, 20, 15),
            current_price_source="old_db",
        ),
        StockSnapshot(
            date=snapshot_date, code=code, name="测试股", price=11.0,
            quote_at=datetime(2026, 7, 28, 15),
            captured_at=datetime(2026, 7, 28, 15, 1), source="db_snapshot",
        ),
    ])
    db.commit()
    try:
        tracker = Tracker({
            "id": position_id, "code": code, "name": "测试股",
            "current_price": 10.6,
            "current_price_at": "2026-07-28T14:59:00",
            "current_price_source": "tracker_snapshot",
        })
        _sync_positions_to_db(db, tracker, sync_date=snapshot_date)
        row = db.get(Position, position_id)

        assert (row.current_price, row.current_price_at, row.current_price_source) == (
            10.6, datetime(2026, 7, 28, 14, 59), "tracker_snapshot",
        )

        tracker.position.update({"current_price_at": "", "current_price_source": ""})
        tracker.position["current_price"] = 10.6
        _sync_positions_to_db(db, tracker, sync_date=snapshot_date)
        db.refresh(row)

        assert (row.current_price, row.current_price_at, row.current_price_source) == (
            10.6, datetime(2026, 7, 28, 14, 59), "tracker_snapshot",
        )

        tracker.position["current_price"] = 11.0
        _sync_positions_to_db(db, tracker, sync_date=snapshot_date)
        db.refresh(row)

        assert (row.current_price, row.current_price_at, row.current_price_source) == (
            11.0, datetime(2026, 7, 28, 15), "db_snapshot",
        )

        row.current_price = 11.5
        row.current_price_at = datetime(2026, 7, 28, 15, 5)
        row.current_price_source = "minute_monitor"
        db.commit()
        tracker.position.update({
            "current_price": 11.2,
            "current_price_at": "2026-07-28T15:02:00",
            "current_price_source": "older_pipeline",
        })
        _sync_positions_to_db(db, tracker, sync_date=snapshot_date)
        db.refresh(row)

        assert (row.current_price, row.current_price_at, row.current_price_source) == (
            11.5, datetime(2026, 7, 28, 15, 5), "minute_monitor",
        )
    finally:
        db.query(Position).filter_by(id=position_id).delete()
        db.query(StockSnapshot).filter_by(date=snapshot_date, code=code).delete()
        db.commit()
