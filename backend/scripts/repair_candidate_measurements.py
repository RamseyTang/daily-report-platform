"""Bounded candidate-result repair. Dry-run by default; never rewrites trades."""

import argparse
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text
from app.database import SessionLocal
from app.services.candidate_shadow_experiments import backfill_candidate_counterfactual_outcomes


def fingerprint(db, table):
    rows = [dict(row) for row in db.execute(text(f"SELECT * FROM {table} ORDER BY id")).mappings()]
    encoded = json.dumps(rows, sort_keys=True, default=str).encode()
    return {"count": len(rows), "sha256": hashlib.sha256(encoded).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    audit_path = root / ".run" / f"candidate-repair-{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    protected = (
        "candidate_feature_snapshots", "candidate_shadow_scores", "positions",
        "live_accounts", "live_holdings", "live_trades",
    )
    with SessionLocal() as db:
        # Reserve the writer while verifying invariants and committing the repair.
        db.execute(text("BEGIN IMMEDIATE"))
        before = {table: fingerprint(db, table) for table in protected}
        old = [dict(row) for row in db.execute(text("SELECT * FROM candidate_counterfactual_outcomes ORDER BY id")).mappings()]
        audit = {"as_of_date": str(args.as_of), "apply": args.apply, "state": "prepared", "protected_before": before, "previous_outcomes": old}
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text(json.dumps(audit, indent=2, default=str), encoding="utf-8")
        try:
            result = backfill_candidate_counterfactual_outcomes(db, as_of_date=args.as_of)
            after = {table: fingerprint(db, table) for table in protected}
            if before != after:
                raise RuntimeError("Protected candidate/trading records changed; repair refused")
            result["protected_records_unchanged"] = True
            if args.apply:
                db.commit()
            else:
                db.rollback()
            audit.update(state="committed" if args.apply else "dry_run_rolled_back", result=result)
        except Exception as exc:
            db.rollback()
            audit.update(state="failed", error_type=type(exc).__name__)
            raise
        finally:
            audit_path.write_text(json.dumps(audit, indent=2, default=str), encoding="utf-8")
        print(json.dumps({"state": audit["state"], "audit_path": str(audit_path), **result}, indent=2))


if __name__ == "__main__":
    main()
