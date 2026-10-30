"""Read-only cohort diagnostics for entry, exit and holding-period experiments."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import mean, median

from sqlalchemy.orm import Session

from app.models.position import Position
from app.models.post_exit_outcome import PostExitOutcome
from app.models.strategy_metrics import (
    CandidateCounterfactualOutcome as Outcome,
    CandidateFeatureSnapshot as Feature,
    CandidateShadowScore as Score,
)
from app.services.candidate_shadow_experiments import (
    REFERENCE_SOURCE, VARIANT_CONFIGS, counterfactual_measurement, selection_variant_summary,
)
from app.utils.time_utils import APP_TZ, local_now


def _local_timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(APP_TZ).replace(tzinfo=None) if value.tzinfo else value


def _portfolio_date_summary(baseline, other, first_runs, invalid_rows, variant):
    paired, excluded = [], []
    for day, (_, run_id) in sorted(first_runs.items()):
        detail = {"market_date": str(day), "run_id": run_id}
        reasons, averages = [], {}
        for side, name, values in (("baseline", "current_v1", baseline), ("variant", variant, other)):
            chosen = {key: value for key, value in values.items() if key[0] == day and key[2] == run_id}
            measured = [value for value in chosen.values() if value is not None]
            invalid = invalid_rows[(day, run_id, name)]
            detail[f"{side}_selected_count"] = len(chosen) + sum(invalid.values())
            detail[f"{side}_measured_count"] = len(measured)
            detail[f"{side}_invalid_rows"] = dict(invalid)
            if invalid:
                reasons.append(f"{side}_invalid_topk_rows")
            if not chosen:
                reasons.append(f"{side}_missing_selection")
            elif len(measured) != len(chosen):
                reasons.append(f"{side}_incomplete_results")
            elif not invalid:
                averages[side] = mean(measured)
        if reasons:
            excluded.append({**detail, "reasons": reasons})
        else:
            paired.append({**detail, "baseline_reference_mean_pct": averages["baseline"],
                           "variant_reference_mean_pct": averages["variant"],
                           "reference_mean_diff_pct": averages["variant"] - averages["baseline"]})
    return {"paired_date_count": len(paired), "candidate_date_count": len(first_runs),
            "excluded_date_count": len(excluded), "by_date": paired, "excluded_dates": excluded,
            "date_equal_reference_diff_pct": mean(row["reference_mean_diff_pct"] for row in paired)
            if paired else None,
            "date_equal_baseline_reference_pct": mean(row["baseline_reference_mean_pct"] for row in paired)
            if paired else None,
            "date_equal_variant_reference_pct": mean(row["variant_reference_mean_pct"] for row in paired)
            if paired else None,
            "return_kind": "reference_price_signal", "auto_promote": False,
            "policy": "Same cohort/date/first eligible run; each recorded rank<=top_k set must be nonempty and 100% measured; invalid or forced rows block the date. Equal weight per stock within each set, then per paired date; sets may differ. Not executable portfolio returns."}


def selection_paired_summary(db: Session, *, days=120, top_k=20, window=5) -> dict:
    """Strict overlap audit, separate from the existing unpaired cohort averages."""
    if window not in (1, 3, 5, 10) or days < 1 or top_k < 1:
        raise ValueError("invalid selection window, days or top_k")
    now = local_now()
    exclusions = Counter()
    invalid_rows = defaultdict(Counter)
    cohorts = defaultdict(list)
    with db.no_autoflush:
        rows = db.query(Score, Feature, Outcome).outerjoin(
            Feature, (Feature.run_id == Score.run_id) & (Feature.code == Score.code),
        ).outerjoin(
            Outcome, (Outcome.run_id == Score.run_id) & (Outcome.code == Score.code),
        ).filter(Score.market_date >= now.date() - timedelta(days=days),
                 Score.market_date <= now.date(), Score.rank <= top_k).all()
        for score, feature, outcome in rows:
            reason = None
            if feature is None:
                reason = "missing_feature"
            elif score.forced or feature.forced:
                reason = "forced_holding"
            elif score.rank < 1 or score.variant not in VARIANT_CONFIGS:
                reason = "invalid_rank_or_variant"
            elif score.market_date != feature.market_date:
                reason = "feature_date_mismatch"
            elif score.feature_set_version != feature.feature_set_version:
                reason = "feature_version_mismatch"
            elif not feature.created_at or not feature.updated_at:
                reason = "missing_feature_time"
            elif not score.created_at or not score.updated_at:
                reason = "missing_score_time"
            else:
                created, frozen = map(_local_timestamp, (feature.created_at, feature.updated_at))
                score_created, score_updated = map(_local_timestamp, (score.created_at, score.updated_at))
                if (created > frozen or frozen > now or created.date() != feature.market_date
                        or frozen.date() != feature.market_date):
                    reason = "invalid_feature_time"
                elif (score_created > score_updated or score_updated > now
                      or score_created.date() != score.market_date or score_updated.date() != score.market_date):
                    reason = "invalid_score_time"
            if reason:
                exclusions[reason] += 1
                invalid_rows[(score.market_date, score.run_id, score.variant)][reason] += 1
                continue
            cohorts[(feature.feature_set_version, feature.ranking_mode)].append(
                (score, outcome, frozen))

        results = []
        for (version, mode), candidates in sorted(cohorts.items()):
            # Freeze the chosen run before inspecting outcome availability or values.
            first = {}
            for score, _, frozen in candidates:
                first[score.market_date] = min(first.get(score.market_date, (frozen, score.run_id)),
                                               (frozen, score.run_id))
            selected = defaultdict(dict)
            gaps = defaultdict(Counter)
            for score, outcome, frozen in candidates:
                if score.run_id != first[score.market_date][1]:
                    exclusions["later_date_run"] += 1
                    continue
                key = (score.market_date, score.code, score.run_id)
                reason, pnl = None, None
                if outcome is None:
                    reason = "missing_outcome"
                elif outcome.market_date != score.market_date:
                    reason = "outcome_date_mismatch"
                elif outcome.entry_price_source != REFERENCE_SOURCE:
                    reason = "legacy_measurement"
                else:
                    evidence = counterfactual_measurement(outcome)
                    try:
                        detail = evidence["windows"][str(window)]
                        if (evidence["measurement_version"] != REFERENCE_SOURCE
                                or evidence["timing_quality"] != "same_day_reference"
                                or _local_timestamp(evidence["feature_frozen_at"]) != frozen):
                            reason = "measurement_feature_mismatch"
                        elif detail["status"] != "measured":
                            reason = {"pending": "immature", "calendar_unavailable": "calendar_unavailable",
                                      "missing_final_price": "missing_final_price"}.get(
                                          detail["status"], "invalid_window_evidence")
                        else:
                            target = date.fromisoformat(detail["target_date"])
                            as_of = date.fromisoformat(evidence["as_of_date"])
                            if not score.market_date < target <= as_of <= now.date():
                                reason = "invalid_measurement_time"
                            else:
                                pnl = getattr(outcome, f"pnl_{window}d")
                                if pnl is None or not isfinite(pnl):
                                    reason = "missing_or_nonfinite_return"
                    except (KeyError, TypeError, ValueError, AttributeError):
                        reason = "missing_measurement_evidence"
                selected[score.variant][key] = None if reason else pnl
                if reason:
                    gaps[score.variant][reason] += 1
            baseline = selected["current_v1"]
            comparisons = []
            for variant in VARIANT_CONFIGS:
                if variant == "current_v1":
                    continue
                other = selected[variant]
                common = baseline.keys() & other.keys()
                measured = {key for key in common if baseline[key] is not None and other[key] is not None}
                eligible_dates = {key[0] for key in baseline.keys() | other.keys()}
                dates = defaultdict(list)
                for key in sorted(measured):
                    dates[str(key[0])].append((baseline[key], other[key]))
                daily = [{"market_date": day, "paired_count": len(values),
                          "baseline_reference_mean_pct": mean(a for a, _ in values),
                          "variant_reference_mean_pct": mean(b for _, b in values),
                          "paired_reference_delta_pct": mean(b - a for a, b in values)}
                         for day, values in sorted(dates.items())]
                comparisons.append({
                    "portfolio_date_pairs": _portfolio_date_summary(baseline, other, first, invalid_rows, variant),
                    "variant": variant, "baseline_count": len(baseline), "variant_count": len(other),
                    "intersection_count": len(common), "paired_count": len(measured),
                    "baseline_only_count": len(baseline.keys() - other.keys()),
                    "variant_only_count": len(other.keys() - baseline.keys()),
                    "intersection_unmeasured_count": len(common - measured),
                    "paired_union_coverage_pct": 100 * len(measured) / len(baseline.keys() | other.keys())
                    if baseline or other else None,
                    "unavailable_by_side": {"baseline": dict(gaps["current_v1"]),
                                            "variant": dict(gaps[variant])},
                    "date_count": len(daily), "eligible_date_count": len(eligible_dates),
                    "dates_without_pairs": len(eligible_dates) - len(daily), "by_date": daily,
                    "coverage_status": "no_paired_samples" if not measured else (
                        "partial" if len(measured) < len(baseline.keys() | other.keys()) else "complete_overlap"),
                    "paired_reference_delta_pct": mean(other[key] - baseline[key] for key in measured)
                    if measured else None,
                    "date_equal_reference_delta_pct": mean(d["paired_reference_delta_pct"] for d in daily)
                    if daily else None,
                    "date_equal_baseline_reference_pct": mean(d["baseline_reference_mean_pct"] for d in daily)
                    if daily else None,
                    "date_equal_variant_reference_pct": mean(d["variant_reference_mean_pct"] for d in daily)
                    if daily else None,
                })
            results.append({"feature_set_version": version, "ranking_mode": mode,
                            "comparisons": comparisons})
    return {"cohorts": results, "excluded_score_rows": dict(exclusions),
            "window_trading_days": window, "top_k_per_run": top_k, "lookback_days": days,
            "pair_key": ["feature_set_version", "ranking_mode", "market_date", "code", "run_id"],
            "return_kind": "reference_price_signal", "auto_promote": False,
            "execution_claimed": False, "readiness": "descriptive_only" if any(
                c["paired_count"] or c["portfolio_date_pairs"]["paired_date_count"]
                for cohort in results for c in cohort["comparisons"]) else "collect_only",
            "limitations": ["Shared outcome per code/run means overlap return deltas are zero by construction; not ranking efficacy.",
                            "First eligible same-day run chosen before outcomes; no later-run substitution.",
                            "Current reference records are mutable, not locked out-of-sample decisions or execution evidence.",
                            "Coverage counts are score rows; dates and codes remain correlated; no significance claim."]}


def _readiness(sample_count: int) -> dict:
    if sample_count >= 100:
        level = "strategy_evidence"
    elif sample_count >= 40:
        level = "decision_ready"
    elif sample_count >= 20:
        level = "exploratory"
    else:
        level = "collect_only"
    return {
        "level": level,
        "sample_count": sample_count,
        "thresholds": {"exploratory": 20, "decision_ready": 40, "strategy_evidence": 100},
        "auto_promote": False,
    }


def _position_summary(key: str, rows: list[Position]) -> dict:
    pnls = [float(row.realized_pnl) for row in rows if row.realized_pnl is not None]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value <= 0]
    contributions = [
        float(row.realized_account_contribution_pct)
        for row in rows
        if row.realized_account_contribution_pct is not None
    ]
    gross_loss = abs(sum(losses))
    return {
        "cohort": key,
        "closed_count": len(rows),
        "measured_count": len(pnls),
        "avg_realized_pnl_pct": round(sum(pnls) / len(pnls), 3) if pnls else None,
        "median_realized_pnl_pct": round(median(pnls), 3) if pnls else None,
        "win_rate_pct": round(len(wins) / len(pnls) * 100.0, 1) if pnls else None,
        "profit_factor": round(sum(wins) / gross_loss, 3) if gross_loss else None,
        "account_contribution_pct": round(sum(contributions), 3) if contributions else None,
        "account_contribution_coverage_count": len(contributions),
        "avg_trading_days": round(
            sum(float(row.actual_trading_days or row.days_held or 0) for row in rows) / len(rows), 1
        ) if rows else None,
        "premature_exit_count": sum(1 for row in rows if row.premature_exit),
        "performance_confidence": dict(Counter(row.performance_confidence or "unknown" for row in rows)),
        "readiness": _readiness(len(pnls)),
    }


def _position_cohorts(rows: list[Position], attr: str, default: str) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[str(getattr(row, attr, None) or default)].append(row)
    return [_position_summary(key, groups[key]) for key in sorted(groups)]


def _post_exit_summary(key: str, rows: list[PostExitOutcome]) -> dict:
    pnl_5d = [float(row.post_exit_pnl_5d) for row in rows if row.post_exit_pnl_5d is not None]
    pnl_10d = [float(row.post_exit_pnl_10d) for row in rows if row.post_exit_pnl_10d is not None]
    excess_5d = [float(row.excess_5d) for row in rows if row.excess_5d is not None]
    excess_10d = [float(row.excess_10d) for row in rows if row.excess_10d is not None]
    regrets = [float(row.exit_regret_pct) for row in rows if row.exit_regret_pct is not None]
    avoided = [float(row.loss_avoided_pct) for row in rows if row.loss_avoided_pct is not None]

    def avg(values: list[float]):
        return round(sum(values) / len(values), 3) if values else None

    return {
        "cohort": key,
        "exit_count": len(rows),
        "measured_5d_count": len(pnl_5d),
        "measured_10d_count": len(pnl_10d),
        "avg_post_exit_pnl_5d_pct": avg(pnl_5d),
        "avg_post_exit_pnl_10d_pct": avg(pnl_10d),
        "avg_excess_5d_pct": avg(excess_5d),
        "avg_excess_10d_pct": avg(excess_10d),
        "avg_exit_regret_pct": avg(regrets),
        "avg_loss_avoided_pct": avg(avoided),
        "verdicts": dict(Counter(row.verdict or "pending_data" for row in rows)),
        "benchmark_coverage_5d_count": len(excess_5d),
        "benchmark_coverage_10d_count": len(excess_10d),
        "readiness": _readiness(len(pnl_5d)),
    }


def strategy_experiment_dashboard(
    db: Session,
    *,
    days: int = 120,
    top_k: int = 20,
    window: int = 5,
) -> dict:
    with db.no_autoflush:
        return _strategy_experiment_dashboard(db, days=days, top_k=top_k, window=window)


def _strategy_experiment_dashboard(db, *, days, top_k, window):
    closed = (
        db.query(Position)
        .filter(Position.status == "closed")
        .order_by(Position.exit_date.asc(), Position.id.asc())
        .all()
    )
    post_exit = (
        db.query(PostExitOutcome)
        .filter(PostExitOutcome.source == "tracker_closed")
        .order_by(PostExitOutcome.exit_date.asc(), PostExitOutcome.id.asc())
        .all()
    )
    exit_groups = defaultdict(list)
    for row in post_exit:
        exit_groups[str(row.exit_type or "unknown")].append(row)
    selection = selection_variant_summary(db, days=days, top_k=top_k, window=window)
    selection["paired"] = selection_paired_summary(db, days=days, top_k=top_k, window=window)
    return {
        "selection": selection,
        "entry_trigger": _position_cohorts(closed, "entry_trigger_type", "unknown"),
        "holding_horizon": _position_cohorts(closed, "horizon", "medium"),
        "exit_reason": _position_cohorts(closed, "exit_reason_category", "unknown"),
        "strategy_version": _position_cohorts(closed, "strategy_version", "legacy-unknown"),
        "post_exit": [_post_exit_summary(key, exit_groups[key]) for key in sorted(exit_groups)],
        "scope": {
            "positions": "all historical tracker positions, separated by recorded cohort",
            "post_exit": "tracker_closed only",
            "fees": "position realized metrics may be gross; inspect performance_confidence",
        },
        "promotion_policy": {
            "automatic": False,
            "minimum_decision_sample": 40,
            "minimum_strategy_evidence_sample": 100,
            "require_manual_review": True,
        },
    }
