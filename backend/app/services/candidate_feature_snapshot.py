"""Persist the exact candidate inputs used by one decision run."""

import json
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun
from app.models.strategy_metrics import CandidateFeatureBatch, CandidateFeatureSnapshot


def _json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def feature_set_version_for_health(health: dict) -> str:
    mode = str((health or {}).get("ranking_mode") or "unavailable")
    if mode == "remote_enriched":
        return "remote_enriched_v1"
    if mode == "local_uniform_fallback":
        return "local_uniform_v1"
    return "factor_unavailable_v1"


def _as_date(value) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def persist_candidate_feature_snapshot(
    db: Session,
    *,
    run_id: int,
    market_date,
    candidate_pool: list[dict],
    health: dict,
) -> dict:
    """Idempotently freeze one run's candidate ranking evidence."""
    run = db.get(AnalysisRun, run_id)
    market_dt = _as_date(market_date)
    mode = str((health or {}).get("ranking_mode") or "unavailable")
    feature_version = feature_set_version_for_health(health)
    quality = str((health or {}).get("status") or "unknown")
    health_json = _json_dumps(health or {})

    batch = (
        db.query(CandidateFeatureBatch)
        .filter(CandidateFeatureBatch.run_id == run_id)
        .first()
    )
    if not batch:
        batch = CandidateFeatureBatch(run_id=run_id)
        db.add(batch)
    batch.market_date = market_dt
    batch.strategy_base_version = str(getattr(run, "strategy_version", "") or "")
    batch.feature_set_version = feature_version
    batch.ranking_mode = mode
    batch.candidate_count = len(candidate_pool or [])
    batch.factor_full_count = int((health or {}).get("factor_full") or 0)
    batch.remote_complete_count = int((health or {}).get("remote_complete_count") or 0)
    batch.data_quality = quality
    batch.health_json = health_json

    existing = {
        row.code: row
        for row in db.query(CandidateFeatureSnapshot)
        .filter(CandidateFeatureSnapshot.run_id == run_id)
        .all()
    }
    seen = set()
    for item in candidate_pool or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        seen.add(code)
        factor = item.get("factor") if isinstance(item.get("factor"), dict) else {}
        data_quality = str(factor.get("data_quality") or "missing")
        forced = bool(item.get("forced"))
        eligibility = (
            "forced_degraded" if forced and data_quality != "full"
            else "forced_full" if forced
            else "eligible_full" if data_quality == "full"
            else "eligible_degraded"
        )
        row = existing.get(code)
        if not row:
            row = CandidateFeatureSnapshot(run_id=run_id, code=code)
            db.add(row)
        row.market_date = market_dt
        row.name = str(item.get("name") or "")[:50]
        row.rank = int(item.get("rank") or 0)
        row.candidate_score = item.get("candidate_score")
        row.selected_for_decision = True
        row.forced = forced
        row.eligibility_status = eligibility
        row.feature_set_version = feature_version
        row.ranking_mode = mode
        row.data_quality = data_quality
        row.snapshot_json = _json_dumps({
            key: item.get(key)
            for key in (
                "price", "change_pct", "turnover", "mkt_cap_yi", "pe", "pb",
                "high_52w", "low_52w", "industry", "size_bucket", "event_bucket",
            )
        })
        row.factor_json = _json_dumps(factor)
        row.reasons_json = _json_dumps({
            "candidate_reasons": item.get("candidate_reasons") or [],
            "valuation_flags": item.get("valuation_flags") or [],
        })

    for code, row in existing.items():
        if code not in seen:
            db.delete(row)
    db.flush()
    return {
        "run_id": run_id,
        "market_date": str(market_dt) if market_dt else "",
        "feature_set_version": feature_version,
        "ranking_mode": mode,
        "candidate_count": len(seen),
        "data_quality": quality,
    }
