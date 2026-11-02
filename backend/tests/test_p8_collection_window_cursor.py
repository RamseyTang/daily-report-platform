"""p8-2: collection window continuous from last collect end (no daytime gap)."""
from datetime import datetime, timedelta
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun
from app.services.pipeline_service import _news_collection_window
from app.services.news_collection_cursor import set_last_window, get_last_window_end, ensure_table


@pytest.fixture
def window_db():
    engine = create_engine("sqlite:///:memory:")
    AnalysisRun.__table__.create(engine)
    with Session(engine) as db:
        ensure_table(db)
        yield db
    engine.dispose()


def add_run(db, run_id, status, started_at):
    run = AnalysisRun(id=run_id, run_date=datetime(2026, 10, 30).date(),
                      status=status, started_at=started_at)
    db.add(run)
    db.flush()
    return run


def test_cursor_covers_from_last_collect_end_not_started_at(window_db):
    """Reproduce 10-30 gap: evening started_at but morning collect end → next window from morning."""
    # Prior completed runs started in the evening (new-run clones)
    add_run(window_db, 166, "completed", datetime(2026, 10, 30, 18, 44))
    add_run(window_db, 170, "completed", datetime(2026, 10, 30, 20, 11))
    # But last successful collection ended at 07:56
    set_last_window(window_db, datetime(2026, 10, 28, 23, 19), datetime(2026, 10, 30, 7, 56),
                    run_id=165, note="seed")
    now = datetime(2026, 11, 2, 16, 33)
    current = add_run(window_db, 171, "running", now)
    start, end = _news_collection_window(window_db, current, now)
    assert end == now
    # Must start from collect end - 30m, NOT from 20:11-30m
    assert start == datetime(2026, 10, 30, 7, 26)
    # Daytime 08:00–20:12 is inside the window
    assert start <= datetime(2026, 10, 30, 8, 0) < end
    assert datetime(2026, 10, 30, 20, 0) < end


def test_fallback_to_started_at_when_no_cursor(window_db):
    anchor = datetime(2026, 9, 8, 17)
    add_run(window_db, 133, "completed", anchor)
    now = datetime(2026, 9, 9, 17, 40)
    current = add_run(window_db, 135, "running", now)
    assert _news_collection_window(window_db, current, now) == (anchor - timedelta(minutes=30), now)
