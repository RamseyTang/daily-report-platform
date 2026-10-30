from datetime import date

import pytest


def test_declared_ceiling_is_only_a_warning(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.scoring_health import build_scoring_health

    run = AnalysisRun(run_date=date(2026, 9, 14), status="manual_waiting")
    db.add(run)
    db.commit()
    health = build_scoring_health(
        db, run, [{"score": 9.5}], high_threshold=9, mid_threshold=8,
        scoring_method={"name": "helper-v1", "score_ceiling": 8.3},
    )
    assert health["status"] == "warning"
    assert "declared_score_ceiling_below_high_threshold" in health["warnings"]
    assert health["scoring_method"]["declared_score_ceiling"] == 8.3
    assert health["scoring_method"]["ceiling_verified"] is False
    assert health["counts"]["high"] == 1


@pytest.mark.parametrize("ceiling", [None, "8.3", True, float("nan"), float("inf"), -1, 11, 10**400, {}])
def test_invalid_declared_ceiling_does_not_raise(ceiling):
    from app.services.scoring_health import _submission_audit

    audit, warnings = _submission_audit({"name": "v1", "score_ceiling": ceiling}, [], [], 9, 8)
    assert audit["scoring_method"]["declared_score_ceiling"] is None
    assert "declared_score_ceiling_missing_or_invalid" in warnings


def test_evidence_counts_only_unique_explicit_indices_and_cached_excerpts():
    from app.services.scoring_health import _submission_audit

    raw = [{"title": "Announcement", "content": "Original body"} for _ in range(8)]
    items = [
        {"index": 0, "reading_evidence": {"title_quote": "Announcement", "content_quote": "Original"}},
        {"index": 1, "content": "invented", "reading_evidence": {"content_quote": "invented"}},
        {"index": 2, "reading_evidence": {"content_quote": "Original"}},
        {"index": 2, "reading_evidence": {"content_quote": "Original"}},
        {"index": True, "reading_evidence": {"title_quote": "Announcement"}},
        {"index": "3", "reading_evidence": {"title_quote": "Announcement"}},
        {"index": 4.0, "reading_evidence": {"title_quote": "Announcement"}},
        {"reading_evidence": {"title_quote": "Announcement"}},
        {"index": 99},
        {"index": 5, "reading_evidence": {"content_quote": " "}},
    ]
    audit, warnings = _submission_audit(
        {"name": "v1", "score_ceiling": 10, "explicit_title_review": 203,
         "explicit_content_review": 16}, items, raw, 9, 8,
    )
    evidence = audit["reading_evidence"]
    assert evidence["unique_valid_index_count"] == 3
    assert evidence["title_excerpt_matched_count"] == 1
    assert evidence["content_excerpt_matched_count"] == 1
    assert evidence["human_reading_verified"] is False
    assert [row["index"] for row in evidence["items"]] == [0, 1, 5]
    assert "reading_evidence_partial" in warnings


def test_brief_and_reading_declarations_cannot_replace_source_content():
    from app.services.scoring_health import _submission_audit

    audit, warnings = _submission_audit(None, [
        {"index": 0, "explicit_content_review": 16,
         "reading_evidence": {"content_quote": "summary"}},
    ], [{"title": "Announcement", "brief": "summary"}], 9, 8)
    assert audit["reading_evidence"]["content_excerpt_matched_count"] == 0
    assert "reading_evidence_missing_or_unverifiable" in warnings


def test_s1_title_is_not_content_evidence_or_source_authentication():
    from app.services.scoring_health import _submission_audit

    rows = [
        {"index": 0, "score": 3.5, "evidence_level": "S1",
         "reading_evidence": {"title_quote": "Announcement"}},
        {"index": 1, "score": 8.3, "evidence_level": "S1",
         "reading_evidence": {"content_quote": "Original"}},
        {"index": 2, "evidence_level": "S2"},
        {"index": 99, "evidence_level": "S1"},
    ]
    raw = [{"title": "Announcement", "content": "Original"} for _ in range(3)]
    audit, warnings = _submission_audit(None, rows, raw, 9, 8)
    evidence = audit["reading_evidence"]
    assert evidence["s1_without_content_evidence_count"] == 2
    assert "s1_without_content_evidence" in warnings
    assert evidence["source_authority_verified"] is False
    assert evidence["human_reading_verified"] is False
    assert rows[0]["score"] == 3.5
    assert rows[0]["evidence_level"] == "S1"


@pytest.mark.parametrize("legacy", [True, False])
def test_apply_and_replay_preserve_scores_without_inventing_evidence(app_module, db, legacy):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import (
        TASK_PIPELINE_SCORING, create_task, submit_task, apply_task,
        _rebuild_analyzed_news_from_applied_scoring,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path

    run = AnalysisRun(run_date=date(2026, 9, 14), status="manual_waiting", trigger="manual")
    db.add(run)
    db.commit()
    raw = [{"title": "Announcement", "content": "Original body"}]
    cache = StageCache(_stage_cache_path(run.id))
    cache.set("raw_news", raw)
    task = create_task(db, TASK_PIPELINE_SCORING, run_id=run.id, input_json={"news": raw})
    items = [{"index": 0, "score": 3.5, "sector": "", "brief": "review"}]
    output = items if legacy else {
        "items": [{**items[0], "reading_evidence": {"content_quote": "Original"}}],
        "scoring_method": {"name": "helper-v1", "score_ceiling": 8.3},
    }
    submit_task(db, task.id, output)
    result = apply_task(db, task.id)
    assert result["status"] == "paused"
    evidence = result["scoring_health"]["reading_evidence"]
    assert evidence["content_excerpt_matched_count"] == (0 if legacy else 1)
    assert evidence["human_reading_verified"] is False
    if legacy:
        assert "scoring_method_missing_or_invalid" in result["scoring_health"]["warnings"]
    rebuilt = _rebuild_analyzed_news_from_applied_scoring(db, run.id)
    assert rebuilt[0]["score"] == 3.5
    assert not rebuilt[0].get("evidence_level")
    assert StageCache(_stage_cache_path(run.id)).get("analyzed_news")[0]["score"] == 3.5
