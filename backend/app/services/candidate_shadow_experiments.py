"""Shadow candidate ranking and frozen-price counterfactual measurement."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import date, timedelta
from math import isfinite
from statistics import median

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.strategy_metrics import (
    CandidateCounterfactualOutcome,
    CandidateFeatureSnapshot,
    CandidateShadowScore,
)
from app.models.snapshot import StockSnapshot
from app.services.candidate_feature_snapshot import feature_set_version_for_health
from app.services.outcome_backfill import _benchmark_name_for_code, _benchmark_return
from app.utils.time_utils import local_now, local_today
from app.utils.trading_dates import verified_trading_day


WINDOWS = (1, 3, 5, 10)
REFERENCE_SOURCE = "candidate_reference_calendar_v2"
logger = logging.getLogger(__name__)
VARIANT_CONFIGS = {
    "current_v1": {
        "description": "Exact production candidate score, recorded without changing ranking.",
        "weights": "production",
    },
    "composite_only_v1": {
        "description": "Base candidate score plus composite factor only.",
        "weights": {"composite_score": 0.10},
    },
    "balanced_components_v1": {
        "description": "Base score plus equal technical, flow, valuation and quality weights.",
        "weights": {
            "technical_score": 0.05,
            "money_flow_score": 0.05,
            "valuation_score": 0.05,
            "quality_score": 0.05,
        },
    },
    "local_only_v1": {
        "description": "Production factor weights using local factors only.",
        "weights": {
            "composite_score": 0.10,
            "technical_score": 0.04,
            "money_flow_score": 0.04,
            "quality_score": 0.04,
        },
    },
}
PRODUCTION_WEIGHTS = {
    "composite_score": 0.10,
    "technical_score": 0.04,
    "money_flow_score": 0.04,
    "quality_score": 0.04,
}


def _number(value) -> float | None:
    try:
        number = float(value) if value is not None else None
        return number if number is not None and isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _factor_adjustment(factor: dict, weights: dict[str, float]) -> float:
    adjustment = 0.0
    for key, weight in weights.items():
        value = _number((factor or {}).get(key))
        if value is not None:
            adjustment += (value - 50.0) * weight
    confidence = _number((factor or {}).get("data_confidence"))
    if factor and confidence is not None and confidence < 60:
        adjustment -= 2.0
    return adjustment


def _compact_factor(factor: dict | None) -> dict:
    factor = factor or {}
    return {
        key: factor.get(key)
        for key in (
            "technical_score", "money_flow_score", "valuation_score",
            "quality_score", "composite_score", "data_confidence", "data_quality",
        )
    }


def persist_candidate_shadow_scores(
    db: Session,
    *,
    run_id: int,
    market_date: date,
    candidate_pool: list[dict],
    local_factor_map: dict,
    production_factor_map: dict,
    health: dict,
) -> dict:
    """Freeze four alternative ranks over the exact production candidate pool."""
    feature_version = feature_set_version_for_health(health)
    scored_by_variant: dict[str, list[dict]] = defaultdict(list)

    for item in candidate_pool or []:
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        actual_score = _number(item.get("candidate_score")) or 0.0
        display_factor = item.get("factor") if isinstance(item.get("factor"), dict) else {}
        production_factor = _compact_factor((production_factor_map or {}).get(code))
        local_factor = _compact_factor((local_factor_map or {}).get(code))
        base_score = actual_score - _factor_adjustment(production_factor, PRODUCTION_WEIGHTS)
        variant_scores = {
            "current_v1": actual_score,
            "composite_only_v1": base_score + _factor_adjustment(
                production_factor, VARIANT_CONFIGS["composite_only_v1"]["weights"]
            ),
            "balanced_components_v1": base_score + _factor_adjustment(
                production_factor, VARIANT_CONFIGS["balanced_components_v1"]["weights"]
            ),
            "local_only_v1": base_score + _factor_adjustment(
                local_factor, VARIANT_CONFIGS["local_only_v1"]["weights"]
            ),
        }
        components = {
            "base_score": round(base_score, 6),
            "production_factor": production_factor,
            "display_factor": display_factor,
            "local_factor": local_factor,
        }
        for variant, score in variant_scores.items():
            scored_by_variant[variant].append({
                "code": code,
                "name": str(item.get("name") or "")[:50],
                "actual_rank": int(item.get("rank") or 0),
                "forced": bool(item.get("forced")),
                "score": round(score, 6),
                "components": components,
            })

    existing = {
        (row.code, row.variant): row
        for row in db.query(CandidateShadowScore)
        .filter(CandidateShadowScore.run_id == run_id)
        .all()
    }
    seen = set()
    for variant, rows in scored_by_variant.items():
        if variant == "current_v1":
            rows.sort(key=lambda row: (row["actual_rank"], row["code"]))
        else:
            rows.sort(key=lambda row: (-row["score"], row["actual_rank"], row["code"]))
        for rank, item in enumerate(rows, 1):
            key = (item["code"], variant)
            seen.add(key)
            row = existing.get(key)
            if not row:
                row = CandidateShadowScore(run_id=run_id, code=item["code"], variant=variant)
                db.add(row)
            row.market_date = market_date
            row.name = item["name"]
            row.score = item["score"]
            row.rank = rank
            row.actual_rank = item["actual_rank"]
            row.forced = item["forced"]
            row.feature_set_version = feature_version
            row.config_json = json.dumps(
                VARIANT_CONFIGS[variant], ensure_ascii=False, sort_keys=True, default=str
            )
            row.components_json = json.dumps(
                item["components"], ensure_ascii=False, sort_keys=True, default=str
            )

    for key, row in existing.items():
        if key not in seen:
            db.delete(row)
    db.flush()
    return {
        "run_id": run_id,
        "market_date": str(market_date),
        "variants": list(VARIANT_CONFIGS),
        "candidate_count": max((len(rows) for rows in scored_by_variant.values()), default=0),
        "row_count": sum(len(rows) for rows in scored_by_variant.values()),
        "production_ranking_unchanged": True,
    }


def _snapshot_payload(row: CandidateFeatureSnapshot) -> dict:
    try:
        value = json.loads(row.snapshot_json or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _future_trading_dates(
    start_date: date,
    as_of_date: date,
) -> tuple[list[date], bool]:
    dates = []
    cursor = start_date + timedelta(days=1)
    while cursor <= as_of_date and len(dates) < max(WINDOWS):
        trading, _ = verified_trading_day(cursor)
        if trading is None:
            return dates, False
        if trading:
            dates.append(cursor)
        cursor += timedelta(days=1)
    return dates, True


def counterfactual_measurement(row) -> dict:
    """Versioned evidence uses the existing note field; legacy prose stays readable."""
    try:
        value = json.loads(row.note or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _feature_time(source) -> tuple[str | None, str]:
    # A rebuilt input is not evidence that its latest contents existed at creation.
    timestamps = [t for t in (source.created_at, source.updated_at) if t is not None]
    frozen_at = max(timestamps) if timestamps else None
    if not frozen_at:
        return None, "unknown"
    timing = "same_day_reference" if frozen_at.date() == source.market_date else "different_day_reference"
    return frozen_at.isoformat(sep=" "), timing


def _final_price(db: Session, code: str, target_date: date) -> float | None:
    result = (
        db.query(StockSnapshot.price)
        .filter(
            StockSnapshot.code == code,
            StockSnapshot.date == target_date,
            StockSnapshot.is_final.is_(True),
        )
        .first()
    )
    return _number(result[0]) if result else None


def backfill_candidate_counterfactual_outcomes(
    db: Session,
    *,
    as_of_date: date,
    max_age_days: int = 120,
    limit: int = 5000,
) -> dict:
    """Measure reference-price signals on exact calendar dates, never executions."""
    as_of_date = min(as_of_date, local_today())
    snapshots = (
        db.query(CandidateFeatureSnapshot)
        .outerjoin(
            CandidateCounterfactualOutcome,
            (CandidateCounterfactualOutcome.run_id == CandidateFeatureSnapshot.run_id)
            & (CandidateCounterfactualOutcome.code == CandidateFeatureSnapshot.code),
        )
        .filter(
            CandidateFeatureSnapshot.market_date < as_of_date,
            CandidateFeatureSnapshot.market_date >= as_of_date - timedelta(days=max_age_days),
            or_(
                CandidateCounterfactualOutcome.id.is_(None),
                CandidateCounterfactualOutcome.pnl_10d.is_(None),
                CandidateCounterfactualOutcome.data_quality != "complete",
                CandidateCounterfactualOutcome.entry_price_source != REFERENCE_SOURCE,
            ),
        )
        .order_by(CandidateFeatureSnapshot.market_date.asc(), CandidateFeatureSnapshot.rank.asc())
        .limit(limit)
        .all()
    )
    existing = {
        (row.run_id, row.code): row
        for row in db.query(CandidateCounterfactualOutcome)
        .filter(CandidateCounterfactualOutcome.market_date >= as_of_date - timedelta(days=max_age_days))
        .all()
    }
    updated = 0
    completed = 0
    skipped_newer = 0
    qualities_count = defaultdict(int)
    calendar_cache = {}
    for source in snapshots:
        payload = _snapshot_payload(source)
        entry_price = _number(payload.get("price"))
        key = (source.run_id, source.code)
        row = existing.get(key)
        if row:
            measured_as_of = counterfactual_measurement(row).get("as_of_date", "")
            if measured_as_of > str(as_of_date) and row.entry_price_source == REFERENCE_SOURCE:
                skipped_newer += 1
                continue
        if not row:
            row = CandidateCounterfactualOutcome(
                run_id=source.run_id,
                code=source.code,
                market_date=source.market_date,
                entry_price_source=REFERENCE_SOURCE,
            )
            db.add(row)
            existing[key] = row
        row.name = source.name
        row.market_date = source.market_date
        row.entry_price = entry_price
        row.entry_price_source = REFERENCE_SOURCE
        row.benchmark_name = _benchmark_name_for_code(source.code)
        row.last_calc_at = local_now()
        frozen_at, timing = _feature_time(source)
        evidence = {
            "measurement_version": REFERENCE_SOURCE,
            "return_kind": "reference_price_signal",
            "execution_claimed": False,
            "executable_return_available": False,
            "feature_frozen_at": frozen_at,
            "timing_quality": timing,
            "as_of_date": str(as_of_date),
            "windows": {},
        }
        for window in WINDOWS:
            for prefix in ("price", "pnl", "benchmark", "excess"):
                setattr(row, f"{prefix}_{window}d", None)
        if entry_price is None or entry_price <= 0:
            row.data_quality = "missing_entry"
            evidence["reason"] = "candidate snapshot has no valid frozen price"
            row.note = json.dumps(evidence, sort_keys=True)
            qualities_count[row.data_quality] += 1
            updated += 1
            continue

        if source.market_date not in calendar_cache:
            calendar_cache[source.market_date] = _future_trading_dates(source.market_date, as_of_date)
        future_dates, calendar_verified = calendar_cache[source.market_date]
        qualities = []
        missing_final = False
        for window in WINDOWS:
            if len(future_dates) < window:
                evidence["windows"][str(window)] = {
                    "status": "pending" if calendar_verified else "calendar_unavailable",
                }
                continue
            target_date = future_dates[window - 1]
            window_evidence = {"target_date": str(target_date)}
            evidence["windows"][str(window)] = window_evidence
            price = _final_price(db, source.code, target_date)
            if price is None or price <= 0:
                missing_final = True
                window_evidence["status"] = "missing_final_price"
                continue
            window_evidence["status"] = "measured"
            pnl = round((price - entry_price) / entry_price * 100.0, 2)
            setattr(row, f"price_{window}d", price)
            setattr(row, f"pnl_{window}d", pnl)
            benchmark, quality = _benchmark_return(
                db, row.benchmark_name, source.market_date, target_date
            )
            qualities.append(quality)
            setattr(row, f"benchmark_{window}d", benchmark)
            setattr(row, f"excess_{window}d", round(pnl - benchmark, 2) if benchmark is not None else None)

        if "anomalous" in qualities:
            row.benchmark_quality = "anomalous"
        elif "verified" in qualities and "missing" in qualities:
            row.benchmark_quality = "partial"
        elif "verified" in qualities:
            row.benchmark_quality = "verified"
        else:
            row.benchmark_quality = "missing"
        row.data_quality = (
            "calendar_unavailable" if not calendar_verified
            else "missing_final" if missing_final
            else "complete" if all(getattr(row, f"pnl_{w}d") is not None for w in WINDOWS)
            else "partial" if any(getattr(row, f"pnl_{w}d") is not None for w in WINDOWS)
            else "pending"
        )
        row.note = json.dumps(evidence, sort_keys=True)
        qualities_count[row.data_quality] += 1
        updated += 1
        completed += int(row.pnl_10d is not None)
    db.flush()
    return {
        "as_of_date": str(as_of_date),
        "scanned": len(snapshots),
        "updated": updated,
        "completed_10d": completed,
        "skipped_newer_measurement": skipped_newer,
        "price_source": "candidate_feature_snapshot_then_final_stock_snapshots",
        "execution_claimed": False,
        "measurement_version": REFERENCE_SOURCE,
        "quality_counts": dict(qualities_count),
        "scan_policy": "missing_incomplete_or_legacy_measurement",
    }


def record_candidate_counterfactual_audit(db: Session, *, as_of_date: date) -> dict:
    """Shared Phase C entry: rollback only this measurement on failure."""
    try:
        with db.begin_nested():
            result = backfill_candidate_counterfactual_outcomes(db, as_of_date=as_of_date)
        return {"status": "completed", **result}
    except Exception as exc:
        logger.exception("Candidate counterfactual backfill failed")
        return {
            "status": "failed", "as_of_date": str(as_of_date),
            "error_type": type(exc).__name__, "execution_claimed": False,
        }


def _readiness(sample_count: int, run_count: int) -> dict:
    if sample_count >= 40 and run_count >= 10:
        level = "decision_ready"
    elif sample_count >= 20 and run_count >= 5:
        level = "exploratory"
    else:
        level = "collect_only"
    return {
        "level": level,
        "sample_count": sample_count,
        "run_count": run_count,
        "decision_gate": "at least 40 candidates across 10 distinct market dates within one feature cohort; research review only",
        "auto_promote": False,
    }


def selection_variant_summary(
    db: Session,
    *,
    days: int = 120,
    top_k: int = 20,
    window: int = 5,
) -> dict:
    if window not in WINDOWS:
        raise ValueError(f"window must be one of {WINDOWS}")
    cutoff = local_today() - timedelta(days=days)
    pnl_attr = getattr(CandidateCounterfactualOutcome, f"pnl_{window}d")
    excess_attr = getattr(CandidateCounterfactualOutcome, f"excess_{window}d")
    rows = (
        db.query(CandidateShadowScore, CandidateFeatureSnapshot, CandidateCounterfactualOutcome)
        .join(
            CandidateFeatureSnapshot,
            (CandidateFeatureSnapshot.run_id == CandidateShadowScore.run_id)
            & (CandidateFeatureSnapshot.code == CandidateShadowScore.code),
        )
        .outerjoin(
            CandidateCounterfactualOutcome,
            (CandidateCounterfactualOutcome.run_id == CandidateShadowScore.run_id)
            & (CandidateCounterfactualOutcome.code == CandidateShadowScore.code),
        )
        .filter(
            CandidateShadowScore.market_date >= cutoff,
            CandidateShadowScore.market_date <= local_today(),
            CandidateShadowScore.rank <= top_k,
        )
        .all()
    )
    # Select a day's first run before inspecting returns, so missing/losing
    # outcomes cannot cause a later run to replace the original experiment.
    cohorts = defaultdict(list)
    exclusions = defaultdict(int)
    for score, feature, outcome in rows:
        if score.forced or feature.forced:
            exclusions["forced_holding"] += 1
            continue
        frozen_at, timing = _feature_time(feature)
        if timing != "same_day_reference":
            exclusions["different_or_unknown_reference_day"] += 1
            continue
        if score.feature_set_version != feature.feature_set_version:
            exclusions["feature_version_mismatch"] += 1
            continue
        cohort = (feature.feature_set_version, feature.ranking_mode)
        cohorts[cohort].append((score, outcome, frozen_at))

    def summarize(variant, values, eligible_count):
        pnls = [item[1] for item in values]
        excesses = [item[2] for item in values if item[2] is not None]
        wins = [value for value in pnls if value > 0]
        losses = [value for value in pnls if value <= 0]
        gross_loss = abs(sum(losses))
        run_count = len({item[0].run_id for item in values})
        date_count = len({item[0].market_date for item in values})
        readiness = _readiness(len(pnls), date_count)
        if eligible_count != len(pnls):
            readiness["level"] = "collect_only"
            readiness["blocker"] = "incomplete_outcome_coverage"
        return {
            "variant": variant,
            "config": VARIANT_CONFIGS[variant],
            "sample_count": len(pnls),
            "eligible_count": eligible_count,
            "unmeasured_count": eligible_count - len(pnls),
            "run_count": run_count,
            "independent_date_count": date_count,
            "avg_pnl_pct": round(sum(pnls) / len(pnls), 3) if pnls else None,
            "median_pnl_pct": round(median(pnls), 3) if pnls else None,
            "win_rate_pct": round(len(wins) / len(pnls) * 100.0, 1) if pnls else None,
            "profit_factor": round(sum(wins) / gross_loss, 3) if gross_loss else None,
            "avg_excess_pct": round(sum(excesses) / len(excesses), 3) if excesses else None,
            "benchmark_coverage_count": len(excesses),
            "readiness": readiness,
        }

    cohort_items = []
    for (feature_version, ranking_mode), candidates in sorted(cohorts.items()):
        first_runs = {}
        for score, _, frozen_at in candidates:
            key = score.market_date
            value = (frozen_at, score.run_id)
            if key not in first_runs or value < first_runs[key]:
                first_runs[key] = value
        groups = defaultdict(list)
        eligible = defaultdict(int)
        for score, outcome, _ in candidates:
            if score.run_id != first_runs[score.market_date][1]:
                exclusions["duplicate_market_date_run"] += 1
                continue
            eligible[score.variant] += 1
            if not outcome or outcome.entry_price_source != REFERENCE_SOURCE:
                continue
            measurement = counterfactual_measurement(outcome)
            if measurement.get("timing_quality") != "same_day_reference":
                continue
            pnl = _number(getattr(outcome, pnl_attr.key))
            if pnl is not None:
                groups[score.variant].append((score, pnl, _number(getattr(outcome, excess_attr.key))))
        cohort_items.append({
            "feature_set_version": feature_version, "ranking_mode": ranking_mode,
            "latest_market_date": str(max(first_runs)),
            "items": [summarize(v, groups[v], eligible[v]) for v in VARIANT_CONFIGS],
        })

    # The legacy items contract shows one explicit cohort, never a pooled mix.
    selected = max(cohort_items, key=lambda c: (c["latest_market_date"], c["feature_set_version"], c["ranking_mode"])) if cohort_items else None
    items = selected["items"] if selected else [summarize(v, [], 0) for v in VARIANT_CONFIGS]
    return {
        "window_trading_days": window,
        "top_k_per_run": top_k,
        "lookback_days": days,
        "universe": "production candidate pool only",
        "items": items,
        "cohorts": cohort_items,
        "selected_cohort": {k: selected[k] for k in ("feature_set_version", "ranking_mode")} if selected else None,
        "excluded_score_rows": dict(exclusions),
        "measurement_version": REFERENCE_SOURCE,
        "return_kind": "reference_price_signal",
        "execution_claimed": False,
        "policy": "first same-day run per market date and feature cohort; forced holdings excluded; reference-price signals only; no automatic strategy promotion",
    }
