from datetime import date


def test_manual_outcomes_keep_manual_model_attribution(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.pipeline.persistence import (
        MANUAL_OUTCOME_MODEL_NAME,
        _save_recommendations,
    )

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    _save_recommendations(
        db,
        run.id,
        {
            "buy_recommendations": [
                {
                    "code": "000001",
                    "name": "测试股票",
                    "reason": "手动分析候选",
                    "candidate_status": "accepted",
                    "watchlist_item_id": "watch-manual-1",
                }
            ]
        },
        {
            "hold_reviews": [],
            "reduce_recommendations": [],
            "sell_recommendations": [],
        },
        rec_date=run.run_date,
        snapshot={"000001": {"price": 10.0}},
        sector_lookup=lambda code, name: "测试行业",
        model_name_override=MANUAL_OUTCOME_MODEL_NAME,
    )

    outcome = db.query(RecommendationOutcome).filter_by(run_id=run.id, code="000001").one()
    assert outcome.model_name == MANUAL_OUTCOME_MODEL_NAME
