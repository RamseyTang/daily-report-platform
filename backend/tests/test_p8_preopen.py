"""p8-4: preopen mode guards, no Phase B, separate run_guard, dedupe."""
from datetime import date, datetime, timedelta
from unittest.mock import patch
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun, AnalyzedNews
from app.services.manual_ai_preopen import (
    refuse_if_not_trading_day, preopen_already_done, record_preopen_guard,
    prescored_title_keys, split_prescored, build_preopen_dingtalk, PREOPEN_PHASE,
)
from app.services import run_guard as rg


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    AnalysisRun.__table__.create(engine)
    AnalyzedNews.__table__.create(engine)
    with Session(engine) as s:
        s.execute(text("create table if not exists system_config (key text primary key, value text)"))
        s.commit()
        rg.ensure_table(s)
        yield s
    engine.dispose()


def test_refuse_non_trading_day():
    # 2026-11-01 was Sunday
    with patch("app.services.manual_ai_preopen.is_trading_day_safe", return_value=False):
        with pytest.raises(RuntimeError, match="非交易日"):
            refuse_if_not_trading_day(date(2026, 11, 1))


def test_preopen_guard_separate_from_scored(db):
    run = AnalysisRun(id=1, run_date=date(2026, 11, 3), status="completed",
                      started_at=datetime(2026, 11, 3, 8, 30), trigger="preopen")
    db.add(run)
    db.flush()
    record_preopen_guard(db, run, "abc123", note="test")
    assert preopen_already_done(db, "2026-11-03") == [1]
    # Does not count as post-close scored
    assert rg.duplicate_scoring(db, 99, "2026-11-03", "abc123", "scored") == []
    assert rg.duplicate_scoring(db, 99, "2026-11-03", "abc123", PREOPEN_PHASE) == [1]


def test_post_close_dedupes_prescored(db):
    run = AnalysisRun(id=10, run_date=date(2026, 11, 3), status="completed",
                      started_at=datetime(2026, 11, 3, 8, 35), trigger="preopen")
    db.add(run)
    db.flush()
    db.add(AnalyzedNews(
        run_id=10, title="央行、证监会将于明天召开座谈会 研究推动支持资本市场工具使用",
        score=7.5, sentiment="利好", sector="政策", brief="政策利好",
        scoring_metadata_json='{"beneficiary_sectors":["券商","证券"]}',
    ))
    db.commit()
    record_preopen_guard(db, run, "h", note="x")
    keys = prescored_title_keys(db, on_date="2026-11-03")
    assert keys
    raw = [
        {"title": "央行、证监会将于明天召开座谈会 研究推动支持资本市场工具使用", "content": "x"},
        {"title": "完全新的一条新闻", "content": "y"},
    ]
    need, reused = split_prescored(raw, keys)
    assert len(reused) == 1 and reused[0]["score"] == 7.5
    assert len(need) == 1 and "完全新的" in need[0]["title"]


def test_dingtalk_builder_no_send():
    analyzed = [{
        "title": "央行将召开股票回购增持再贷款座谈会",
        "score": 7.0, "sentiment": "利好", "sector": "政策",
        "beneficiary_sectors": ["券商", "证券"],
        "_prefilter": {"hits": ["policy"]},
    }]
    title, body = build_preopen_dingtalk(analyzed, market_view="观望为主")
    assert "盘前政策打分" in title
    assert "券商" in body
    assert "观望为主" in body
