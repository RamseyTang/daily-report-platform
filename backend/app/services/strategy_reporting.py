"""Deterministic strategy reports and retrospective feedback measurement."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, timedelta

from sqlalchemy.orm import Session

from app.config import tracker_position_strategy_version
from app.models.daily_retrospect import DailyRetrospect
from app.models.strategy_metrics import TrackerDailyNav
from app.services.strategy_experiments import strategy_experiment_dashboard
from app.services.tracker_nav import nav_accounting_coverage
from app.utils.time_utils import local_today


OBSERVED_FEEDBACK_STATUSES = {"fulfilled", "corrected", "partial", "missed", "repeated"}
POSITIVE_FEEDBACK_STATUSES = {"fulfilled", "corrected"}
NEGATIVE_FEEDBACK_STATUSES = {"missed", "repeated"}


def _json_dict(value) -> dict:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _pct(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator * 100.0, 1) if denominator else None


def _feedback_readiness(observed_count: int) -> dict:
    if observed_count >= 40:
        level = "decision_ready"
    elif observed_count >= 20:
        level = "exploratory"
    elif observed_count > 0:
        level = "early"
    else:
        level = "insufficient"
    return {
        "level": level,
        "observed_count": observed_count,
        "minimum_exploratory": 20,
        "minimum_decision": 40,
        "proves_strategy_improvement": False,
    }


def retrospect_feedback_summary(
    db: Session,
    *,
    days: int = 90,
    end_date: date | None = None,
) -> dict:
    """Summarize v3 structured feedback without guessing from historical prose."""
    end_date = end_date or local_today()
    start_date = end_date - timedelta(days=max(1, days) - 1)
    rows = (
        db.query(DailyRetrospect)
        .filter(DailyRetrospect.date >= start_date, DailyRetrospect.date <= end_date)
        .order_by(DailyRetrospect.date.asc())
        .all()
    )
    status_counts = Counter()
    scope_statuses = defaultdict(Counter)
    source_counts = Counter()
    expected_items = 0
    structured_items = 0
    eligible_reviews = 0
    structured_reviews = 0
    recent = []

    for row in rows:
        metrics = _json_dict(row.metrics_json)
        previous = metrics.get("previous_retrospect_sections") or {}
        sections = metrics.get("retrospect_sections") or {}
        row_items = []
        row_eligible = False
        for scope in ("tracking_review", "live_review"):
            previous_scope = previous.get(scope) or {}
            if previous_scope.get("date") and not previous_scope.get("missing_section"):
                row_eligible = True
                expected_items += min(3, len(previous_scope.get("tomorrow_focus") or []))
                expected_items += min(3, len(previous_scope.get("lessons") or []))
            feedback = (sections.get(scope) or {}).get("feedback_evaluation") or []
            for item in feedback:
                if not isinstance(item, dict):
                    continue
                status = str(item.get("status") or "not_observable")
                source_type = str(item.get("source_type") or "unknown")
                status_counts[status] += 1
                scope_statuses[scope][status] += 1
                source_counts[source_type] += 1
                structured_items += 1
                row_items.append({
                    "scope": scope,
                    "source_type": source_type,
                    "source_index": item.get("source_index"),
                    "source_date": item.get("source_date") or previous_scope.get("date") or "",
                    "source_text": str(item.get("source_text") or ""),
                    "status": status,
                    "evidence": str(item.get("evidence") or ""),
                })
        eligible_reviews += int(row_eligible)
        structured_reviews += int(bool(row_items))
        if row_items:
            recent.append({
                "review_date": str(row.date),
                "schema_version": int(metrics.get("retrospect_schema_version") or 0),
                "items": row_items,
            })

    observed = sum(status_counts[key] for key in OBSERVED_FEEDBACK_STATUSES)
    positive = sum(status_counts[key] for key in POSITIVE_FEEDBACK_STATUSES)
    negative = sum(status_counts[key] for key in NEGATIVE_FEEDBACK_STATUSES)
    partial = status_counts["partial"]

    def scope_payload(scope: str) -> dict:
        counts = scope_statuses[scope]
        scope_observed = sum(counts[key] for key in OBSERVED_FEEDBACK_STATUSES)
        scope_positive = sum(counts[key] for key in POSITIVE_FEEDBACK_STATUSES)
        scope_negative = sum(counts[key] for key in NEGATIVE_FEEDBACK_STATUSES)
        return {
            "scope": scope,
            "status_counts": dict(counts),
            "observed_count": scope_observed,
            "positive_rate_pct": _pct(scope_positive, scope_observed),
            "negative_rate_pct": _pct(scope_negative, scope_observed),
        }

    return {
        "start_date": str(start_date),
        "end_date": str(end_date),
        "review_count": len(rows),
        "eligible_review_count": eligible_reviews,
        "structured_review_count": structured_reviews,
        "expected_item_count": expected_items,
        "structured_item_count": structured_items,
        "trace_coverage_pct": _pct(min(structured_items, expected_items), expected_items),
        "observed_count": observed,
        "positive_count": positive,
        "partial_count": partial,
        "negative_count": negative,
        "positive_rate_pct": _pct(positive, observed),
        "negative_rate_pct": _pct(negative, observed),
        "status_counts": dict(status_counts),
        "source_counts": dict(source_counts),
        "scopes": [scope_payload("tracking_review"), scope_payload("live_review")],
        "readiness": _feedback_readiness(observed),
        "recent": list(reversed(recent[-20:])),
        "methodology": (
            "Only schema-v3 structured evaluations are counted. Historical prose is not "
            "classified by keyword. Positive feedback is process evidence, not proof of return improvement."
        ),
    }


def _nav_summary(db: Session, start_date: date, end_date: date) -> list[dict]:
    rows = (
        db.query(TrackerDailyNav)
        .filter(TrackerDailyNav.trade_date >= start_date, TrackerDailyNav.trade_date <= end_date)
        .order_by(TrackerDailyNav.strategy_version.asc(), TrackerDailyNav.trade_date.asc())
        .all()
    )
    groups = defaultdict(list)
    for row in rows:
        groups[row.strategy_version].append(row)
    items = []
    for version, values in groups.items():
        first = values[0]
        last = values[-1]
        observed_change = None
        complete = lambda row: row.data_quality == "ok" and not row.price_missing_count
        trusted = [row for row in values if complete(row)]
        if len(values) >= 2 and len(trusted) == len(values) and first.net_nav:
            observed_change = round((last.net_nav / first.net_nav - 1.0) * 100.0, 3)
        items.append({
            "strategy_version": version,
            "row_count": len(values),
            "first_date": str(first.trade_date),
            "last_date": str(last.trade_date),
            "first_net_nav": first.net_nav if complete(first) else None,
            "latest_net_nav": last.net_nav if complete(last) else None,
            "latest_benchmark_nav": last.benchmark_nav,
            "observed_net_change_pct": observed_change,
            "latest_excess_daily_return_pct": last.excess_daily_return_pct if complete(last) else None,
            "max_drawdown_pct": min((float(row.drawdown_pct) for row in trusted if row.drawdown_pct is not None), default=None),
            "period_complete": len(trusted) == len(values),
            # Each NAV row stores cumulative costs, not that day's incremental cost.
            "estimated_cost_pct": round(float(last.estimated_cost_pct or 0), 4),
            "estimated_cost_basis": "cumulative_as_of_last_date",
            "accounting_coverage": nav_accounting_coverage(last),
            "quality_counts": dict(Counter(row.data_quality or "unknown" for row in values)),
            "series": [
                {
                    "date": str(row.trade_date),
                    "net_nav": row.net_nav if complete(row) else None,
                    "known_net_nav_subtotal": row.net_nav if not complete(row) else None,
                    "benchmark_nav": row.benchmark_nav,
                    "drawdown_pct": row.drawdown_pct if complete(row) else None,
                    "data_quality": row.data_quality,
                }
                for row in values
            ],
        })
    return items


def strategy_period_report(
    db: Session,
    *,
    period: str = "monthly",
    top_k: int = 20,
    window: int = 5,
) -> dict:
    if period not in {"weekly", "monthly"}:
        raise ValueError("period must be weekly or monthly")
    period_days = 7 if period == "weekly" else 30
    end_date = local_today()
    start_date = end_date - timedelta(days=period_days - 1)
    experiments = strategy_experiment_dashboard(
        db, days=period_days, top_k=top_k, window=window,
    )
    feedback = retrospect_feedback_summary(db, days=period_days, end_date=end_date)
    nav = _nav_summary(db, start_date, end_date)
    current_version = tracker_position_strategy_version()
    current_cohort = next(
        (
            item for item in experiments.get("strategy_version", [])
            if item.get("cohort") == current_version
        ),
        None,
    )
    selection_ready = [
        item for item in experiments["selection"]["items"]
        if item["readiness"]["level"] == "decision_ready"
    ]
    blockers = []
    if not selection_ready:
        blockers.append("No candidate ranking variant has reached the decision gate.")
    if not current_cohort or current_cohort.get("measured_count", 0) < 40:
        blockers.append("The current forward strategy has fewer than 40 measured closed lifecycles.")
    if feedback["readiness"]["level"] not in {"exploratory", "decision_ready"}:
        blockers.append("Structured retrospective feedback has fewer than 20 observed items.")
    return {
        "period": period,
        "start_date": str(start_date),
        "end_date": str(end_date),
        "current_strategy_version": current_version,
        "nav": nav,
        "experiments": experiments,
        "feedback": feedback,
        "decision": {
            "status": "manual_review" if not blockers else "collect_data",
            "blockers": blockers,
            "automatic_promotion": False,
            "rule": "A strategy change requires a new version and forward-only validation.",
        },
    }
