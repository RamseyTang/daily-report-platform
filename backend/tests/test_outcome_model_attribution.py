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


def test_outcome_never_uses_payload_price_when_target_snapshot_is_missing(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.pipeline.persistence import _save_recommendations

    run_date = date(2026, 7, 16)
    run = AnalysisRun(run_date=run_date, status="completed", trigger="test")
    db.add(run)
    db.commit()
    db.refresh(run)

    _save_recommendations(
        db,
        run.id,
        {"buy_recommendations": [{
            "code": "NOQUOTE1", "name": "缺快照", "entry_price": 88.8,
            "exit_price": 99.9, "candidate_status": "accepted",
        }]},
        {"hold_reviews": [], "reduce_recommendations": [], "sell_recommendations": []},
        rec_date=run_date,
        snapshot={"NOQUOTE1": {"price": 11.1}},
    )

    outcome = db.query(RecommendationOutcome).filter_by(run_id=run.id, code="NOQUOTE1").one()
    assert outcome.entry_price is None
    assert outcome.evaluation_price_source == "missing_target_snapshot"
    assert "missing_target_snapshot" in outcome.note


def test_outcome_uses_persisted_target_snapshot_not_payload_price(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import StockSnapshot
    from app.services.pipeline.persistence import _save_recommendations

    run_date = date(2026, 7, 17)
    run = AnalysisRun(run_date=run_date, status="completed", trigger="test")
    db.add_all([
        run,
        StockSnapshot(date=run_date, code="DBQUOTE1", name="已落库", price=10.2),
    ])
    db.commit()
    db.refresh(run)

    _save_recommendations(
        db,
        run.id,
        {"buy_recommendations": [{
            "code": "DBQUOTE1", "name": "已落库", "entry_price": 88.8,
            "candidate_status": "accepted",
        }]},
        {"hold_reviews": [], "reduce_recommendations": [], "sell_recommendations": []},
        rec_date=run_date,
        snapshot={"DBQUOTE1": {"price": 11.1}},
    )

    outcome = db.query(RecommendationOutcome).filter_by(run_id=run.id, code="DBQUOTE1").one()
    assert outcome.entry_price == 10.2


def test_outcome_theses_extracts_serenity_lifecycle(app_module, db, client):
    from app.models.analysis import AnalysisRun
    from app.services.pipeline.persistence import _save_recommendations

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
                    "code": "000002",
                    "name": "生命周期测试",
                    "reason": "订单验证带来催化",
                    "position_size": "轻仓5%",
                    "holding_type": "短线",
                    "target_price": 12.0,
                    "stop_loss": 9.0,
                    "trigger_condition": "放量突破10.5",
                    "invalidate_condition": "跌破9元或订单证伪",
                    "candidate_status": "accepted",
                    "watchlist_item_id": "watch-thesis-1",
                    "serenity_thesis": {
                        "evidence_level": "S1",
                        "bottleneck_type": "订单验证",
                        "beneficiary_path": "公告订单 -> 产能利用率 -> A股公司业绩弹性",
                        "counter_evidence": "订单取消或毛利率下滑",
                        "tradability": "只在突破后观察",
                    },
                }
            ]
        },
        {
            "hold_reviews": [],
            "reduce_recommendations": [],
            "sell_recommendations": [],
        },
        rec_date=run.run_date,
        snapshot={"000002": {"price": 10.0}},
        sector_lookup=lambda code, name: "测试行业",
    )

    resp = client.get("/api/outcome/theses", params={"days": 30})

    assert resp.status_code == 200
    item = resp.json()["data"]["items"][0]
    assert item["code"] == "000002"
    assert item["status"] == "watching"
    assert item["thesis"]["evidence_level"] == "S1"
    assert item["thesis"]["bottleneck_type"] == "订单验证"
    assert item["trigger_condition"] == "放量突破10.5"
    assert item["open_questions"] == []


def test_review_persistence_keeps_one_effective_action_per_stock(app_module, db):
    import json
    from app.models.analysis import AnalysisRun
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.stock_analysis import Recommendation
    from app.services.pipeline.persistence import _save_recommendations

    run = AnalysisRun(run_date=date.today(), status="completed", trigger="manual")
    db.add(run)
    db.commit()
    db.refresh(run)

    _save_recommendations(
        db,
        run.id,
        {"buy_recommendations": []},
        {
            "hold_reviews": [{
                "code": "000010", "name": "动作唯一", "action": "继续观察",
                "thesis_validation": "基本逻辑仍在",
            }],
            "reduce_recommendations": [{
                "code": "000010", "name": "动作唯一", "reduce_reason": "先减仓",
            }],
            "sell_recommendations": [{
                "code": "000010", "name": "动作唯一", "exit_reason": "最终卖出",
            }],
        },
        rec_date=run.run_date,
        snapshot={"000010": {"price": 10.0}},
    )

    outcomes = db.query(RecommendationOutcome).filter_by(run_id=run.id, code="000010").all()
    recs = db.query(Recommendation).filter_by(run_id=run.id, code="000010").all()
    assert [x.rec_type for x in outcomes] == ["sell"]
    assert [x.rec_type for x in recs] == ["sell"]
    payload = json.loads(recs[0].rec_json)
    assert payload["holding_assessment"]["thesis_validation"] == "基本逻辑仍在"


def test_outcome_win_rate_is_direction_adjusted(app_module, db, client):
    from app.models.recommendation_outcome import RecommendationOutcome

    db.query(RecommendationOutcome).delete()
    db.add_all([
        RecommendationOutcome(
            code="BUY001", name="买入正确", rec_type="buy", rec_date=date.today(),
            execution_status="executed", pnl_10d=5.0,
        ),
        RecommendationOutcome(
            code="SELL01", name="卖出正确", rec_type="sell", rec_date=date.today(),
            execution_status="signal", pnl_10d=-4.0,
        ),
    ])
    db.commit()

    response = client.get("/api/outcome/summary", params={"days": 30})
    data = response.json()["data"]
    by_type = {row["label"]: row for row in data["by_type"]}

    assert data["overall"]["win_rate"]["10d"] == 100.0
    assert data["overall"]["avg_decision_return"]["10d"] == 4.5
    assert by_type["sell"]["win_rate"]["10d"] == 100.0
    assert by_type["sell"]["avg_pnl"]["10d"] == -4.0
    assert by_type["sell"]["avg_decision_return"]["10d"] == 4.0
