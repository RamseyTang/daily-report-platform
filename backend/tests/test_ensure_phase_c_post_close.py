"""Tests for post-close Phase C auto-queue (ensure_post_close_phase_c_task)."""

from datetime import date

import pytest


def _seed_ready_day(db, review_date: date):
    from app.models.analysis import AnalysisRun
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot

    run = AnalysisRun(
        run_date=review_date,
        status="completed",
        trigger="test+phase_b",
        market_snapshot_date=review_date,
    )
    db.add(run)
    db.flush()
    db.add(
        StockSnapshot(
            date=review_date,
            code="600000",
            name="测试股",
            price=10.0,
            change_pct=1.0,
            volume=100,
            is_final=True,
        )
    )
    db.add(
        StockKline(
            code="600000",
            name="测试股",
            date=review_date,
            year=review_date.year,
            close=10.0,
            adjustment_basis="unadjusted",
            source_dataset_version="test",
            is_active=True,
        )
    )
    db.commit()
    return run


def test_ensure_creates_phase_c_task(app_module, db, monkeypatch):
    from app.services import manual_ai_service as mas

    review_date = date(2026, 5, 21)
    run = _seed_ready_day(db, review_date)
    monkeypatch.setattr(mas, "is_trading_day_safe", lambda d: True, raising=False)
    # build_phase_c_input uses is_trading_day_safe from trading_dates; patch there too
    import app.utils.trading_dates as td

    monkeypatch.setattr(td, "is_trading_day_safe", lambda d: True)

    # Avoid heavy audits failing the input build in unit tests
    monkeypatch.setattr(
        "app.services.phase_c_service.check_review_data_quality",
        lambda db, review_date, run_id: {
            "valid": True,
            "issues": [],
            "run_id": run.id,
            "snapshot_count": 1,
        },
    )
    monkeypatch.setattr(
        "app.services.trigger_execution_audit.run_trigger_execution_audit",
        lambda *a, **k: {},
    )
    monkeypatch.setattr(
        "app.services.candidate_shadow_experiments.record_candidate_counterfactual_audit",
        lambda *a, **k: {},
    )
    monkeypatch.setattr(
        mas,
        "_position_review_items",
        lambda *a, **k: [],
        raising=False,
    )
    # build_phase_c_input imports _position_review_items from phase_c_service
    monkeypatch.setattr(
        "app.services.phase_c_service._position_review_items",
        lambda *a, **k: [],
    )

    first = mas.ensure_post_close_phase_c_task(
        db, review_date=review_date, run_id=run.id, reason="test"
    )
    assert first["status"] == "created"
    assert first.get("task_id")

    second = mas.ensure_post_close_phase_c_task(
        db, review_date=review_date, run_id=run.id, reason="test"
    )
    assert second["status"] == "reused"
    assert second["task_id"] == first["task_id"]


def test_ensure_skips_when_retrospect_exists(app_module, db, monkeypatch):
    from app.models.daily_retrospect import DailyRetrospect
    from app.services import manual_ai_service as mas
    import app.utils.trading_dates as td

    review_date = date(2026, 5, 22)
    run = _seed_ready_day(db, review_date)
    db.add(
        DailyRetrospect(
            date=review_date,
            run_id=run.id,
            verdict="已有复盘",
            highlights="[]",
            lessons="[]",
            tomorrow_focus="[]",
            metrics_json="{}",
            ai_model_name="manual",
        )
    )
    db.commit()
    monkeypatch.setattr(td, "is_trading_day_safe", lambda d: True)

    res = mas.ensure_post_close_phase_c_task(
        db, review_date=review_date, run_id=run.id, reason="test"
    )
    assert res["status"] == "already_done"


def test_ensure_soft_skips_bad_data(app_module, db, monkeypatch):
    from app.services import manual_ai_service as mas
    import app.utils.trading_dates as td

    review_date = date(2026, 5, 25)  # may or may not be trading; force True then fail quality
    monkeypatch.setattr(td, "is_trading_day_safe", lambda d: True)
    monkeypatch.setattr(
        mas,
        "build_phase_c_input",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("复盘数据不完整")),
    )

    res = mas.ensure_post_close_phase_c_task(db, review_date=review_date, reason="test")
    assert res["status"] == "skipped"
    assert "data_incomplete" in res["detail"]
