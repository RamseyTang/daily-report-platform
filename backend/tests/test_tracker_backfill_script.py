import json
from datetime import datetime
from types import SimpleNamespace


def test_dry_run_never_initializes_or_instantiates_tracker(
    app_module, tmp_path, monkeypatch,
):
    from scripts import backfill_missed_tracker_triggers_20260724 as script

    state_file = tmp_path / "positions.json"
    state_file.write_text(json.dumps({"watchlist_archive": []}), encoding="utf-8")
    monkeypatch.setattr(script, "TRACKER_STATE_FILE", str(state_file))
    monkeypatch.setattr(
        script,
        "init_db",
        lambda: (_ for _ in ()).throw(AssertionError("dry-run called init_db")),
    )
    monkeypatch.setattr(
        script,
        "PositionTracker",
        lambda: (_ for _ in ()).throw(AssertionError("dry-run instantiated tracker")),
    )

    before = state_file.read_bytes()
    result = script.run(apply=False)

    assert result["apply"] is False
    assert state_file.read_bytes() == before


def test_apply_uses_verified_sample_values_not_case_constants(app_module, monkeypatch):
    from scripts import backfill_missed_tracker_triggers_20260724 as script

    trigger_at = datetime(2026, 7, 21, 10, 35, 7)
    captured = {}

    class FakeDb:
        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    class FakeTracker:
        def get_watchlist_archive(self):
            return [{"id": "watch-test", "code": "000001"}]

        def correct_historical_missed_trigger(self, item_id, **kwargs):
            captured.update(kwargs)
            return {
                "status": "corrected",
                "position": {"id": "position-test"},
                "_execution_event_id": "event-test",
            }

        def mark_execution_events_synced(self, event_ids):
            captured["event_ids"] = event_ids

    monkeypatch.setattr(script, "CASES", ({
        "item_id": "watch-test",
        "code": "000001",
        "trigger_date": "2026-07-21",
        "kline_dates": ("2026-07-21",),
    },))
    monkeypatch.setattr(script, "init_db", lambda: None)
    monkeypatch.setattr(script, "SessionLocal", FakeDb)
    monkeypatch.setattr(script, "PositionTracker", FakeTracker)
    monkeypatch.setattr(script, "_sync_tracker_position_state", lambda *args: None)
    monkeypatch.setattr(script, "_correct_exact_outcome", lambda *args, **kwargs: "corrected")
    monkeypatch.setattr(script, "_verify_case", lambda *args: {
        "ready": True,
        "trigger_at": trigger_at,
        "trigger_price": 12.34,
        "volume_ratio": 1.56,
        "highest_price": 13.21,
        "evidence_summary": "persisted evidence",
        "snapshot": SimpleNamespace(
            price=12.80,
            quote_at=datetime(2026, 7, 24, 15, 0),
            captured_at=None,
            source="test_snapshot",
        ),
    })

    result = script.run(apply=True)

    assert result["rows"][0]["status"] == "corrected"
    assert captured["trigger_at"] == trigger_at.isoformat(timespec="seconds")
    assert captured["trigger_price"] == 12.34
    assert captured["highest_price_after_trigger"] == 13.21
