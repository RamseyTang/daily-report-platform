from datetime import date


def test_cleanup_today_analysis_preserves_audit_and_cancels_active_manual_tasks(app_module, db, tmp_path, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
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
    db.add_all([
        ManualAITask(task_type="pipeline_scoring", run_id=run_id, status="pending"),
        ManualAITask(task_type="pipeline_decision", run_id=run_id, status="submitted"),
        ManualAITask(task_type="live_advice", run_id=run_id, status="applying"),
        ManualAITask(task_type="phase_c", run_id=run_id, status="finalizing"),
        ManualAITask(task_type="stock_analysis", run_id=run_id, status="failed"),
    ])
    db.commit()

    cleanup.cleanup_today_analysis(db, run_date)

    assert db.query(AnalysisRun).filter_by(id=run_id).count() == 1
    assert db.query(RecommendationOutcome).filter_by(run_id=run_id).count() == 1
    assert {
        row.status for row in db.query(ManualAITask).filter_by(run_id=run_id).all()
    } == {"cancelled"}


def test_reanalysis_failure_keeps_previous_completed_run_available(app_module, db, tmp_path, monkeypatch):
    from app.models.analysis import AnalysisRun
    from app.models.kline import StockKline
    from app.models.manual_ai import ManualAITask
    from app.models.snapshot import StockSnapshot
    from app.services.manual_ai_service import build_phase_c_input
    from app.services.pipeline import cleanup

    monkeypatch.setattr(cleanup.settings, "DATA_DIR", str(tmp_path))
    review_date = date(2026, 5, 7)
    completed = AnalysisRun(
        run_date=review_date,
        market_snapshot_date=review_date,
        status="completed",
        trigger="test",
    )
    db.add(completed)
    db.flush()
    db.add(ManualAITask(
        task_type="pipeline_decision",
        run_id=completed.id,
        status="submitted",
    ))
    db.add(StockSnapshot(
        date=review_date,
        code="600000",
        name="测试股",
        price=10.0,
        change_pct=1.0,
        volume=100,
        is_final=True,
    ))
    db.add(StockKline(
        code="600000", name="测试股", date=review_date, year=review_date.year,
        close=10.0, adjustment_basis="unadjusted",
        source_dataset_version="test", is_active=True,
    ))
    db.commit()
    task_id = db.query(ManualAITask.id).filter_by(run_id=completed.id).scalar()

    cleanup.cleanup_today_analysis(db, review_date)
    failed_replacement = AnalysisRun(
        run_date=review_date,
        market_snapshot_date=review_date,
        status="failed",
        trigger="manual",
    )
    db.add(failed_replacement)
    db.commit()

    payload = build_phase_c_input(db, review_date, run_date=review_date)

    assert payload["run_id"] == completed.id
    assert db.get(ManualAITask, task_id).status == "cancelled"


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


def test_delete_run_cancels_pending_manual_task_without_deleting_audit_row(client, db, auth_headers):
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask

    run = AnalysisRun(run_date=date(2026, 1, 16), status="completed", trigger="test")
    db.add(run)
    db.flush()
    task = ManualAITask(task_type="pipeline_decision", run_id=run.id, status="pending")
    db.add(task)
    db.commit()
    task_id = task.id

    resp = client.delete(f"/api/pipeline/runs/{run.id}", headers=auth_headers)

    assert resp.status_code == 200
    db.expire_all()
    retained = db.get(ManualAITask, task_id)
    assert retained.status == "cancelled"
    assert "已删除" in retained.error_msg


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
