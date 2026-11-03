"""p8-4 / p8-preopen-recs: preopen mode guards, Phase-B-like prior-close pool, no post-close collision."""
from datetime import date, datetime
from unittest.mock import patch, MagicMock
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun, AnalyzedNews
from app.services.manual_ai_preopen import (
    refuse_if_not_trading_day, preopen_already_done, record_preopen_guard,
    record_preopen_recs_guard, preopen_recs_already_done,
    prescored_title_keys, split_prescored, build_preopen_dingtalk,
    PREOPEN_PHASE, PREOPEN_RECS_PHASE, run_preopen_pool_update,
)
from app.services import run_guard as rg
from app.utils.trading_dates import pipeline_market_date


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
    assert rg.duplicate_scoring(db, 99, "2026-11-03", "abc123", "scored") == []
    assert rg.duplicate_scoring(db, 99, "2026-11-03", "abc123", PREOPEN_PHASE) == [1]


def test_preopen_recs_guard_separate_from_phase_b(db):
    run = AnalysisRun(id=2, run_date=date(2026, 11, 3), status="completed",
                      started_at=datetime(2026, 11, 3, 8, 35), trigger="preopen")
    db.add(run)
    db.flush()
    record_preopen_recs_guard(db, run, "hash_recs", note="recs")
    assert preopen_recs_already_done(db, "2026-11-03") == [2]
    assert rg.duplicate_scoring(db, 99, "2026-11-03", "hash_recs", "phase_b") == []
    assert rg.duplicate_scoring(db, 99, "2026-11-03", "hash_recs", "scored") == []
    assert rg.duplicate_scoring(db, 99, "2026-11-03", "hash_recs", PREOPEN_RECS_PHASE) == [2]


def test_pipeline_market_date_preopen_uses_prior_session():
    d = pipeline_market_date(date(2026, 11, 3), datetime(2026, 11, 3, 8, 30))
    assert d < date(2026, 11, 3)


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


def test_dingtalk_builder_lists_prior_close_recommendations():
    analyzed = [{
        "title": "央行将召开股票回购增持再贷款座谈会",
        "score": 7.0, "sentiment": "利好", "sector": "政策",
        "beneficiary_sectors": ["券商", "证券"],
        "_prefilter": {"hits": ["policy"]},
    }]
    recs = [{
        "code": "600030", "name": "中信证券", "buy_price": 25.12,
        "valid_until": "2026-11-10", "stop_loss": 23.61,
        "candidate_status": "accepted",
    }]
    title, body = build_preopen_dingtalk(
        analyzed, market_view="观望为主",
        recommendations=recs, market_data_date="2026-11-02",
    )
    assert "盘前政策打分" in title
    assert "券商" in body
    assert "观望为主" in body
    assert "盘前新推荐" in body
    assert "600030" in body and "25.12" in body and "2026-11-10" in body and "23.61" in body
    assert "前收" in body or "上一交易日" in body
    assert "2026-11-02" in body


def test_run_preopen_pool_update_refuses_thin_snapshot(db):
    run = AnalysisRun(id=20, run_date=date(2026, 11, 3), status="paused",
                      started_at=datetime(2026, 11, 3, 8, 30), trigger="preopen")
    db.add(run)
    db.flush()
    fake_cache = MagicMock()
    fake_cache.get.side_effect = lambda k, default=None: (
        [{"title": "x", "score": 7}] if k == "analyzed_news" else default
    )

    with patch("app.services.pipeline.cache.StageCache", return_value=fake_cache), \
         patch("app.services.pipeline.cache._stage_cache_path", return_value="x"), \
         patch("app.utils.trading_dates.pipeline_market_date", return_value=date(2026, 11, 2)), \
         patch("app.services.manual_ai_preopen.pipeline_market_date", return_value=date(2026, 11, 2)), \
         patch("app.services.pipeline_service._snapshot_from_db", return_value={"000001": {"price": 10}}), \
         patch("app.utils.legacy_bridge.init_legacy_path"):
        with pytest.raises(RuntimeError, match="收盘快照不足|拒绝用实时行情"):
            run_preopen_pool_update(db, run)
