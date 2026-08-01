"""持仓 DB / tracker JSON 同步回归测试。"""

from datetime import date, datetime
import json


class _FakeTracker:
    def __init__(self, open_positions, closed_positions=None):
        self._open = open_positions
        self._closed = closed_positions or []
        self._data = {"open": self._open, "closed": self._closed}
        self.saved = False

    def get_open_positions(self):
        return self._open

    def get_closed_positions(self):
        return self._closed

    def _update_stats(self):
        pnls = [float(p.get("realized_pnl") or 0) for p in self._closed]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        self._data["history_stats"] = {
            "total_trades": len(pnls),
            "win_count": len(wins),
            "loss_count": len(losses),
            "win_rate": round(len(wins) / len(pnls) * 100, 1) if pnls else 0,
            "avg_return": round(sum(pnls) / len(pnls), 2) if pnls else 0,
            "total_return": round(sum(pnls), 2),
        }

    def _save(self):
        self.saved = True

    def restore_position_record(self, bucket, record):
        if any(
            row.get("id") == record.get("id")
            for rows in (self._open, self._closed)
            for row in rows
        ):
            return False
        (self._open if bucket == "open" else self._closed).append(record)
        if bucket == "closed":
            self._update_stats()
        self.saved = True
        return True

    def merge_reopened_position(self, position_id, merged_position, merge_date):
        import re

        current = next((row for row in self._open if row.get("id") == position_id), None)
        if not current:
            return None
        pct = lambda value: float((re.search(r"\d+(?:\.\d+)?", str(value or "")) or [0])[0])
        current_pct = pct(current.get("position_size"))
        merged_pct = pct(merged_position.get("position_size"))
        total = current_pct + merged_pct
        current_entry = float(current.get("entry_price") or 0)
        merged_entry = float(merged_position.get("entry_price") or 0)
        current["entry_price"] = round(
            (current_entry * current_pct + merged_entry * merged_pct) / total,
            4,
        )
        current["position_size"] = f"累计{int(total)}%"
        price = float(current.get("current_price") or 0)
        current["unrealized_pnl"] = round((price - current["entry_price"]) / current["entry_price"] * 100, 4)
        current["highest_price"] = max(
            float(current.get("highest_price") or 0),
            float(merged_position.get("highest_price") or 0),
        )
        current.setdefault("add_position_notes", []).append({
            "date": merge_date,
            "action": "merge_reopen",
            "merged_position_id": merged_position.get("id"),
        })
        for field in ("entry_date", "report_date"):
            old = str(merged_position.get(field) or "")
            if old and (not current.get(field) or old < str(current[field])):
                current[field] = old
        self.saved = True
        return dict(current)


def test_sync_keeps_unclosed_db_positions_open(app_module, db, monkeypatch):
    from app.models.position import Position
    from app.services import pipeline_service

    monkeypatch.setattr(pipeline_service, "_lookup_sector", lambda db, code, name: "测试板块")
    monkeypatch.setattr(pipeline_service, "_is_suspicious_sector", lambda sector: False)

    db.add_all([
        Position(
            id="keep_open", code="000001", name="保留持仓",
            status="open", entry_date=date(2026, 5, 1), last_updated=date(2026, 5, 1), sector="测试板块",
        ),
        Position(
            id="orphan_open", code="000099", name="历史脏持仓",
            status="open", entry_date=date(2026, 4, 1), last_updated=date(2026, 4, 1), sector="测试板块",
        ),
    ])
    db.commit()

    tracker = _FakeTracker(open_positions=[
        {
            "id": "keep_open", "code": "000001", "name": "保留持仓",
            "entry_price": 10.0, "entry_date": "2026-05-01", "report_date": "2026-05-01",
            "reason": "逻辑", "target_price": 12.0, "stop_loss": 9.0,
            "position_size": "轻仓5%", "holding_type": "中线3-6月",
            "current_price": 10.5, "highest_price": 10.8, "unrealized_pnl": 5.0,
            "days_held": 3, "news_title": "", "add_position_notes": [],
        },
        {
            "id": "new_open", "code": "000002", "name": "新增持仓",
            "entry_price": 20.0, "entry_date": "2026-05-13", "report_date": "2026-05-13",
            "reason": "新逻辑", "target_price": 24.0, "stop_loss": 18.0,
            "position_size": "中仓10%", "holding_type": "中线3-6月",
            "current_price": 20.3, "highest_price": 20.5, "unrealized_pnl": 1.5,
            "days_held": 0, "news_title": "", "add_position_notes": [],
        },
    ])

    pipeline_service._sync_positions_to_db(db, tracker, review_result={})

    rows = {p.id: p for p in db.query(Position).all()}
    assert rows["keep_open"].status == "open"
    assert rows["new_open"].status == "open"
    assert rows["orphan_open"].status == "open"


def test_sync_reactivates_stale_position_when_tracker_reports_it_open(app_module, db, monkeypatch):
    from app.models.position import Position
    from app.services import pipeline_service

    monkeypatch.setattr(pipeline_service, "_lookup_sector", lambda db, code, name: "测试板块")
    monkeypatch.setattr(pipeline_service, "_is_suspicious_sector", lambda sector: False)

    db.add(Position(
        id="back_again", code="000777", name="回流持仓",
        status="stale", entry_date=date(2026, 5, 1), last_updated=date(2026, 5, 1), sector="测试板块",
    ))
    db.commit()

    tracker = _FakeTracker(open_positions=[
        {
            "id": "back_again", "code": "000777", "name": "回流持仓",
            "entry_price": 15.0, "entry_date": "2026-05-01", "report_date": "2026-05-01",
            "reason": "逻辑回流", "target_price": 18.0, "stop_loss": 13.5,
            "position_size": "轻仓5%", "holding_type": "中线3-6月",
            "current_price": 15.2, "highest_price": 15.4, "unrealized_pnl": 1.3,
            "days_held": 2, "news_title": "", "add_position_notes": [],
        }
    ])

    pipeline_service._sync_positions_to_db(db, tracker, review_result={})

    refreshed = db.query(Position).filter_by(id="back_again").first()
    assert refreshed.status == "open"


def test_restore_db_positions_into_tracker_rehydrates_missing_open_and_stale(app_module, db):
    from app.models.position import Position
    from app.services import pipeline_service

    db.query(Position).delete()
    db.commit()

    db.add_all([
        Position(
            id="db_open_only", code="000111", name="库里未平仓",
            entry_price=10.0, entry_date=date(2026, 4, 1), report_date=date(2026, 4, 1),
            position_size="轻仓5%", status="open", current_price=10.8, unrealized_pnl=8.0,
            current_price_at=datetime(2026, 5, 1, 15, 0), current_price_source="snapshot_test",
            days_held=10, last_updated=date(2026, 5, 1), sector="测试板块",
        ),
        Position(
            id="db_stale_only", code="000222", name="历史被误收起",
            entry_price=20.0, entry_date=date(2026, 4, 2), report_date=date(2026, 4, 2),
            position_size="中仓10%", status="stale", current_price=19.0, unrealized_pnl=-5.0,
            days_held=8, last_updated=date(2026, 5, 1), sector="测试板块",
        ),
    ])
    db.commit()

    tracker = _FakeTracker(open_positions=[])

    restored = pipeline_service._restore_db_positions_into_tracker(db, tracker)

    assert restored == 2
    ids = {p["id"] for p in tracker.get_open_positions()}
    assert ids == {"db_open_only", "db_stale_only"}
    statuses = {p["id"]: p["status"] for p in tracker.get_open_positions()}
    assert statuses["db_open_only"] == "open"
    assert statuses["db_stale_only"] == "open"
    restored_open = next(p for p in tracker.get_open_positions() if p["id"] == "db_open_only")
    assert restored_open["current_price_at"] == "2026-05-01 15:00:00"
    assert restored_open["current_price_source"] == "snapshot_test"
    row = db.query(Position).filter_by(id="db_stale_only").first()
    assert row.status == "open"
    assert tracker.saved is True


def test_restore_db_closed_positions_into_tracker_rehydrates_history(app_module, db):
    from app.models.position import Position
    from app.services import pipeline_service

    db.query(Position).delete()
    db.commit()

    db.add_all([
        Position(
            id="closed_missing", code="000333", name="缺失平仓",
            entry_price=10.0, entry_date=date(2026, 4, 1), report_date=date(2026, 4, 1),
            status="closed", current_price=11.0, exit_price=11.0,
            current_price_at=datetime(2026, 4, 10, 15, 0), current_price_source="snapshot_test",
            exit_date=date(2026, 4, 10), exit_reason="止盈",
            realized_pnl=10.0, days_held=9, last_updated=date(2026, 4, 10),
        ),
        Position(
            id="closed_existing", code="000444", name="已有平仓",
            entry_price=20.0, entry_date=date(2026, 4, 2), report_date=date(2026, 4, 2),
            status="closed", current_price=18.0, exit_price=18.0,
            exit_date=date(2026, 4, 8), exit_reason="止损",
            realized_pnl=-10.0, days_held=6, last_updated=date(2026, 4, 8),
        ),
    ])
    db.commit()

    tracker = _FakeTracker(
        open_positions=[],
        closed_positions=[
            {
                "id": "closed_existing", "code": "000444", "name": "已有平仓",
                "entry_price": 20.0, "entry_date": "2026-04-02",
                "exit_price": 18.0, "exit_date": "2026-04-08",
                "realized_pnl": -10.0,
            }
        ],
    )

    restored = pipeline_service._restore_db_closed_positions_into_tracker(db, tracker)

    assert restored == 1
    ids = {p["id"] for p in tracker.get_closed_positions()}
    assert ids == {"closed_existing", "closed_missing"}
    restored_closed = next(p for p in tracker.get_closed_positions() if p["id"] == "closed_missing")
    assert restored_closed["current_price_at"] == "2026-04-10 15:00:00"
    assert restored_closed["current_price_source"] == "snapshot_test"
    assert tracker.saved is True
    stats = tracker._data["history_stats"]
    assert stats["total_trades"] == 2
    assert stats["win_rate"] == 50.0
    assert stats["avg_return"] == 0.0
    assert stats["total_return"] == 0.0


def test_sync_merges_same_code_orphan_into_current_open(app_module, db, monkeypatch):
    from app.models.position import Position
    from app.services import pipeline_service

    monkeypatch.setattr(pipeline_service, "_lookup_sector", lambda db, code, name: "测试板块")
    monkeypatch.setattr(pipeline_service, "_is_suspicious_sector", lambda sector: False)

    db.add_all([
        Position(
            id="old_lot", code="000555", name="重复开仓股",
            entry_price=10.0, entry_date=date(2026, 5, 1), report_date=date(2026, 5, 1),
            position_size="轻仓5%", status="stale", current_price=10.0, unrealized_pnl=0.0,
            last_updated=date(2026, 5, 1), sector="测试板块",
        ),
        Position(
            id="new_lot", code="000555", name="重复开仓股",
            entry_price=12.0, entry_date=date(2026, 5, 10), report_date=date(2026, 5, 10),
            position_size="中仓10%", status="open", current_price=12.0, unrealized_pnl=0.0,
            last_updated=date(2026, 5, 10), sector="测试板块",
        ),
    ])
    db.commit()

    tracker = _FakeTracker(open_positions=[
        {
            "id": "new_lot", "code": "000555", "name": "重复开仓股",
            "entry_price": 12.0, "entry_date": "2026-05-10", "report_date": "2026-05-10",
            "reason": "新逻辑", "target_price": 15.0, "stop_loss": 10.8,
            "position_size": "中仓10%", "holding_type": "中线3-6月",
            "current_price": 12.6, "highest_price": 12.8, "unrealized_pnl": 5.0,
            "days_held": 3, "news_title": "", "add_position_notes": [],
        }
    ])

    pipeline_service._sync_positions_to_db(db, tracker, review_result={})

    rows = {p.id: p for p in db.query(Position).all()}
    assert rows["old_lot"].status == "merged"
    assert rows["old_lot"].exit_reason == "merged_into:new_lot"
    assert rows["new_lot"].status == "open"
    assert rows["new_lot"].position_size == "累计15%"
    assert round(rows["new_lot"].entry_price, 4) == round((10.0 * 5 + 12.0 * 10) / 15, 4)
    assert tracker.saved is True
    assert tracker.get_open_positions()[0]["position_size"] == "累计15%"
    notes = tracker.get_open_positions()[0]["add_position_notes"]
    assert any(n.get("action") == "merge_reopen" and n.get("merged_position_id") == "old_lot" for n in notes)
    db_notes = json.loads(rows["new_lot"].add_position_notes)
    assert any(n.get("action") == "merge_reopen" and n.get("merged_position_id") == "old_lot" for n in db_notes)
