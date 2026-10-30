"""Capture forward-only research observations without starting a trading pipeline."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.research_observer import capture_once, journal_status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['capture', 'status'])
    args = parser.parse_args()
    if args.mode == 'capture':
        from app.database import SessionLocal
        with SessionLocal() as db:
            result = capture_once(db)
    else:
        result = journal_status()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
