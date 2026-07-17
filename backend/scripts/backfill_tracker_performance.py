"""Recalculate closed tracker trades using position-weighted partial exits."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEGACY_DIR = os.path.join(BACKEND_DIR, "legacy")
for path in (BACKEND_DIR, LEGACY_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

from app.database import SessionLocal, engine, init_db  # noqa: E402
from app.models.position import Position  # noqa: E402
from app.models.stock_analysis import Recommendation  # noqa: E402
from app.services import post_exit_review  # noqa: E402
from tracker import position_tracker  # noqa: E402
from tracker.position_tracker import PositionTracker  # noqa: E402


def _position_pct(text) -> float:
    return PositionTracker._parse_position_pct(str(text or ""))


def _initial_pct(db, row: Position) -> float:
    if row.initial_position_pct:
        return float(row.initial_position_pct)
    source_id = str(row.source_watchlist_item_id or "")
    if source_id:
        recs = (
            db.query(Recommendation)
            .filter(Recommendation.rec_type == "buy")
            .filter(Recommendation.rec_json.contains(source_id))
            .order_by(Recommendation.id.desc())
            .all()
        )
        for rec in recs:
            try:
                payload = json.loads(rec.rec_json or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            pct = float(payload.get("position_pct") or 0) or _position_pct(payload.get("position_size"))
            if pct > 0:
                return pct
    return 0.0


def _backup_inputs() -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = os.path.join(BACKEND_DIR, "data", "archive", f"tracker_performance_{stamp}")
    os.makedirs(backup_dir, exist_ok=True)
    db_path = str(engine.url.database or "")
    positions_path = position_tracker.POSITIONS_FILE
    if os.path.exists(db_path):
        shutil.copy2(db_path, os.path.join(backup_dir, "daily_report.db"))
    if os.path.exists(positions_path):
        shutil.copy2(positions_path, os.path.join(backup_dir, "positions.json"))
    return backup_dir


def run(apply: bool = False) -> dict:
    init_db()
    db = SessionLocal()
    tracker = PositionTracker()
    json_by_id = {p.get("id"): p for p in tracker.get_closed_positions() if p.get("id")}
    stats = {
        "total": 0,
        "weighted": 0,
        "low_confidence": 0,
        "changed": 0,
        "notes_changed": 0,
        "executed_reduces": 0,
        "noop_reduces": 0,
        "invalid_reduces": 0,
        "rows": [],
    }
    if apply:
        stats["backup_dir"] = _backup_inputs()
    try:
        rows = db.query(Position).filter(Position.status == "closed").all()
        for row in rows:
            stats["total"] += 1
            notes = []
            try:
                notes = json.loads(row.add_position_notes or "[]")
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            pos = dict(json_by_id.get(row.id) or {})
            pos.update({
                "entry_price": float(row.entry_price or 0),
                "position_size": row.position_size or "",
                "add_position_notes": notes,
                "initial_position_pct": _initial_pct(db, row),
            })
            normalized_notes, note_stats = PositionTracker.normalize_position_notes(
                notes,
                initial_pct=pos["initial_position_pct"],
                entry_price=pos["entry_price"],
            )
            pos["add_position_notes"] = normalized_notes
            stats["notes_changed"] += note_stats["changed"]
            stats["executed_reduces"] += note_stats["executed_reduces"]
            stats["noop_reduces"] += note_stats["noop_reduces"]
            stats["invalid_reduces"] += note_stats["invalid_reduces"]
            performance = PositionTracker.calculate_closed_performance(pos, row.exit_price)
            weighted = performance["weighted_realized_pnl"]
            if weighted is not None:
                stats["weighted"] += 1
                new_realized = round(weighted, 2)
            else:
                stats["low_confidence"] += 1
                new_realized = float(row.realized_pnl or performance["simple_exit_pnl"])

            values = {
                "realized_pnl": new_realized,
                "simple_exit_pnl": round(performance["simple_exit_pnl"], 2),
                "initial_position_pct": performance["initial_position_pct"],
                "closed_position_weight_pct": performance["closed_position_weight_pct"],
                "realized_account_contribution_pct": performance["account_contribution_pct"],
                "performance_confidence": performance["performance_confidence"],
                "performance_basis": performance["performance_basis"],
            }
            if any(getattr(row, key) != value for key, value in values.items()):
                stats["changed"] += 1
            stats["rows"].append({
                "id": row.id,
                "name": row.name,
                "old_realized_pnl": row.realized_pnl,
                "new_realized_pnl": new_realized,
                "simple_exit_pnl": values["simple_exit_pnl"],
                "account_contribution_pct": values["realized_account_contribution_pct"],
                "confidence": values["performance_confidence"],
                "reduce_notes": note_stats,
            })
            if not apply:
                continue
            for key, value in values.items():
                setattr(row, key, value)
            row.add_position_notes = json.dumps(normalized_notes, ensure_ascii=False)
            json_pos = json_by_id.get(row.id)
            if json_pos is not None:
                json_pos.update(values)
                json_pos["add_position_notes"] = normalized_notes

        if apply:
            tracker._update_stats()
            tracker._save()
            db.commit()
            stats["post_exit"] = post_exit_review.run_for_today(db, max_age_days=365)
        else:
            db.rollback()
        return stats
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write recalculated values")
    print(json.dumps(run(apply=parser.parse_args().apply), ensure_ascii=False, indent=2))
