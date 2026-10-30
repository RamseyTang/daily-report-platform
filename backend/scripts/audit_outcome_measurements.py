"""Bounded read-only impact scan. Prints proposals and a backup plan; never applies."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    from sqlalchemy import text, inspect, select
    from app.database import SessionLocal
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.outcome_measurement_repair import propose_outcome_repair
    from app.services import outcome_backfill
    calendars = {}

    def offline_calendar(day):
        if day.year not in calendars:
            path = Path(__file__).resolve().parents[1] / "legacy" / "data" / f"trade_dates_{day.year}.json"
            try:
                calendars[day.year] = set(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                calendars[day.year] = None
        days = calendars[day.year]
        return ((day.isoformat() in days, "local calendar cache") if days
                else (None, "calendar cache unavailable; no network in impact scan"))

    outcome_backfill.verified_trading_day = offline_calendar
    with SessionLocal() as db:
        if db.bind.dialect.name == "sqlite":
            db.execute(text("PRAGMA query_only=ON"))
        # Impact scans also work before the optional metadata migration: select
        # existing columns only and keep detached projection objects in memory.
        existing = {column["name"] for column in inspect(db.bind).get_columns("recommendation_outcomes")}
        columns = [column for column in RecommendationOutcome.__table__.columns if column.name in existing]
        statement = (select(*columns).where(RecommendationOutcome.id > args.after_id)
                     .order_by(RecommendationOutcome.id).limit(max(1, min(args.limit, 1000))))
        rows = [RecommendationOutcome(**dict(row)) for row in db.execute(statement).mappings()]
        reports = [propose_outcome_repair(db, row) for row in rows]
        print(json.dumps({"dry_run": True, "scanned": len(rows),
            "next_after_id": rows[-1].id if rows else None, "proposals": reports},
            ensure_ascii=False, default=str))
        db.rollback()


if __name__ == "__main__":
    main()
