"""Read-only export of first-observed forward reference paths from research journal."""

import gzip
import hashlib
import io
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, time, timezone
from pathlib import Path

from app.services.strategy_research_eval import LOCAL, _day, _number, _require, _timestamp


def _journal_time(value):
    # The observer persists naive application-local timestamps, unlike CLI artifacts.
    stamp = datetime.fromisoformat(value)
    return stamp.replace(tzinfo=LOCAL) if stamp.tzinfo is None else stamp.astimezone(LOCAL)


def _feature_source_times(payload, observed):
    for field in ("feature_set_version", "ranking_mode"):
        _require(isinstance(payload.get(field), str) and bool(payload[field].strip()),
                 f"missing_or_invalid_feature_{field}")
    try:
        market_date = _day(payload.get("market_date"))
    except (TypeError, ValueError):
        raise ValueError("missing_or_invalid_feature_market_date") from None
    _require(market_date <= observed.date(), "feature_market_date_after_observed")
    stamps = {}
    for field in ("created_at", "updated_at"):
        try:
            stamps[field] = _journal_time(payload.get(field))
        except (TypeError, ValueError):
            raise ValueError(f"missing_or_invalid_feature_{field}") from None
        _require(stamps[field] <= observed, f"feature_{field}_after_observed")
    _require(stamps["created_at"] <= stamps["updated_at"], "feature_updated_before_created")
    return {field: value.isoformat() for field, value in stamps.items()}


def _correlation_report(rows):
    reports = {}
    for day_field in ("original_market_date", "observed_date", "entry_date"):
        groups = defaultdict(list)
        for row in rows:
            groups[(row["code"], row[day_field])].append(row)
        duplicates = []
        for (code, day), values in sorted(groups.items()):
            for row in values:
                row[f"same_code_{day_field}_count"] = len(values)
            if len(values) > 1:
                duplicates.append({"code": code, "date": day, "row_count": len(values),
                                   "source_keys": sorted(row["source_key"] for row in values),
                                   "run_ids": sorted({row["run_id"] for row in values}, key=str)})
        reports[day_field] = {"unique_code_date_count": len(groups),
                              "duplicate_group_count": len(duplicates),
                              "duplicate_row_count": sum(item["row_count"] for item in duplicates),
                              "excess_row_count": sum(item["row_count"] - 1 for item in duplicates),
                              "groups": duplicates}
    return {"scope": "exported reference rows only; counts are not independent observations",
            "independent_sample_count": None, "by_date_basis": reports}


def _decode_journal(path, as_of, first_observed_since=None):
    decoded = []
    # mode=ro also prevents creating a missing journal. Do not import its writer.
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        if first_observed_since is None:
            records = db.execute("SELECT identity, kind, source_key, observed_at, payload FROM observations "
                                 "WHERE kind IN ('feature', 'close') LIMIT 100001").fetchall()
        else:
            # Bound the live dashboard by first observation, never by a later
            # revision that could make an old feature appear newly available.
            records = db.execute(
                "WITH cohort AS (SELECT source_key FROM observations WHERE kind='feature' "
                "GROUP BY source_key HAVING min(observed_at) >= ?) "
                "SELECT identity, kind, source_key, observed_at, payload FROM observations WHERE "
                "(kind='feature' AND source_key IN (SELECT source_key FROM cohort)) OR "
                "(kind='close' AND observed_at >= ? AND substr(source_key,12) IN "
                "(SELECT substr(source_key,instr(source_key,':')+1) FROM cohort)) LIMIT 100001",
                (first_observed_since, first_observed_since)).fetchall()
    _require(len(records) <= 100000, "journal_export_row_limit_exceeded")
    for identity, kind, key, observed, packed in records:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
                raw = stream.read(2 * 1024 * 1024 + 1)
            _require(len(raw) <= 2 * 1024 * 1024, "journal_payload_too_large")
            payload = json.loads(raw)
            canonical = json.dumps({"kind": kind, "key": key, "payload": payload},
                                   ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            _require(hashlib.sha256(canonical.encode("utf-8")).hexdigest() == identity,
                     "journal_identity_mismatch")
            _require(isinstance(payload, dict), "journal_payload_not_object")
            observed = _journal_time(observed)
        except (OSError, EOFError, TypeError, ValueError) as exc:
            raise ValueError(f"journal_integrity_failure: {identity}: {exc}") from None
        if observed <= as_of:
            decoded.append((observed, identity, kind, key, payload))
    return decoded


def export_journal(path, *, calendar, as_of, trusted_sources, window=1, now=None):
    """Export references only; absent flags, quantities and costs are never inferred."""
    _require(window in (1, 3, 5, 10), "invalid_window")
    as_of = _timestamp(as_of)
    _require(as_of <= (now or datetime.now(timezone.utc)), "future_export_as_of")
    _require(isinstance(trusted_sources, list) and bool(trusted_sources)
             and all(isinstance(s, str) and s.strip() for s in trusted_sources), "source_allowlist_required")
    _require(isinstance(calendar, dict) and calendar.get("verified") is True
             and isinstance(calendar.get("source"), str) and bool(calendar["source"].strip()),
             "verified_calendar_attestation_required")
    _require(isinstance(calendar.get("sessions"), list), "calendar_sessions_required")
    sessions = [_day(value) for value in calendar["sessions"]]
    start, end = _day(calendar.get("covered_from")), _day(calendar.get("covered_through"))
    _require(start <= end and sessions == sorted(set(sessions))
             and all(start <= day <= end for day in sessions), "invalid_calendar")
    decoded = _decode_journal(path, as_of)
    return _evaluate_journal(decoded, calendar=calendar, as_of=as_of, trusted_sources=trusted_sources, window=window)


def export_journal_windows(path, *, calendar, as_of, trusted_sources, windows=(1, 3, 5, 10), now=None,
                           first_observed_since=None):
    stamp = _timestamp(as_of)
    _require(stamp <= (now or datetime.now(timezone.utc)), "future_export_as_of")
    decoded = _decode_journal(path, stamp, first_observed_since=first_observed_since)
    return [_evaluate_journal(decoded, calendar=calendar, as_of=stamp, trusted_sources=trusted_sources, window=window)
            for window in windows]


def _evaluate_journal(decoded, *, calendar, as_of, trusted_sources, window):
    _require(window in (1, 3, 5, 10), "invalid_window")
    _require(isinstance(trusted_sources, list) and bool(trusted_sources)
             and all(isinstance(s, str) and s.strip() for s in trusted_sources), "source_allowlist_required")
    _require(isinstance(calendar, dict) and calendar.get("verified") is True
             and isinstance(calendar.get("source"), str) and bool(calendar["source"].strip()),
             "verified_calendar_attestation_required")
    _require(isinstance(calendar.get("sessions"), list), "calendar_sessions_required")
    sessions = [_day(value) for value in calendar["sessions"]]
    start, end = _day(calendar.get("covered_from")), _day(calendar.get("covered_through"))
    _require(start <= end and sessions == sorted(set(sessions))
             and all(start <= day <= end for day in sessions), "invalid_calendar")
    first_features, closes = {}, defaultdict(list)
    ambiguous_features = set()
    exclusions = Counter()
    for observed, identity, kind, key, payload in sorted(decoded):
        if kind == "feature":
            if key in first_features:
                exclusions["later_feature_revision"] += 1
                if first_features[key][0] == observed:
                    ambiguous_features.add(key)
            else:
                first_features[key] = (observed, identity, payload)
            continue
        try:
            day = _day(payload.get("date"))
            prefix, code = key.split(":", 1)
            _require(prefix == str(day) and bool(code) and payload.get("code", code) == code,
                     "close_identity_mismatch")
            quote = _journal_time(payload.get("quote_at"))
            source = payload.get("source") or payload.get("quote_source")
            _require(source in trusted_sources and payload.get("is_final") is True, "untrusted_or_nonfinal_close")
            _require(payload.get("origin") in ("existing_snapshot_table", "independent_research_capture"),
                     "unknown_close_origin")
            _require(day == quote.date() == observed.date() and quote <= observed
                     and time(15) <= quote.time().replace(tzinfo=None) < time(15, 1), "invalid_close_time")
            _number(payload.get("price"), "invalid_close_price", positive=True)
            _number(payload.get("volume"), "missing_or_invalid_volume", positive=True)
            closes[(code, day)].append({"identity": identity, "observed_at": observed.isoformat(),
                                       "quote_at": quote.isoformat(), "date": str(day), "code": code,
                                       "source": source, "price": payload["price"], "volume": payload["volume"],
                                       "origin": payload.get("origin")})
        except (TypeError, ValueError) as exc:
            exclusions[str(exc)] += 1
    output = []
    for key, (observed, identity, payload) in first_features.items():
        try:
            code = payload.get("code")
            _require(bool(code) and key == f"{payload.get('run_id')}:{code}", "feature_identity_mismatch")
            _require(key not in ambiguous_features, "ambiguous_first_feature")
            source_times = _feature_source_times(payload, observed)
            _require(start <= observed.date() and end >= as_of.date(), "calendar_coverage_missing")
            future = [day for day in sessions if observed.date() < day <= as_of.date()
                      and datetime.combine(day, time(15), tzinfo=LOCAL) <= as_of]
            _require(len(future) >= window + 1, "immature")
            path = []
            for day in future[:window + 1]:
                values = closes[(code, day)]
                _require(bool(values), "missing_forward_close")
                earliest = min(value["observed_at"] for value in values)
                chosen = [value for value in values if value["observed_at"] == earliest]
                _require(len(chosen) == 1, "ambiguous_first_close")
                path.append(chosen[0])
            gross = (path[-1]["price"] / path[0]["price"] - 1) * 100
            _number(abs(gross), "nonfinite_reference_return")
            output.append({"feature_identity": identity, "source_key": key, "code": code,
                           "run_id": payload.get("run_id"), "source_timestamps": source_times,
                           "feature_first_observed_at": observed.isoformat(),
                           "available_at": observed.isoformat(), "observed_date": str(observed.date()),
                           "original_market_date": payload.get("market_date"),
                           "selected_for_decision": payload.get("selected_for_decision")
                           if type(payload.get("selected_for_decision")) is bool else None,
                           "forced": payload.get("forced") if type(payload.get("forced")) is bool else None,
                           "eligibility_status": payload.get("eligibility_status")
                           if isinstance(payload.get("eligibility_status"), str) else None,
                           "feature_cohort": {"feature_set_version": payload.get("feature_set_version"),
                                              "ranking_mode": payload.get("ranking_mode")},
                           "entry_date": path[0]["date"], "exit_date": path[-1]["date"],
                           "t_plus_one_date": str(future[1]), "path": path,
                           "reference_gross_return_pct": gross, "modeled_net_return_pct": None})
        except (ValueError, TypeError, OverflowError) as exc:
            exclusions[str(exc)] += 1
    correlations = _correlation_report(output)
    return {"version": "journal-forward-export-v1", "as_of": as_of.isoformat(),
            "window_trading_days": window, "calendar": calendar, "trusted_sources": trusted_sources,
            "first_feature_count": len(first_features), "exported_count": len(output),
            "exclusions": dict(exclusions), "reference_observations": output,
            "sample_scope": "archived forward references, including forced/unselected/unknown eligibility; not qualified production selections",
            "production_eligibility_claimed": False, "correlation_report": correlations,
            "exclusion_scope": "close validation and feature export reasons are separate populations; do not sum into a feature denominator",
            "execution_claimed": False, "auto_promote": False,
            "limitations": ["First observation is research availability, not a historical decision; original market_date never sets entry.",
                            "Next verified sessions after observed date only; first valid close revision, no best-price selection.",
                            "Identity verifies kind/key/payload only; observed_at relies on journal integrity, not a signed timestamp.",
                            "Selection/forced/eligibility fields describe the archived source only; missing flags stay unknown.",
                            "Multiple runs of the same code/date share exposure; duplicates are reported, never counted as independent trials.",
                            "Export is reference-only: no inferred tradability, lot, budget or costs; not a complete net-return loop."]}
