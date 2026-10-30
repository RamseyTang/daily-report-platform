import json
from datetime import date, datetime

import pytest


def test_live_risk_guard_blocks_buys_but_not_risk_reducing_actions():
    from app.services.live_risk_guard import build_live_risk_guard
    from app.services.manual_ai_service import TASK_LIVE_ADVICE, _manual_red_light_issues

    guard = build_live_risk_guard(
        {"total_value": 100_000, "cash_pct": 2.0},
        [
            {"code": "600048", "name": "Poly", "market_value": 70_000},
            {"code": "000001", "name": "Other", "market_value": 28_000},
        ],
    )
    assert guard["status"] == "blocked_new_buys"
    assert guard["block_new_buys"] is True
    assert guard["largest_position"]["position_pct"] == 70.0

    input_data = {"state_audit": {"live_account": {"risk_guard": guard}}}
    buy_issues = _manual_red_light_issues(
        TASK_LIVE_ADVICE,
        {"actions": [{"action": "buy", "code": "600000", "quantity": 100}]},
        input_data,
    )
    assert any(item["type"] == "live_buy_blocked_by_portfolio_risk_guard" for item in buy_issues)

    sell_issues = _manual_red_light_issues(
        TASK_LIVE_ADVICE,
        {"actions": [{"action": "sell", "code": "600048", "quantity": 100}]},
        input_data,
    )
    assert not any(item["type"] == "live_buy_blocked_by_portfolio_risk_guard" for item in sell_issues)


def test_candidate_feature_snapshot_is_idempotent(db, app_module, client, auth_headers):
    from app.models.analysis import AnalysisRun
    from app.models.strategy_metrics import CandidateFeatureBatch, CandidateFeatureSnapshot
    from app.services.candidate_feature_snapshot import persist_candidate_feature_snapshot

    run = AnalysisRun(run_date=date(2026, 9, 2), status="manual_waiting", strategy_version="tracker-v2")
    db.add(run)
    db.commit()
    try:
        health = {
            "status": "partial",
            "ranking_mode": "local_uniform_fallback",
            "factor_full": 0,
            "remote_complete_count": 0,
            "checked_at": datetime(2026, 9, 2, 15, 5),
        }
        pool = [{
            "rank": 1,
            "code": "600999",
            "name": "Metric Test",
            "price": 10.0,
            "candidate_score": 8.5,
            "candidate_reasons": ["test", date(2026, 9, 2)],
            "forced": False,
            "factor": {
                "technical_score": 60,
                "data_quality": "partial",
                "factor_date": date(2026, 9, 1),
                "quote_at": datetime(2026, 9, 2, 15, 0),
            },
            "event_bucket": date(2026, 9, 2),
        }]
        first = persist_candidate_feature_snapshot(
            db,
            run_id=run.id,
            market_date=date(2026, 9, 2),
            candidate_pool=pool,
            health=health,
        )
        second = persist_candidate_feature_snapshot(
            db,
            run_id=run.id,
            market_date=date(2026, 9, 2),
            candidate_pool=pool,
            health=health,
        )
        db.commit()

        assert first == second
        assert first["feature_set_version"] == "local_uniform_v1"
        assert db.query(CandidateFeatureBatch).filter_by(run_id=run.id).count() == 1
        rows = db.query(CandidateFeatureSnapshot).filter_by(run_id=run.id).all()
        assert len(rows) == 1
        assert rows[0].eligibility_status == "eligible_degraded"
        factor_json = json.loads(rows[0].factor_json)
        assert factor_json["technical_score"] == 60
        assert factor_json["factor_date"] == "2026-09-01"
        assert factor_json["quote_at"] == "2026-09-02 15:00:00"
        assert json.loads(rows[0].snapshot_json)["event_bucket"] == "2026-09-02"
        assert json.loads(rows[0].reasons_json)["candidate_reasons"][1] == "2026-09-02"
        batch = db.query(CandidateFeatureBatch).filter_by(run_id=run.id).one()
        assert json.loads(batch.health_json)["checked_at"] == "2026-09-02 15:05:00"
        response = client.get(
            "/api/strategy-metrics/candidate-features",
            params={"run_id": run.id, "include_factors": True},
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert response.json()["batch"]["feature_set_version"] == "local_uniform_v1"
        assert response.json()["items"][0]["factor"]["technical_score"] == 60
    finally:
        db.query(CandidateFeatureSnapshot).filter_by(run_id=run.id).delete()
        db.query(CandidateFeatureBatch).filter_by(run_id=run.id).delete()
        db.delete(run)
        db.commit()


def test_net_v1_nav_applies_forward_model_costs(db, app_module, client, auth_headers):
    from app.config import tracker_position_strategy_version
    from app.models.position import Position
    from app.models.snapshot import DailyIndex, StockSnapshot
    from app.models.strategy_metrics import TrackerDailyNav
    from app.services.outcome_backfill import _benchmark_name_for_code
    from app.services.tracker_nav import record_tracker_daily_nav

    strategy_version = tracker_position_strategy_version()
    assert "|net-v1|model_cost_bps_v1|" in strategy_version
    code = "600999"
    entry_date = date(2026, 9, 1)
    target_date = date(2026, 9, 2)
    benchmark_name = _benchmark_name_for_code(code)
    position = Position(
        id="strategy-metric-net-v1-test",
        code=code,
        name="Metric Test",
        entry_price=10.0,
        entry_date=entry_date,
        status="open",
        initial_position_pct=2.0,
        position_size="2%",
        strategy_version=strategy_version,
    )
    snapshot = StockSnapshot(
        date=target_date,
        code=code,
        name="Metric Test",
        price=11.0,
        source="test",
        is_final=True,
    )
    indices = [
        DailyIndex(date=entry_date, index_name=benchmark_name, price=1000.0, change_pct=0.0),
        DailyIndex(date=target_date, index_name=benchmark_name, price=1010.0, change_pct=1.0),
    ]
    db.add_all([position, snapshot, *indices])
    db.commit()
    try:
        rows = record_tracker_daily_nav(db, target_date, run_id=999001)
        db.commit()
        row = next(item for item in rows if item.strategy_version == strategy_version)

        assert row.gross_contribution_pct == pytest.approx(0.2)
        # 2% initial position * (3 bps commission + 5 bps slippage).
        assert row.estimated_cost_pct == pytest.approx(0.0016)
        assert row.net_nav == pytest.approx(100.1984)
        assert row.benchmark_nav == pytest.approx(100.02)
        assert row.open_position_weight_pct == pytest.approx(2.0)
        assert row.cash_weight_pct == pytest.approx(98.0)
        assert row.data_quality == "ok"
        response = client.get(
            "/api/strategy-metrics/nav",
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert response.json()["items"][-1]["net_nav"] == pytest.approx(100.1984)
    finally:
        db.query(TrackerDailyNav).filter_by(strategy_version=strategy_version).delete()
        db.query(StockSnapshot).filter_by(code=code, date=target_date).delete()
        db.query(DailyIndex).filter_by(index_name=benchmark_name).filter(
            DailyIndex.date.in_([entry_date, target_date])
        ).delete(synchronize_session=False)
        db.delete(position)
        db.commit()


def test_candidate_shadow_scores_are_idempotent_and_do_not_change_actual_rank(db, client, auth_headers):
    from app.models.analysis import AnalysisRun
    from app.models.strategy_metrics import CandidateShadowScore
    from app.services.candidate_shadow_experiments import persist_candidate_shadow_scores

    run = AnalysisRun(run_date=date(2026, 8, 31), status="manual_waiting", strategy_version="shadow-test")
    db.add(run)
    db.commit()
    pool = [
        {
            "rank": 1,
            "code": "689901",
            "name": "Shadow A",
            "candidate_score": 12.0,
            "forced": False,
            "factor": {
                "technical_score": 80,
                "money_flow_score": 70,
                "valuation_score": 20,
                "quality_score": 75,
                "composite_score": 72,
                "data_confidence": 90,
                "factor_date": date(2026, 8, 29),
            },
        },
        {
            "rank": 2,
            "code": "689902",
            "name": "Shadow B",
            "candidate_score": 11.0,
            "forced": False,
            "factor": {
                "technical_score": 45,
                "money_flow_score": 48,
                "valuation_score": 90,
                "quality_score": 44,
                "composite_score": 48,
                "data_confidence": 90,
            },
        },
    ]
    local = {
        "689901": {"technical_score": 40, "composite_score": 42, "data_confidence": 80},
        "689902": {"technical_score": 70, "composite_score": 68, "data_confidence": 80},
    }
    health = {"ranking_mode": "remote_enriched", "status": "ok"}
    try:
        first = persist_candidate_shadow_scores(
            db,
            run_id=run.id,
            market_date=date(2026, 8, 31),
            candidate_pool=pool,
            local_factor_map=local,
            production_factor_map={item["code"]: item["factor"] for item in pool},
            health=health,
        )
        second = persist_candidate_shadow_scores(
            db,
            run_id=run.id,
            market_date=date(2026, 8, 31),
            candidate_pool=pool,
            local_factor_map=local,
            production_factor_map={item["code"]: item["factor"] for item in pool},
            health=health,
        )
        db.commit()

        assert first == second
        assert first["row_count"] == 8
        rows = db.query(CandidateShadowScore).filter_by(run_id=run.id).all()
        assert len(rows) == 8
        current = sorted((row.rank, row.code, row.actual_rank) for row in rows if row.variant == "current_v1")
        assert current == [(1, "689901", 1), (2, "689902", 2)]
        local_only = sorted((row.rank, row.code) for row in rows if row.variant == "local_only_v1")
        assert local_only[0][1] == "689902"
        row_a = next(row for row in rows if row.code == "689901" and row.variant == "current_v1")
        assert json.loads(row_a.components_json)["display_factor"]["factor_date"] == "2026-08-29"

        response = client.get(
            "/api/strategy-metrics/candidate-shadow",
            params={"run_id": run.id, "include_components": True},
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert response.json()["production_ranking_unchanged"] is True
        assert response.json()["count"] == 8
    finally:
        db.query(CandidateShadowScore).filter_by(run_id=run.id).delete()
        db.delete(run)
        db.commit()


def test_candidate_counterfactual_uses_frozen_entry_and_final_snapshot(db, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import DailyIndex, StockSnapshot
    from app.models.strategy_metrics import (
        CandidateCounterfactualOutcome,
        CandidateFeatureSnapshot,
    )
    from app.services.candidate_shadow_experiments import backfill_candidate_counterfactual_outcomes
    from app.services.outcome_backfill import _benchmark_name_for_code
    monkeypatch.setattr(
        "app.services.candidate_shadow_experiments.verified_trading_day",
        lambda day: (day.weekday() < 5, "test calendar"),
    )

    market_date = date(2026, 8, 31)
    next_date = date(2026, 9, 1)
    code = "689903"
    benchmark = _benchmark_name_for_code(code)
    run = AnalysisRun(run_date=market_date, status="manual_waiting", strategy_version="counterfactual-test")
    db.add(run)
    db.flush()
    feature = CandidateFeatureSnapshot(
        run_id=run.id,
        market_date=market_date,
        code=code,
        name="Frozen Price",
        rank=1,
        candidate_score=8.0,
        eligibility_status="eligible_full",
        feature_set_version="remote_enriched_v1",
        ranking_mode="remote_enriched",
        data_quality="full",
        snapshot_json=json.dumps({"price": 10.0}),
        factor_json="{}",
        reasons_json="{}",
    )
    db.add_all([
        feature,
        StockSnapshot(
            date=next_date,
            code=code,
            name="Frozen Price",
            price=11.0,
            source="test",
            is_final=True,
        ),
        DailyIndex(date=market_date, index_name=benchmark, price=1000.0, change_pct=0.0),
        DailyIndex(date=next_date, index_name=benchmark, price=1010.0, change_pct=1.0),
    ])
    db.commit()
    try:
        result = backfill_candidate_counterfactual_outcomes(db, as_of_date=next_date)
        db.commit()
        row = db.query(CandidateCounterfactualOutcome).filter_by(run_id=run.id, code=code).one()
        assert result["execution_claimed"] is False
        assert result["scan_policy"] == "missing_incomplete_or_legacy_measurement"
        assert row.entry_price == 10.0
        assert row.entry_price_source == "candidate_reference_calendar_v2"
        assert row.price_1d == 11.0
        assert row.pnl_1d == 10.0
        assert row.benchmark_1d == 1.0
        assert row.excess_1d == 9.0
        assert row.data_quality == "partial"
    finally:
        db.query(CandidateCounterfactualOutcome).filter_by(run_id=run.id).delete()
        db.query(CandidateFeatureSnapshot).filter_by(run_id=run.id).delete()
        db.query(StockSnapshot).filter_by(code=code).delete()
        db.query(DailyIndex).filter_by(index_name=benchmark).filter(
            DailyIndex.date.in_([market_date, next_date])
        ).delete(synchronize_session=False)
        db.delete(run)
        db.commit()


def test_strategy_experiments_group_recorded_entry_horizon_and_exit(db, client, auth_headers):
    from app.models.position import Position
    from app.models.post_exit_outcome import PostExitOutcome

    positions = [
        Position(
            id="strategy-experiment-breakout",
            code="689904",
            status="closed",
            entry_trigger_type="breakout",
            horizon="short",
            exit_reason_category="take_profit",
            realized_pnl=8.0,
            actual_trading_days=5,
            performance_confidence="high",
        ),
        Position(
            id="strategy-experiment-pullback",
            code="689905",
            status="closed",
            entry_trigger_type="pullback",
            horizon="medium",
            exit_reason_category="soft_stop",
            realized_pnl=-3.0,
            actual_trading_days=8,
            premature_exit=True,
            performance_confidence="medium",
        ),
    ]
    post_exit = PostExitOutcome(
        source="tracker_closed",
        source_ref="strategy-experiment-pullback",
        code="689905",
        exit_date=date(2026, 8, 31),
        exit_price=9.0,
        exit_type="soft_stop",
        post_exit_pnl_5d=4.0,
        excess_5d=2.0,
        exit_regret_pct=6.0,
        verdict="stop_too_tight",
    )
    db.add_all([*positions, post_exit])
    db.commit()
    try:
        response = client.get(
            "/api/strategy-metrics/experiments",
            params={"window": 5, "top_k": 20},
            headers=auth_headers,
        )
        assert response.status_code == 200
        payload = response.json()
        entry = {item["cohort"]: item for item in payload["entry_trigger"]}
        assert entry["breakout"]["avg_realized_pnl_pct"] == 8.0
        assert entry["pullback"]["avg_realized_pnl_pct"] == -3.0
        assert entry["breakout"]["readiness"]["level"] == "collect_only"
        assert "strategy_version" in payload
        post = {item["cohort"]: item for item in payload["post_exit"]}
        assert post["soft_stop"]["verdicts"]["stop_too_tight"] == 1
        assert payload["promotion_policy"]["automatic"] is False
    finally:
        db.query(PostExitOutcome).filter_by(source_ref="strategy-experiment-pullback").delete()
        db.query(Position).filter(Position.id.in_([row.id for row in positions])).delete(
            synchronize_session=False
        )
        db.commit()


def test_feedback_evaluation_binds_server_owned_previous_text_and_fills_gaps():
    from app.services.phase_c_service import _normalize_feedback_evaluation

    previous = {
        "date": "2026-08-31",
        "tomorrow_focus": ["核对订单公告", "观察成交量"],
        "lessons": ["避免追高"],
    }
    result = _normalize_feedback_evaluation(
        [
            {
                "source_type": "tomorrow_focus",
                "source_index": 1,
                "status": "fulfilled",
                "evidence": "公告已经披露",
                "source_text": "模型伪造的原文",
            },
            {
                "source_type": "lesson",
                "source_index": 1,
                "status": "repeated",
                "evidence": "仍在高位新增候选",
            },
            {"source_type": "lesson", "source_index": 99, "status": "corrected"},
        ],
        previous,
    )

    assert len(result) == 3
    assert result[0]["source_text"] == "核对订单公告"
    assert result[0]["status"] == "fulfilled"
    assert result[1]["source_text"] == "观察成交量"
    assert result[1]["status"] == "not_observable"
    assert result[2]["source_text"] == "避免追高"
    assert result[2]["status"] == "repeated"


def test_retrospect_feedback_summary_counts_only_structured_v3_rows(db, client, auth_headers):
    from app.models.daily_retrospect import DailyRetrospect
    from app.services.strategy_reporting import retrospect_feedback_summary

    first_date = date(2026, 8, 10)
    second_date = date(2026, 8, 11)
    first = DailyRetrospect(
        date=first_date,
        verdict="legacy prose only",
        metrics_json=json.dumps({
            "retrospect_schema_version": 2,
            "retrospect_sections": {
                "tracking_review": {"tomorrow_focus": ["旧关注"], "lessons": ["旧反思"]},
                "live_review": {"tomorrow_focus": [], "lessons": []},
            },
        }),
    )
    second = DailyRetrospect(
        date=second_date,
        verdict="structured",
        metrics_json=json.dumps({
            "retrospect_schema_version": 3,
            "previous_retrospect_sections": {
                "tracking_review": {
                    "date": str(first_date),
                    "tomorrow_focus": ["旧关注"],
                    "lessons": ["旧反思"],
                },
                "live_review": {"missing_section": True},
            },
            "retrospect_sections": {
                "tracking_review": {
                    "feedback_evaluation": [
                        {
                            "source_type": "tomorrow_focus",
                            "source_index": 1,
                            "source_date": str(first_date),
                            "source_text": "旧关注",
                            "status": "fulfilled",
                            "evidence": "已核验",
                        },
                        {
                            "source_type": "lesson",
                            "source_index": 1,
                            "source_date": str(first_date),
                            "source_text": "旧反思",
                            "status": "repeated",
                            "evidence": "再次发生",
                        },
                    ],
                },
                "live_review": {"feedback_evaluation": []},
            },
        }),
    )
    db.add_all([first, second])
    db.commit()
    try:
        summary = retrospect_feedback_summary(db, days=7, end_date=second_date)
        assert summary["review_count"] == 2
        assert summary["eligible_review_count"] == 1
        assert summary["structured_review_count"] == 1
        assert summary["expected_item_count"] == 2
        assert summary["structured_item_count"] == 2
        assert summary["observed_count"] == 2
        assert summary["positive_count"] == 1
        assert summary["negative_count"] == 1
        assert summary["positive_rate_pct"] == 50.0
        assert summary["readiness"]["level"] == "early"

        report = client.get(
            "/api/strategy-metrics/report",
            params={"period": "weekly", "window": 5, "top_k": 20},
            headers=auth_headers,
        )
        assert report.status_code == 200
        assert report.json()["decision"]["automatic_promotion"] is False
        assert "feedback" in report.json()
        invalid = client.get(
            "/api/strategy-metrics/report",
            params={"period": "quarterly"},
            headers=auth_headers,
        )
        assert invalid.status_code == 422
    finally:
        db.query(DailyRetrospect).filter(DailyRetrospect.date.in_([first_date, second_date])).delete(
            synchronize_session=False
        )
        db.commit()
