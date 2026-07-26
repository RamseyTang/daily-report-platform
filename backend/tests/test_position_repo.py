"""position_repo 收口：API 拿到的 watchlist/pending_sells 必须来自 JSON。"""

import json
from unittest.mock import patch

import pytest


def test_load_full_returns_empty_when_missing():
    from app.repositories import position_repo
    with patch.object(position_repo, "_positions_file", return_value="/nonexistent/path.json"):
        data = position_repo.load_full()
    assert data == {"open": [], "watchlist": [], "pending_sells": [], "closed": [], "history_stats": {}}


def test_list_watchlist_filters_active(tmp_path):
    from app.repositories import position_repo
    f = tmp_path / "p.json"
    f.write_text(json.dumps({
        "open": [],
            "watchlist": [
                {"id": "1", "code": "000001", "status": "watching"},
                {"id": "2", "code": "000002", "status": "filled"},
                {"id": "3", "code": "000003", "status": "price_deviated"},
        ],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }), encoding="utf-8")
    with patch.object(position_repo, "_positions_file", return_value=str(f)):
        active = position_repo.list_watchlist(only_active=True)
        all_ = position_repo.list_watchlist(only_active=False)
    assert {w["id"] for w in active} == {"1", "3"}
    assert len(all_) == 3


def test_counts_aggregates_correctly(tmp_path):
    from app.repositories import position_repo
    f = tmp_path / "p.json"
    f.write_text(json.dumps({
        "open": [{"id": "a", "code": "000001"}, {"id": "b", "code": "000002"}],
        "closed": [{"id": "c", "code": "000003"}],
        "watchlist": [
            {"id": "w1", "code": "000004", "status": "watching"},
            {"id": "w2", "code": "000005", "status": "filled"},
        ],
        "pending_sells": [
            {"id": "s1", "position_id": "a", "code": "000001", "status": "pending"},
            {"id": "s2", "position_id": "b", "code": "000002", "status": "executed"},
            {"id": "s3", "position_id": "c", "code": "000003", "status": "pending"},
        ],
        "history_stats": {},
    }), encoding="utf-8")
    with patch.object(position_repo, "_positions_file", return_value=str(f)):
        c = position_repo.counts()
    assert c == {"open": 2, "closed": 1, "watchlist_active": 1, "pending_sells_pending": 2}


def test_corrupt_json_raises_visible_state_error(tmp_path):
    from app.repositories import position_repo
    f = tmp_path / "p.json"
    f.write_text("not valid json{", encoding="utf-8")
    with patch.object(position_repo, "_positions_file", return_value=str(f)):
        with pytest.raises(position_repo.PositionStateCorruptionError):
            position_repo.load_full()


@pytest.mark.parametrize("payload", [
    {},
    {"open": {}, "watchlist": [], "pending_sells": [], "closed": [], "history_stats": {}},
    {"open": [{}], "watchlist": [], "pending_sells": [], "closed": [], "history_stats": {}},
])
def test_wrong_tracker_structure_raises_visible_state_error(tmp_path, payload):
    from app.repositories import position_repo

    f = tmp_path / "p.json"
    f.write_text(json.dumps(payload), encoding="utf-8")
    with patch.object(position_repo, "_positions_file", return_value=str(f)):
        with pytest.raises(position_repo.PositionStateCorruptionError):
            position_repo.load_full()


def test_incomplete_pending_outbox_is_rejected(tmp_path):
    from app.repositories import position_repo

    f = tmp_path / "p.json"
    f.write_text(json.dumps({
        "open": [], "watchlist": [], "pending_sells": [], "closed": [],
        "history_stats": {},
        "execution_outbox": [{
            "id": "watchlist:broken", "kind": "watchlist", "status": "pending",
        }],
    }), encoding="utf-8")
    with patch.object(position_repo, "_positions_file", return_value=str(f)):
        with pytest.raises(position_repo.PositionStateCorruptionError):
            position_repo.load_full()


def test_api_watchlist_uses_repo(client):
    """API 必须走 repo（不再裸读 JSON）。"""
    from app.repositories import position_repo
    with patch.object(position_repo, "list_watchlist", return_value=[
        {"id": "X1", "code": "000001", "name": "测试", "status": "watching"},
    ]) as m, patch.object(position_repo, "open_id_index", return_value={}):
        r = client.get("/api/positions/watchlist")
    assert r.status_code == 200
    items = r.json()["data"]
    assert len(items) == 1
    assert items[0]["id"] == "X1"
    assert m.called, "API 必须经由 position_repo.list_watchlist"
