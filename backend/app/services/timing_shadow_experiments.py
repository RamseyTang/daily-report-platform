"""Read-only, prespecified forward closing-price comparisons, never executions."""

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from math import isfinite
from pathlib import Path
from statistics import mean

from sqlalchemy import case, func, or_, tuple_

from app.models.snapshot import StockSnapshot
from app.models.strategy_metrics import CandidateFeatureSnapshot as Feature
from app.utils.time_utils import APP_TZ, local_now

VERSION = "timing-shadow-v1"
FORWARD_START = datetime(2026, 9, 15)
TRUSTED_SOURCES = ("tencent", "sina", "腾讯证券", "新浪财经")
EVALUATION_WINDOWS = (1, 3, 5, 10)
VARIANTS = {
    "baseline": {"entry_offset": 0, "hold_trading_days": 5},
    "delay_one_day": {"entry_offset": 1, "hold_trading_days": 5},
    "hold3": {"entry_offset": 0, "hold_trading_days": 3},
    "hold10": {"entry_offset": 0, "hold_trading_days": 10},
    "close_stop_take": {"entry_offset": 0, "hold_trading_days": 10,
                        "stop_pct": -5, "take_pct": 10},
}


def verified_trading_day(day):
    """Read the shared verified calendar cache without its upstream/write fallback.

    app.utils.trading_dates.verified_trading_day can populate the cache on GET;
    this read-only consumer deliberately fails closed when that cache is absent.
    """
    path = Path(__file__).resolve().parents[2] / "legacy" / "data" / f"trade_dates_{day.year}.json"
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(values, list) or not values:
            return None, "calendar_unavailable"
        dates = {datetime.strptime(value, "%Y-%m-%d").date() for value in values}
        if any(value.year != day.year for value in dates):
            return None, "calendar_unavailable"
        return day in dates, "verified_calendar_cache"
    except (OSError, ValueError, TypeError):
        return None, "calendar_unavailable"


def _local(value):
    if value is None:
        return None
    return value.astimezone(APP_TZ).replace(tzinfo=None) if value.tzinfo else value


def _price(rows, now):
    if not rows:
        return None, "missing_final_snapshot"
    if len(rows) != 1:
        return None, "ambiguous_snapshot"
    row = rows[0]
    if not row.is_final:
        return None, "missing_final_snapshot"
    if row.source not in TRUSTED_SOURCES:
        return None, "untrusted_source"
    quote = _local(row.quote_at)
    if (quote is None or quote.date() != row.date or
            not time(15) <= quote.time() < time(15, 1) or quote > now):
        return None, "invalid_close_timestamp"
    if row.price is None or not isfinite(row.price) or row.price <= 0:
        return None, "invalid_price"
    if row.volume is None or row.volume <= 0:
        return None, "suspended_or_missing_volume"
    return row, None


def timing_shadow_dashboard(db, days=120, limit=500):
    """Bounded newest-first sample; no flush, commit, persistence or price backfill."""
    if not 10 <= days <= 365 or not 1 <= limit <= 1000:
        raise ValueError("days must be 10..365 and limit 1..1000")
    now = _local(local_now())
    config = {
        "version": VERSION, "forward_start_at": FORWARD_START.isoformat(),
        "timezone": "Asia/Shanghai", "variants": VARIANTS,
        "initial_timestamp_tolerance_seconds": 1,
        "source_policy": "created and updated on market_date; 0 <= updated-created <= 1 second",
        "trusted_sources": list(TRUSTED_SOURCES), "close_time_window": "15:00:00 <= quote_at < 15:01:00",
        "maturity": "11 closes: entry plus 10 verified trading days",
        "calendar_policy": "verified_trading_day cache only; no upstream or weekday fallback",
        "data_revision_policy": "recomputed_from_current_final_snapshots",
    }
    exclusions = Counter()
    source_details = Counter()
    coverage = {window: Counter() for window in EVALUATION_WINDOWS}
    covered_dates = {window: set() for window in EVALUATION_WINDOWS}
    samples, paired = [], []
    with db.no_autoflush:
        base = db.query(Feature).filter(
            Feature.market_date >= now.date() - timedelta(days=days),
            Feature.market_date <= now.date())
        old = or_(Feature.created_at < FORWARD_START, Feature.market_date < FORWARD_START.date())
        exclusions["old_feature"] = base.filter(old).count()
        exclusions["missing_feature_timestamps"] = base.filter(
            Feature.market_date >= FORWARD_START.date(),
            or_(Feature.created_at.is_(None), Feature.updated_at.is_(None)),
            or_(Feature.created_at.is_(None), Feature.created_at >= FORWARD_START)).count()
        future = base.filter(Feature.created_at >= FORWARD_START,
                             Feature.updated_at.isnot(None),
                             Feature.market_date >= FORWARD_START.date())
        total = future.count()
        # Establish maturity from the verified calendar before limiting rows.
        calendar = {}
        cursor, completed = now.date(), []
        while cursor >= max(FORWARD_START.date(), now.date() - timedelta(days=days)):
            calendar[cursor] = verified_trading_day(cursor)[0]
            if calendar[cursor] is None:
                break
            if calendar[cursor] and datetime.combine(cursor, time(15)) <= now:
                completed.append(cursor)
            if len(completed) == 11:
                break
            cursor -= timedelta(days=1)
        maturity_boundary = completed[-1] if len(completed) == 11 else FORWARD_START.date()
        immature_total = future.filter(Feature.market_date >= maturity_boundary).count()
        duplicates = future.with_entities(Feature.code, Feature.market_date).group_by(
            Feature.code, Feature.market_date).having(func.count(Feature.id) > 1).subquery()
        duplicate_keys = db.query(duplicates.c.code, duplicates.c.market_date)
        duplicate_filter = tuple_(Feature.code, Feature.market_date).in_(duplicate_keys)
        exclusions["duplicate_code_market_date"] = future.filter(duplicate_filter).count()
        selected = future.filter(~duplicate_filter)
        selectable_total = selected.count()
        features = selected.order_by(case((Feature.market_date < maturity_boundary, 0), else_=1),
                                  Feature.market_date.desc(), Feature.created_at.desc(),
                                  Feature.run_id.desc(), Feature.code.asc(), Feature.id.desc()).limit(limit).all()
        paths = {}
        for feature in features:
            created, updated = _local(feature.created_at), _local(feature.updated_at)
            source_reason = None
            if created.date() != feature.market_date:
                source_reason = ("generated_after_market_date" if created.date() > feature.market_date
                                 else "generated_before_market_date")
            elif updated < created:
                source_reason = "updated_before_created"
            elif updated.date() != feature.market_date:
                source_reason = "updated_after_market_date"
            elif (updated - created).total_seconds() > 1:
                source_reason = "updated_beyond_initial_tolerance"
            if source_reason:
                exclusions["mutated_source"] += 1
                source_details[source_reason] += 1
                for counts in coverage.values():
                    counts["invalid_feature_time"] += 1
                continue
            if updated > now:
                exclusions["future_feature_timestamp"] += 1
                for counts in coverage.values():
                    counts["invalid_feature_time"] += 1
                continue
            dates = []
            cursor = created.date() + timedelta(days=1)
            unknown = False
            while cursor <= now.date() and len(dates) < 11:
                if cursor not in calendar:
                    calendar[cursor] = verified_trading_day(cursor)[0]
                if calendar[cursor] is None:
                    unknown = True
                    break
                if calendar[cursor] and datetime.combine(cursor, time(15)) <= now:
                    dates.append(cursor)
                cursor += timedelta(days=1)
            paths[feature.id] = dates
            for window, counts in coverage.items():
                if len(dates) < window + 1:
                    counts["calendar_unavailable" if unknown else "immature"] += 1
            if unknown:
                exclusions["calendar_unavailable"] += 1
            elif len(dates) < 11:
                exclusions["immature"] += 1
        # Aggregate duplicate keys first, so arbitrarily many source rows cannot
        # expand the materialized price result or silently pick a winning source.
        wanted = {(f.code, d) for f in features for d in paths.get(f.id, [])}
        quotes = defaultdict(list)
        if wanted:
            codes = sorted({key[0] for key in wanted})
            dates = sorted({key[1] for key in wanted})
            counts = db.query(StockSnapshot.code, StockSnapshot.date,
                              func.count(StockSnapshot.id).label("n"),
                              func.min(StockSnapshot.id).label("snapshot_id")).filter(
                StockSnapshot.code.in_(codes), StockSnapshot.date.in_(dates)).group_by(
                    StockSnapshot.code, StockSnapshot.date).all()
            ids = []
            for code, day, count, snapshot_id in counts:
                if (code, day) not in wanted:
                    continue
                if count > 1:
                    quotes[(code, day)] = [None, None]
                else:
                    ids.append(snapshot_id)
            for offset in range(0, len(ids), 500):
                for row in db.query(StockSnapshot).filter(StockSnapshot.id.in_(ids[offset:offset + 500])).all():
                    quotes[(row.code, row.date)] = [row]
        for feature in features:
            if feature.id not in paths:
                continue
            # Coverage is independent per horizon; variant comparisons still require
            # the original common 11-close path, including every intermediate day.
            for window, counts in coverage.items():
                if len(paths[feature.id]) < window + 1:
                    continue
                counts["calendar_mature"] += 1
                reasons = [_price(quotes[(feature.code, day)], now)[1]
                           for day in paths[feature.id][:window + 1]]
                first_reason = next((value for value in reasons if value), None)
                if first_reason:
                    counts[first_reason] += 1
                else:
                    counts["covered"] += 1
                    covered_dates[window].add(feature.market_date)
            if len(paths[feature.id]) < 11:
                continue
            path, reason = [], None
            for day in paths[feature.id]:
                quote, reason = _price(quotes[(feature.code, day)], now)
                if reason:
                    break
                path.append(quote)
            if reason:
                exclusions[reason] += 1
                continue
            returns, evidence = {}, {}
            for variant, rule in VARIANTS.items():
                entry = rule["entry_offset"]
                end = entry + rule["hold_trading_days"]
                if variant == "close_stop_take":
                    for index in range(1, 11):
                        change = (path[index].price / path[0].price - 1) * 100
                        if change <= -5 or change >= 10:
                            end = index
                            break
                value = (path[end].price / path[entry].price - 1) * 100
                returns[variant] = value
                evidence[variant] = {
                    "entry_date": str(path[entry].date), "exit_date": str(path[end].date),
                    "entry_price": path[entry].price, "exit_price": path[end].price,
                    "entry_snapshot_id": path[entry].id, "exit_snapshot_id": path[end].id,
                    "gross_return_pct": value,
                }
            if not all(isfinite(value) for value in returns.values()):
                exclusions["nonfinite_return"] += 1
                continue
            paired.append((feature, returns))
            if len(samples) < 20:
                samples.append({"run_id": feature.run_id, "code": feature.code,
                                "market_date": str(feature.market_date),
                                "feature_frozen_at": _local(feature.updated_at).isoformat(),
                                "variants": evidence,
                                "path": [{"date": str(q.date), "snapshot_id": q.id,
                                          "price": q.price, "quote_at": _local(q.quote_at).isoformat(),
                                          "source": q.source} for q in path]})
    count = len(paired)
    by_date = defaultdict(list)
    for feature, returns in paired:
        by_date[str(feature.market_date)].append(returns)
    date_comparisons = [{
        "market_date": day, "paired_sample_count": len(rows),
        "paired_delta_vs_baseline_pct": {
            name: mean(row[name] - row["baseline"] for row in rows)
            for name in VARIANTS},
    } for day, rows in sorted(by_date.items())]
    common = {"paired_sample_count": count,
              "unique_codes": len({f.code for f, _ in paired}),
              "unique_market_dates": len({f.market_date for f, _ in paired}),
              "readiness": "descriptive_only" if count else "collect_only"}
    return {
        **common, "version": VERSION, "config": config,
        "config_hash": hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "forward_start_at": FORWARD_START.isoformat(), "as_of": now.isoformat(),
        "days": days, "limit": limit, "total_candidates": total,
        "returned_count": len(features), "truncated": selectable_total > len(features),
        "selectable_candidates": selectable_total, "immature_total_candidates": immature_total,
        "sampling_policy": "calendar-mature first, then newest market_date/created_at/run_id; all duplicate code/market_date rows excluded before limit",
        "exclusion_counts": dict(exclusions), "exclusion_scope": "old/missing timestamps/duplicate code-market-date counted across lookback; other reasons in bounded sample",
        "mutated_source_details": dict(source_details),
        "mutated_source_details_policy": "exclusive first failure: generation date, reversed update, update date, update delay; timestamps do not prove human tampering",
        "window_coverage": [{
            "hold_trading_days": window, "sample_count": len(features),
            "calendar_mature_count": coverage[window]["calendar_mature"],
            "covered_count": coverage[window]["covered"],
            "covered_market_dates": len(covered_dates[window]),
            "coverage_of_mature_pct": (100 * coverage[window]["covered"] / coverage[window]["calendar_mature"]
                                       if coverage[window]["calendar_mature"] else None),
            "unavailable_counts": {key: value for key, value in coverage[window].items()
                                   if key not in ("covered", "calendar_mature")},
        } for window in EVALUATION_WINDOWS],
        "window_coverage_scope": "bounded selected sample only; next trading close entry plus N trading days; all intermediate closes required; not variant returns",
        "recovery_policy": [
            {"status": "waiting_maturity", "reason": "immature",
             "action": "Wait for the required verified trading closes; refresh recomputes automatically"},
            {"status": "closed_for_original_cohort", "reason": "invalid_feature_time",
             "action": "Do not rewrite source timestamps. New research starts at its actual first observed time"},
            {"status": "blocked_on_evidence", "reason": "missing_or_invalid_close",
             "action": "Reopen only with verified original close evidence. New captures cannot recreate past missing timestamps"},
            {"status": "retry_calendar", "reason": "calendar_unavailable",
             "action": "Refresh after the verified calendar cache is restored"},
        ],
        "variants": [{"variant": name, "config": rule, **common,
                      "mean_gross_return_pct": mean(r[name] for _, r in paired) if count else None,
                      "paired_delta_vs_baseline_pct": mean(r[name] - r["baseline"] for _, r in paired) if count else None,
                      "mean_net_return_pct": None} for name, rule in VARIANTS.items()],
        "samples": samples, "samples_limit": 20,
        "paired_date_comparisons": date_comparisons,
        "date_equal_weight_delta_vs_baseline_pct": {
            name: mean(row["paired_delta_vs_baseline_pct"][name] for row in date_comparisons)
            if date_comparisons else None for name in VARIANTS},
        "date_comparison_policy": "same code/date common-path pairs; equal weight per market date; descriptive only, no independence or significance claim",
        "data_revision_policy": config["data_revision_policy"],
        "return_kind": "hypothetical_unadjusted_close_price_gross_change",
        "execution_claimed": False, "executable_return_available": False,
        "auto_promote": False, "net_return_pct": None,
        "limitations": ["Fees, dividends, slippage and execution feasibility unverified; no modeled costs.",
                        "Current snapshots may be revised; prices are not immutable execution evidence.",
                        "Repeated codes and market dates are correlated; no statistical superiority claim."],
    }
