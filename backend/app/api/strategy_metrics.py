"""Strategy measurement APIs and isolated, non-trading research journal operations."""

import json

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from app.config import tracker_position_strategy_version
from app.database import get_db
from app.models.strategy_metrics import (
    CandidateCounterfactualOutcome,
    CandidateFeatureBatch,
    CandidateFeatureSnapshot,
    CandidateShadowScore,
    TrackerDailyNav,
)
from app.services.strategy_experiments import strategy_experiment_dashboard
from app.services.candidate_shadow_experiments import counterfactual_measurement
from app.services.strategy_reporting import retrospect_feedback_summary, strategy_period_report
from app.services.tracker_nav import nav_payload
from app.utils.auth import require_admin


router = APIRouter(
    prefix="/api/strategy-metrics",
    tags=["Strategy Metrics"],
    dependencies=[Depends(require_admin)],
)


class ResearchWatchUpdate(BaseModel):
    expected_revision: int = Field(ge=0, strict=True)
    artifact: dict


class ResearchWatchEvidence(BaseModel):
    expected_revision: int = Field(ge=0, strict=True)
    request_id: str = Field(min_length=1, max_length=128)
    owner: str
    note: str
    sources: list[dict]
    scope_evidence: dict | None = None


class ResearchWatchScope(BaseModel):
    expected_revision: int = Field(ge=0, strict=True)
    request_id: str = Field(min_length=1, max_length=128)
    owner: str
    reason: str
    profile: str
    target_market_date: str | None = None


class ResearchWatchCloseCollection(BaseModel):
    expected_revision: int = Field(ge=0, strict=True)
    request_id: str = Field(min_length=1, max_length=128)
    owner: str


class ResearchWatchReview(BaseModel):
    expected_revision: int = Field(ge=0, strict=True)
    request_id: str = Field(min_length=1, max_length=128)
    attempt_token: str
    reviewer: str
    decision: str
    reason: str
    available_at: str | None = None
    valid_until: str | None = None
    resolution: dict | None = None


def _research_operation(operation, task_id, body):
    from app.services.research_watch_store import RevisionConflict
    try:
        return operation(task_id, body.model_dump())
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post('/research-watch/tasks/{task_id}/evidence')
def research_watch_evidence(task_id: str, body: ResearchWatchEvidence):
    from app.services.research_watch_store import submit_evidence
    return _research_operation(submit_evidence, task_id, body)


@router.post('/research-watch/tasks/{task_id}/review')
def research_watch_review(task_id: str, body: ResearchWatchReview, db: Session = Depends(get_db)):
    from app.services.research_watch_store import review_evidence
    return _research_operation(lambda task, payload: review_evidence(task, payload, snapshot_db=db), task_id, body)


@router.post('/research-watch/tasks/{task_id}/scope-review')
def research_watch_scope_review(task_id: str, body: ResearchWatchScope):
    from app.services.research_watch_store import review_scope
    return _research_operation(review_scope, task_id, body)


@router.post('/research-watch/tasks/{task_id}/collect-close')
def research_watch_collect_close(task_id: str, body: ResearchWatchCloseCollection, db: Session = Depends(get_db)):
    from app.services.research_watch_store import collect_close_snapshot
    return _research_operation(lambda task, payload: collect_close_snapshot(task, payload, snapshot_db=db), task_id, body)


@router.get('/research-funnel')
def research_funnel_status(limit: int = Query(30, ge=1, le=100), db: Session = Depends(get_db)):
    from app.services.research_decision_contract import research_funnel
    return research_funnel(db, limit=limit)


@router.get('/factor-source-receipts/{receipt_id}')
def factor_source_receipt(receipt_id: int, code: str | None = Query(None, min_length=6, max_length=10), db: Session = Depends(get_db)):
    from app.models.factor import FactorSourceReceipt
    row = db.get(FactorSourceReceipt, receipt_id)
    if row is None:
        raise HTTPException(404, 'Source receipt not found')
    payload = json.loads(row.payload_json)
    sources = payload.pop('sources', {})
    if code is not None:
        if code not in sources:
            raise HTTPException(404, 'Code not present in source receipt')
        payload['sources'] = {code: sources[code]}
    else:
        payload['source_status'] = {c: r.get('remote_status') or {} for c, r in sources.items()}
    return dict(payload, receipt_id=row.id, execution_allowed=False)


@router.get('/research-watch')
def research_watch():
    from app.services.research_watch_store import load_queue
    return load_queue()


@router.get('/research-watch/revisions')
def research_watch_revisions():
    from app.services.research_watch_store import list_revisions
    return {'items': list_revisions(), 'execution_allowed': False}


@router.put('/research-watch')
def research_watch_update(body: ResearchWatchUpdate):
    from app.services.research_watch_store import save_revision, RevisionConflict
    try:
        return save_revision(body.artifact, body.expected_revision)
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail='Invalid research queue artifact') from exc


@router.post('/research-watch/recover')
def research_watch_recover():
    from app.services.research_watch_store import recover_quotes
    return recover_quotes()


@router.get("/research-observer")
def research_observer_status():
    from app.config import settings
    from app.services.research_observer import observer_status, ROOT
    from app.services.strategy_recovery import forward_recovery_summary
    return {"enabled": settings.RESEARCH_OBSERVER_ENABLED, **observer_status(),
            "forward_recovery": forward_recovery_summary(ROOT)}


@router.get("/nav")
def list_tracker_nav(
    strategy_version: str = Query("current"),
    limit: int = Query(120, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    version = tracker_position_strategy_version() if strategy_version == "current" else strategy_version
    query = db.query(TrackerDailyNav)
    if version and version != "all":
        query = query.filter(TrackerDailyNav.strategy_version == version)
    rows = query.order_by(TrackerDailyNav.trade_date.desc()).limit(limit).all()
    return {
        "strategy_version": version,
        "count": len(rows),
        "items": [nav_payload(row) for row in reversed(rows)],
    }


@router.get("/candidate-features")
def candidate_features(
    run_id: int,
    include_factors: bool = False,
    db: Session = Depends(get_db),
):
    batch = (
        db.query(CandidateFeatureBatch)
        .filter(CandidateFeatureBatch.run_id == run_id)
        .first()
    )
    rows = (
        db.query(CandidateFeatureSnapshot)
        .filter(CandidateFeatureSnapshot.run_id == run_id)
        .order_by(CandidateFeatureSnapshot.rank.asc())
        .all()
    )
    batch_payload = None
    if batch:
        batch_payload = {
            "run_id": batch.run_id,
            "market_date": str(batch.market_date) if batch.market_date else "",
            "strategy_base_version": batch.strategy_base_version or "",
            "feature_set_version": batch.feature_set_version,
            "ranking_mode": batch.ranking_mode,
            "candidate_count": batch.candidate_count,
            "factor_full_count": batch.factor_full_count,
            "remote_complete_count": batch.remote_complete_count,
            "data_quality": batch.data_quality,
            "health": json.loads(batch.health_json or "{}"),
        }
    return {
        "batch": batch_payload,
        "count": len(rows),
        "items": [
            {
                "code": row.code,
                "name": row.name or "",
                "rank": row.rank,
                "candidate_score": row.candidate_score,
                "selected_for_decision": bool(row.selected_for_decision),
                "forced": bool(row.forced),
                "eligibility_status": row.eligibility_status,
                "feature_set_version": row.feature_set_version,
                "ranking_mode": row.ranking_mode,
                "data_quality": row.data_quality,
                "snapshot": json.loads(row.snapshot_json or "{}"),
                "reasons": json.loads(row.reasons_json or "{}"),
                **({"factor": json.loads(row.factor_json or "{}")} if include_factors else {}),
            }
            for row in rows
        ],
    }


@router.get("/candidate-shadow")
def candidate_shadow(
    run_id: int,
    include_components: bool = False,
    db: Session = Depends(get_db),
):
    scores = (
        db.query(CandidateShadowScore)
        .filter(CandidateShadowScore.run_id == run_id)
        .order_by(CandidateShadowScore.variant.asc(), CandidateShadowScore.rank.asc())
        .all()
    )
    outcomes = {
        row.code: row
        for row in db.query(CandidateCounterfactualOutcome)
        .filter(CandidateCounterfactualOutcome.run_id == run_id)
        .all()
    }
    return {
        "run_id": run_id,
        "count": len(scores),
        "production_ranking_unchanged": True,
        "items": [
            {
                "code": row.code,
                "name": row.name or "",
                "variant": row.variant,
                "score": row.score,
                "rank": row.rank,
                "actual_rank": row.actual_rank,
                "forced": bool(row.forced),
                "feature_set_version": row.feature_set_version,
                "config": json.loads(row.config_json or "{}"),
                **({"components": json.loads(row.components_json or "{}")} if include_components else {}),
                "outcome": _counterfactual_payload(outcomes.get(row.code)),
            }
            for row in scores
        ],
    }


def _counterfactual_payload(row):
    if not row:
        return None
    return {
        "market_date": str(row.market_date),
        "entry_price": row.entry_price,
        "entry_price_source": row.entry_price_source,
        "pnl_1d": row.pnl_1d,
        "pnl_3d": row.pnl_3d,
        "pnl_5d": row.pnl_5d,
        "pnl_10d": row.pnl_10d,
        "excess_1d": row.excess_1d,
        "excess_3d": row.excess_3d,
        "excess_5d": row.excess_5d,
        "excess_10d": row.excess_10d,
        "benchmark_name": row.benchmark_name,
        "benchmark_quality": row.benchmark_quality,
        "data_quality": row.data_quality,
        "measurement": counterfactual_measurement(row),
        "execution_claimed": False,
    }


@router.get("/experiments")
def strategy_experiments(
    days: int = Query(120, ge=10, le=1000),
    top_k: int = Query(20, ge=1, le=100),
    window: int = Query(5),
    db: Session = Depends(get_db),
):
    if window not in (1, 3, 5, 10):
        raise HTTPException(status_code=422, detail="window must be one of 1, 3, 5, 10")
    return strategy_experiment_dashboard(db, days=days, top_k=top_k, window=window)


@router.get("/timing-shadow")
def timing_shadow(
    days: int = Query(120, ge=10, le=365),
    limit: int = Query(500, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    from app.services.timing_shadow_experiments import timing_shadow_dashboard

    return timing_shadow_dashboard(db, days=days, limit=limit)


@router.get("/feedback")
def strategy_feedback(
    days: int = Query(90, ge=7, le=1000),
    db: Session = Depends(get_db),
):
    return retrospect_feedback_summary(db, days=days)


@router.get("/report")
def strategy_report(
    period: str = Query("monthly"),
    top_k: int = Query(20, ge=1, le=100),
    window: int = Query(5),
    db: Session = Depends(get_db),
):
    if period not in ("weekly", "monthly"):
        raise HTTPException(status_code=422, detail="period must be weekly or monthly")
    if window not in (1, 3, 5, 10):
        raise HTTPException(status_code=422, detail="window must be one of 1, 3, 5, 10")
    return strategy_period_report(db, period=period, top_k=top_k, window=window)

@router.get("/shadow-portfolios")
def shadow_portfolios(db: Session = Depends(get_db)):
    """组合级影子对照（portfolio-shadow-v1，只读；重放由日K同步后自动触发或 CLI 执行）。"""
    from app.services.shadow_portfolios import report, summary_line

    return {**report(db), "summary_line": summary_line(db)}
