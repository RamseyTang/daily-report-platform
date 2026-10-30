"""Read one existing research JSON artifact; emit JSON to stdout, never write DB/files."""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.strategy_research_eval import evaluate_artifact
from app.services.strategy_research_journal import export_journal


def compact_result(result):
    summary = {key: value for key, value in result.items()
               if key not in ("observations", "reference_observations", "calendar", "correlation_report")}
    if "calendar" in result:
        summary["calendar"] = {key: result["calendar"].get(key)
                               for key in ("verified", "source", "covered_from", "covered_through")}
        summary["calendar"]["session_count"] = len(result["calendar"]["sessions"])
    if "correlation_report" in result:
        report = result["correlation_report"]
        summary["correlation_report"] = {
            "scope": report["scope"], "independent_sample_count": report["independent_sample_count"],
            "by_date_basis": {basis: {key: value for key, value in values.items() if key != "groups"}
                              for basis, values in report["by_date_basis"].items()}}
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path, nargs="?",
                        help="Existing JSON; contract documented in app/services/strategy_research_eval.py")
    parser.add_argument("--journal", type=Path, help="Read-only SQLite journal reference export")
    parser.add_argument("--calendar", type=Path, help="Explicit verified calendar JSON for journal export")
    parser.add_argument("--as-of", help="Offset-aware export cutoff")
    parser.add_argument("--window", type=int, choices=(1, 3, 5, 10), default=1)
    parser.add_argument("--trusted-source", action="append", help="Explicit journal source allowlist; repeatable")
    parser.add_argument("--full", action="store_true", help="Include observations, price paths and duplicate groups")
    args = parser.parse_args()
    try:
        if args.journal:
            if args.artifact or not args.calendar or not args.as_of or not args.trusted_source:
                parser.error("journal export requires --calendar, --as-of and --trusted-source, without artifact")
            raw = args.calendar.read_bytes()
            result = export_journal(args.journal, calendar=json.loads(raw), as_of=args.as_of,
                                    trusted_sources=args.trusted_source, window=args.window)
            result["calendar_artifact_sha256"] = hashlib.sha256(raw).hexdigest()
        else:
            if not args.artifact:
                parser.error("provide an artifact or --journal")
            raw = args.artifact.read_bytes()
            result = evaluate_artifact(json.loads(raw))
            result["artifact_sha256"] = hashlib.sha256(raw).hexdigest()
        if not args.full:
            result = compact_result(result)
        result["output_mode"] = "full" if args.full else "summary"
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, f"Research artifact rejected: {exc}\n")


if __name__ == "__main__":
    main()
