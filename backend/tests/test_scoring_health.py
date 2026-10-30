from datetime import date


def test_scoring_health_warns_on_same_threshold_distribution_drift(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.scoring_health import build_scoring_health

    for day in range(1, 5):
        db.add(AnalysisRun(
            run_date=date(2026, 8, day),
            status="completed",
            total_news=1000,
            high_value_count=5,
            mid_value_count=15,
            high_value_threshold=9.0,
            mid_value_threshold=8.0,
        ))
    current = AnalysisRun(
        run_date=date(2026, 8, 28), status="manual_waiting",
        high_value_threshold=9.0, mid_value_threshold=8.0,
    )
    db.add(current)
    db.commit()
    analyzed = [
        {"title": f"新闻{i}", "score": 8.2 if i < 80 else 5.0, "sector": "测试"}
        for i in range(1000)
    ]

    health = build_scoring_health(
        db, current, analyzed, high_threshold=9.0, mid_threshold=8.0,
    )

    assert health["status"] == "warning"
    assert health["rates"]["mid"] == 0.08
    assert health["baseline"]["mid_rate_median"] == 0.015
    assert health["warnings"]
    assert len(health["cutoff_samples"]) == 12


def test_submission_audit_survives_resume_but_not_changed_evidence(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.scoring_health import build_scoring_health
    run = AnalysisRun(run_date=date(2026, 10, 1), status="paused")
    db.add(run)
    db.commit()
    raw = [{"title": "Bond planned", "content": "Not issued"}]
    analyzed = [{"title": "Bond planned", "score": 6.7}]
    first = build_scoring_health(
        db, run, analyzed, high_threshold=8, mid_threshold=6.5,
        raw_news=raw, scoring_method={"name": "manual", "score_ceiling": 10},
        submitted_items=[{"index": 0, "reading_evidence":
                          {"title_quote": "Bond planned", "content_quote": "Not issued"}}],
    )
    resumed = build_scoring_health(db, run, analyzed, high_threshold=8, mid_threshold=6.5,
                                   raw_news=raw, previous_health=first)
    assert resumed["reading_evidence"] == first["reading_evidence"]
    assert resumed["scoring_method"] == first["scoring_method"]
    assert not resumed["warnings"]
    assert not resumed["reading_evidence"]["human_reading_verified"]
    for source, scored in [(raw + [{"title": "New"}], analyzed),
                           (raw, [{"title": "Bond planned", "score": 9}])]:
        changed = build_scoring_health(db, run, scored, high_threshold=8, mid_threshold=6.5,
                                        raw_news=source, previous_health=first)
        assert "submission_audit_binding_mismatch" in changed["warnings"]
        assert changed["reading_evidence"]["title_excerpt_matched_count"] == 0
    first["submission_audit_snapshot"]["audit"]["reading_evidence"]["source_count"] = 99
    tampered = build_scoring_health(db, run, analyzed, high_threshold=8, mid_threshold=6.5,
                                    raw_news=raw, previous_health=first)
    assert "submission_audit_binding_mismatch" in tampered["warnings"]


def test_resume_rechecks_thresholds_and_drops_expired_health(app_module, db):
    from app.models.analysis import AnalysisRun
    from app.services.scoring_health import build_scoring_health
    from app.services.pipeline_service import _NEWS_STAGE_DEPENDENT_KEYS
    assert "news_scoring_health" in _NEWS_STAGE_DEPENDENT_KEYS
    run = AnalysisRun(run_date=date(2026, 10, 1), status="paused")
    db.add(run)
    db.commit()
    raw = [{"title": "A"}]
    first = build_scoring_health(db, run, [], high_threshold=8, mid_threshold=6,
                                 raw_news=raw, submitted_items=[],
                                 scoring_method={"name": "manual", "score_ceiling": 7})
    lower = build_scoring_health(db, run, [], high_threshold=7, mid_threshold=6,
                                 raw_news=raw, previous_health=first)
    assert "declared_score_ceiling_below_high_threshold" not in lower["warnings"]
    assert "reading_evidence_missing_or_unverifiable" in lower["warnings"]
