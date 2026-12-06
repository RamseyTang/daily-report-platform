"""Explicit-path, read-only independent ledger audit; no import-time I/O."""
import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--positions", type=Path, required=True)
    args = parser.parse_args()
    import sys
    import sqlite3
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.services.paper_mirror import audit_mirror
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(
        args.database.resolve().as_uri() + "?mode=ro", uri=True))
    try:
        with Session(engine, autoflush=False) as db:
            result = audit_mirror(db, positions_path=args.positions)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
