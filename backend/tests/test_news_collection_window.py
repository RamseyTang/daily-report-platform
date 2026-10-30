from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun
from app.services.pipeline_service import _news_collection_window


@pytest.fixture
def window_db():
    engine = create_engine("sqlite:///:memory:")
    AnalysisRun.__table__.create(engine)
    with Session(engine) as db:
        yield db
    engine.dispose()


def add_run(db, run_id, status, started_at):
    run = AnalysisRun(
        id=run_id, run_date=datetime(2026, 9, 9).date(),
        status=status, started_at=started_at,
    )
    db.add(run)
    db.flush()
    return run


@pytest.mark.parametrize("status", ["pending", "running", "paused", "cancelled", "failed"])
def test_incomplete_retry_does_not_advance_anchor(window_db, status):
    anchor = datetime(2026, 9, 8, 17)
    add_run(window_db, 133, "completed", anchor)
    add_run(window_db, 134, status, datetime(2026, 9, 9, 17, 31))
    now = datetime(2026, 9, 9, 17, 40)
    current = add_run(window_db, 135, "running", now)

    assert _news_collection_window(window_db, current, now) == (
        anchor - timedelta(minutes=30), now,
    )


def test_only_prior_nonfuture_completed_start_is_used(window_db):
    now = datetime(2026, 9, 9, 17, 40)
    anchor = now - timedelta(days=1)
    add_run(window_db, 130, "completed", anchor)
    add_run(window_db, 131, "completed", anchor - timedelta(hours=1))
    add_run(window_db, 132, "completed", None)
    add_run(window_db, 133, "completed", now + timedelta(minutes=1))
    current = add_run(window_db, 135, "completed", now)
    add_run(window_db, 136, "completed", now - timedelta(minutes=1))

    assert _news_collection_window(window_db, current, now) == (
        anchor - timedelta(minutes=30), now,
    )


@pytest.mark.parametrize("age_hours", [None, 0, 168, 240])
def test_fallback_and_window_boundaries(window_db, age_hours):
    now = datetime(2026, 9, 9, 17, 40)
    if age_hours is not None:
        add_run(window_db, 133, "completed", now - timedelta(hours=age_hours))
    add_run(window_db, 134, "failed", now - timedelta(minutes=9))
    current = add_run(window_db, 135, "running", now)
    expected = (
        now - timedelta(hours=72) if age_hours is None
        else max(now - timedelta(hours=age_hours, minutes=30), now - timedelta(days=7))
    )

    assert _news_collection_window(window_db, current, now) == (expected, now)
