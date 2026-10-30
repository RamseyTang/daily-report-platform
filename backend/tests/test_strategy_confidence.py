from datetime import date, timedelta


def test_strategy_version_freezes_model_and_thresholds():
    from app.services.pipeline.persistence import compose_strategy_version

    version = compose_strategy_version("tracker-v2", "manual/codex", 9.0, 8.0)

    assert version == (
        "tracker-v2|manual/codex|h9|m8|net-v1|model_cost_bps_v1|"
        "matched_board_index_v1"
    )


def test_current_strategy_baseline_is_v2(app_module):
    from app.config import settings, tracker_position_strategy_version

    assert settings.STRATEGY_VERSION == "tracker-v2"
    assert tracker_position_strategy_version() == (
        "tracker-v2|net-v1|model_cost_bps_v1|matched_board_index_v1"
    )


def test_outcome_backfill_calculates_verified_benchmark_excess(app_module, db):
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import DailyIndex, StockSnapshot
    from app.services.outcome_backfill import backfill_one

    start = date(2026, 7, 9)
    end = date(2026, 7, 10)
    code = "000901"
    db.query(RecommendationOutcome).filter_by(code=code).delete()
    db.query(StockSnapshot).filter_by(code=code).delete()
    db.query(DailyIndex).filter(
        DailyIndex.index_name == "深证成指",
        DailyIndex.date.in_([start, end]),
    ).delete(synchronize_session=False)
    db.add_all([
        DailyIndex(date=start, index_name="深证成指", price=100.0, change_pct=0.0, is_final=True, source="exchange_fixture"),
        DailyIndex(date=end, index_name="深证成指", price=102.0, change_pct=2.0, is_final=True, source="exchange_fixture"),
        StockSnapshot(date=end, code=code, name="基准测试", price=11.0, is_final=True, source="exchange_fixture"),
    ])
    outcome = RecommendationOutcome(
        code=code,
        name="基准测试",
        rec_type="hold",
        rec_date=start,
        entry_price=10.0,
        execution_status="signal",
    )
    db.add(outcome)
    db.commit()

    assert backfill_one(db, outcome) is True
    db.commit()

    assert outcome.pnl_1d == 10.0
    assert outcome.benchmark_name == "深证成指"
    assert outcome.benchmark_1d == 2.0
    assert outcome.excess_1d == 8.0
    assert outcome.benchmark_quality == "verified"


def test_outcome_backfill_rejects_anomalous_index_jump(app_module, db):
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.snapshot import DailyIndex, StockSnapshot
    from app.services.outcome_backfill import backfill_one

    start = date(2026, 7, 9)
    end = date(2026, 7, 10)
    code = "600901"
    db.query(RecommendationOutcome).filter_by(code=code).delete()
    db.query(StockSnapshot).filter_by(code=code).delete()
    db.query(DailyIndex).filter(
        DailyIndex.index_name == "上证指数",
        DailyIndex.date.in_([start, end]),
    ).delete(synchronize_session=False)
    db.add_all([
        DailyIndex(date=start, index_name="上证指数", price=100.0, change_pct=0.0, is_final=True, source="exchange_fixture"),
        DailyIndex(date=end, index_name="上证指数", price=130.0, change_pct=2.0, is_final=True, source="exchange_fixture"),
        StockSnapshot(date=end, code=code, name="异常基准", price=10.5, is_final=True, source="exchange_fixture"),
    ])
    outcome = RecommendationOutcome(
        code=code,
        name="异常基准",
        rec_type="hold",
        rec_date=start,
        entry_price=10.0,
        execution_status="signal",
    )
    db.add(outcome)
    db.commit()

    backfill_one(db, outcome)
    db.commit()

    assert outcome.pnl_1d == 5.0
    assert outcome.benchmark_1d is None
    assert outcome.excess_1d is None
    assert outcome.benchmark_quality == "anomalous"


def test_confidence_endpoint_compares_reduce_with_no_reduce_shadow(app_module, db, client):
    from app.models.recommendation_outcome import RecommendationOutcome

    version = "test-confidence-v1"
    db.query(RecommendationOutcome).filter_by(strategy_version=version).delete()
    db.add_all([
        RecommendationOutcome(
            code="RED001", name="减仓样本", rec_type="reduce", rec_date=date.today(),
            execution_status="signal", strategy_version=version,
            pnl_5d=10.0, benchmark_5d=2.0, excess_5d=-8.0,
        ),
        RecommendationOutcome(
            code="RED001", name="减仓重复", rec_type="reduce", rec_date=date.today(),
            execution_status="signal", strategy_version=version,
            pnl_5d=4.0, benchmark_5d=1.0, excess_5d=-3.0,
        ),
        RecommendationOutcome(
            code="BUY001", name="买入样本", rec_type="buy", rec_date=date.today(),
            execution_status="executed", strategy_version=version,
            pnl_5d=5.0, benchmark_5d=1.0, excess_5d=4.0,
        ),
    ])
    db.commit()

    response = client.get(
        "/api/outcome/confidence",
        params={"days": 90, "strategy_version": version},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    cohorts = {row["key"]: row for row in data["cohorts"]}
    assert data["raw_samples"] == 3
    assert data["independent_samples"] == 2
    assert cohorts["full"]["metrics"]["5d"]["avg"] == 0.5
    assert cohorts["no_reduce"]["metrics"]["5d"]["avg"] == 4.5
    assert cohorts["buy_only"]["metrics"]["5d"]["avg"] == 5.0
    assert cohorts["full"]["metrics"]["5d"]["excess_avg"] == 0.5
