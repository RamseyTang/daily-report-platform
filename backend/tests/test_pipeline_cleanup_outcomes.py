from datetime import date


def test_cleanup_today_analysis_deletes_outcomes(app_module, db, tmp_path, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.pipeline import cleanup

    monkeypatch.setattr(cleanup.settings, "DATA_DIR", str(tmp_path))

    run_date = date(2026, 1, 15)
    run = AnalysisRun(run_date=run_date, status="completed", trigger="test")
    db.add(run)
    db.flush()
    run_id = run.id
    db.add(RecommendationOutcome(
        run_id=run_id,
        code="000001",
        name="平安银行",
        rec_type="buy",
        rec_date=run_date,
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
    ))
    db.commit()

    cleanup.cleanup_today_analysis(db, run_date)

    assert db.query(AnalysisRun).filter_by(id=run_id).count() == 0
    assert db.query(RecommendationOutcome).filter_by(run_id=run_id).count() == 0


def test_delete_run_deletes_outcomes(client, db, auth_headers):
    from app.models.analysis import AnalysisRun
    from app.models.recommendation_outcome import RecommendationOutcome

    run_date = date(2026, 1, 16)
    run = AnalysisRun(run_date=run_date, status="completed", trigger="test")
    db.add(run)
    db.flush()
    db.add(RecommendationOutcome(
        run_id=run.id,
        code="000002",
        name="万科A",
        rec_type="buy",
        rec_date=run_date,
        entry_price=9.0,
        execution_status="pending",
        candidate_status="accepted",
    ))
    db.commit()

    resp = client.delete(f"/api/pipeline/runs/{run.id}", headers=auth_headers)

    assert resp.status_code == 200
    assert db.query(RecommendationOutcome).filter_by(run_id=run.id).count() == 0


def test_delete_run_keeps_shared_market_snapshot_used_by_other_run(client, db, auth_headers):
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import DailyIndex, StockSnapshot

    review_date = date(2026, 6, 12)
    friday_run = AnalysisRun(
        run_date=review_date,
        market_snapshot_date=review_date,
        status="completed",
        trigger="friday",
    )
    weekend_run = AnalysisRun(
        run_date=date(2026, 6, 14),
        market_snapshot_date=review_date,
        status="completed",
        trigger="weekend",
    )
    db.add_all([friday_run, weekend_run])
    db.flush()
    db.add(DailyIndex(date=review_date, index_name="上证指数", price=3000.0, change_pct=1.0))
    db.add(StockSnapshot(date=review_date, code="600000", name="浦发银行", price=10.0, change_pct=1.0))
    db.commit()

    resp = client.delete(f"/api/pipeline/runs/{weekend_run.id}", headers=auth_headers)

    assert resp.status_code == 200
    assert db.query(AnalysisRun).filter_by(id=friday_run.id).count() == 1
    assert db.query(StockSnapshot).filter_by(date=review_date, code="600000").count() == 1
    assert db.query(DailyIndex).filter_by(date=review_date, index_name="上证指数").count() == 1
