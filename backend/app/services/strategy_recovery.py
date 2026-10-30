"""Read-only recovery progress for the independent forward research cohort."""

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3

from app.services.strategy_research_journal import export_journal_windows, _journal_time
from app.services.timing_shadow_experiments import TRUSTED_SOURCES, verified_trading_day
from app.utils.time_utils import APP_TZ, local_now


def forward_recovery_summary(path, *, now=None, calendar=None):
    now = now or local_now()
    now = now.replace(tzinfo=APP_TZ) if now.tzinfo is None else now.astimezone(APP_TZ)
    calendar = calendar or verified_trading_day
    result = {"cohort": "first_observed_forward", "as_of": now.isoformat(),
              "lookback_days": 30,
              "execution_claimed": False, "auto_promote": False,
              "recompute_trigger": "refresh after each observer capture",
              "historical_policy": "No backdating; original timing cohort remains separate"}
    path = Path(path)
    if not path.exists():
        return {**result, "status": "not_started", "windows": [], "maturity_schedule": []}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            since = (now.date() - timedelta(days=30)).isoformat()
            rows = db.execute("SELECT min(observed_at) FROM observations WHERE kind='feature' "
                              "GROUP BY source_key HAVING min(observed_at) >= ? LIMIT 100001", (since,)).fetchall()
        if len(rows) > 100000:
            raise ValueError("journal_export_row_limit_exceeded")
        observed = [_journal_time(row[0]) for row in rows if row[0]]
        observed = [stamp for stamp in observed if stamp <= now]
        if not observed:
            return {**result, "status": "no_features", "windows": [], "maturity_schedule": []}
        start = min(observed).date()
        if (now.date() - start).days > 366:
            raise ValueError("journal_calendar_range_exceeded")
        end = now.date() + timedelta(days=45)
        sessions, cursor = [], start
        forecast_calendar_complete = True
        while cursor <= end:
            trading, _ = calendar(cursor)
            if trading is None:
                if cursor <= now.date():
                    return {**result, "status": "calendar_blocked", "windows": [], "maturity_schedule": []}
                end = cursor - timedelta(days=1)
                forecast_calendar_complete = False
                break
            if trading:
                sessions.append(str(cursor))
            cursor += timedelta(days=1)
        verified = {"verified": True, "source": "verified_calendar_cache",
                    "covered_from": str(start), "covered_through": str(end), "sessions": sessions}
        windows = []
        reports = export_journal_windows(path, calendar=verified, as_of=now.isoformat(),
                                         trusted_sources=list(TRUSTED_SOURCES), now=now,
                                         first_observed_since=since)
        for window, report in zip((1, 3, 5, 10), reports):
            windows.append({"hold_trading_days": window, "archived_features": report["first_feature_count"],
                            "covered_count": report["exported_count"], "exclusions": report["exclusions"],
                            "unique_codes": len({r["code"] for r in report["reference_observations"]})})
        schedule = []
        for day in sorted({stamp.date() for stamp in observed}):
            future = [value for value in sessions if value > str(day)]
            schedule.append({"first_observed_date": str(day),
                             "feature_count": sum(stamp.date() == day for stamp in observed),
                             "entry_date": future[0] if future else None,
                             "mature_dates": {str(w): future[w] if len(future) > w else None
                                              for w in (1, 3, 5, 10)}})
        return {**result, "status": "observing", "windows": windows,
                "maturity_schedule": schedule, "forecast_calendar_complete": forecast_calendar_complete,
                "maturity_condition": "All exact session closes must be recorded; dates alone do not guarantee coverage",
                "limits": {"journal_rows": 100000, "calendar_history_days": 366},
                "exclusion_scope": "Close validation counts and candidate coverage counts are separate populations; do not sum them"}
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        # No stale success or fabricated zero coverage on unreadable evidence.
        return {**result, "status": "evidence_blocked", "error_type": type(exc).__name__,
                "windows": [], "maturity_schedule": []}
