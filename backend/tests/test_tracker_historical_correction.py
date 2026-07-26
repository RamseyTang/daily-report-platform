import json


def _archived_item(item_id="watch_000001_2026-07-21_test"):
    return {
        "id": item_id,
        "code": "000001",
        "name": "测试银行",
        "status": "archived",
        "lifecycle_status": "archived",
        "reason": "原始推荐逻辑",
        "archive_reason": "旧规则错误导致未触发后归档",
        "recommend_date": "2026-07-20",
        "news_title": "测试新闻",
        "target_price": 12.0,
        "stop_loss": 9.0,
        "hard_stop_loss": 9.0,
        "position_size": "累计2%",
        "holding_type": "中线1-3月",
        "evidence_level": "S2",
        "entry_trigger_type": "breakout",
        "strategy_version": "tracker-v2",
        "candidate_valid_days": 21,
    }


def _write_state(path, *, archive=None, watchlist=None, open_positions=None, closed=None):
    path.write_text(json.dumps({
        "open": open_positions or [],
        "watchlist": watchlist or [],
        "watchlist_archive": archive or [],
        "pending_sells": [],
        "closed": closed or [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")


def test_historical_missed_trigger_correction_is_auditable_idempotent_and_adds_stop(
    app_module, tmp_path, monkeypatch,
):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    original = _archived_item()
    _write_state(positions_file, archive=[original])
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(pt, "trading_days_between", lambda _start, _end: 3)

    tracker = pt.PositionTracker()
    result = tracker.correct_historical_missed_trigger(
        original["id"],
        trigger_at="2026-07-21T10:34:20",
        trigger_price=10.0,
        evidence_summary="分钟样本、量比与日K已复核",
        current_price=10.5,
        current_price_at="2026-07-24T15:00:00",
        current_price_source="final_snapshot",
        highest_price_after_trigger=11.2,
    )

    assert result["status"] == "corrected"
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert len(data["open"]) == 1
    position = data["open"][0]
    assert position["entry_date"] == "2026-07-21"
    assert position["entry_at"] == "2026-07-21T10:34:20"
    assert position["source_watchlist_item_id"] == original["id"]
    assert position["current_price"] == 10.5
    assert position["current_price_source"] == "final_snapshot"
    assert position["highest_price"] == 11.2
    assert position["days_held"] == 3
    assert "历史漏单纠偏" in position["reason"]
    assert position["add_position_notes"][0]["action"] == "historical_missed_trigger_correction"
    assert position["historical_correction"]["trigger_price"] == 10.0
    assert position["historical_correction"]["source"] == "historical_trigger_replay"

    archive = data["watchlist_archive"][0]
    assert archive["archive_reason"] == original["archive_reason"]
    assert archive["historical_correction"]["position_id"] == position["id"]
    assert archive["historical_correction"]["source"] == "historical_trigger_replay"
    assert archive["historical_correction"]["original_archive_reason"] == original["archive_reason"]

    assert len(data["pending_sells"]) == 1
    stop = data["pending_sells"][0]
    assert stop["position_id"] == position["id"]
    assert stop["trigger_kind"] == "auto_stop_loss"
    assert stop["exit_price"] == 9.0
    assert data["execution_outbox"][0]["id"] == f"watchlist:{original['id']}"
    assert data["execution_outbox"][0]["position_id"] == position["id"]

    repeated = tracker.correct_historical_missed_trigger(
        original["id"],
        trigger_at="2026-07-21T10:34:20",
        trigger_price=10.0,
        evidence_summary="分钟样本、量比与日K已复核",
        current_price=10.5,
        current_price_at="2026-07-24T15:00:00",
        current_price_source="final_snapshot",
        highest_price_after_trigger=11.2,
    )
    assert repeated["status"] == "already_corrected"
    repeated_data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert len(repeated_data["open"]) == 1
    assert len(repeated_data["execution_outbox"]) == 1

    mismatched = tracker.correct_historical_missed_trigger(
        original["id"],
        trigger_at="2026-07-21T10:34:20",
        trigger_price=10.1,
        evidence_summary="分钟样本、量比与日K已复核",
        current_price=10.5,
        current_price_at="2026-07-24T15:00:00",
        current_price_source="final_snapshot",
        highest_price_after_trigger=11.2,
    )
    assert mismatched["status"] == "conflict"


def test_historical_correction_rejects_active_or_missing_source_item(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    active = _archived_item("watch_active")
    active["status"] = "watching"
    _write_state(positions_file, watchlist=[active])
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    tracker = pt.PositionTracker()

    kwargs = {
        "trigger_at": "2026-07-21T10:34:20",
        "trigger_price": 10.0,
        "evidence_summary": "分钟样本已复核",
        "current_price": 10.5,
        "current_price_at": "2026-07-24T15:00:00",
        "current_price_source": "final_snapshot",
        "highest_price_after_trigger": 11.0,
    }
    assert tracker.correct_historical_missed_trigger("watch_active", **kwargs)["status"] == "not_found_in_archive"
    assert tracker.correct_historical_missed_trigger("missing", **kwargs)["status"] == "not_found_in_archive"
    state = json.loads(positions_file.read_text(encoding="utf-8"))
    assert state["open"] == []
    assert not state.get("execution_outbox", [])


def test_historical_correction_rejects_unrelated_existing_source_position(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    original = _archived_item()
    _write_state(positions_file, archive=[original], closed=[{
        "id": "closed_000001",
        "code": "000001",
        "source_watchlist_item_id": original["id"],
    }])
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    tracker = pt.PositionTracker()

    result = tracker.correct_historical_missed_trigger(
        original["id"],
        trigger_at="2026-07-21T10:34:20",
        trigger_price=10.0,
        evidence_summary="分钟样本已复核",
        current_price=10.5,
        current_price_at="2026-07-24T15:00:00",
        current_price_source="final_snapshot",
        highest_price_after_trigger=11.0,
    )
    assert result["status"] == "conflict"
    state = json.loads(positions_file.read_text(encoding="utf-8"))
    assert state["open"] == []
    assert state["watchlist_archive"][0].get("historical_correction") is None


def test_watchlist_lifecycle_timestamps_are_persisted(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    _write_state(positions_file)
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    tracker = pt.PositionTracker()

    item = tracker.add_to_watchlist(
        code="000002", name="测试二号", ref_price=10.0, reason="测试",
        target_price=12.0, stop_loss=9.0, position_size="累计2%", holding_type="短线1-2周",
        trigger_condition="突破 10.50 元",
        trigger_rule={"trigger_type": "breakout", "breakout_price": 10.5},
    )
    archived = tracker.archive_watchlist_item(item["id"], "测试归档", price=10.0)

    assert item["added_at"]
    assert archived is not None
    assert archived["archived_at"]
