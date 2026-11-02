"""Unknown is a reviewed terminal, never a numeric score or execution permission."""
from copy import deepcopy
from datetime import date
import importlib.util
import json
from pathlib import Path

import pytest


def attempt(ref="attempt-1"):
    return {"ref": ref, "source_ref": "https://example.test/original", "attempted_at":
            "2026-10-24T10:00:00+08:00", "outcome": "Original endpoint returned 404; identity could not be bounded"}


def obtained(ref="obtained-original-2"):
    return {"retrieval_status": "obtained", "ref": ref, "content_sha256": "a" * 64,
            "source_ref": "https://example.test/original", "obtained_at": "2026-10-24T11:00:00+08:00",
            "decision_support": "Obtained original identifies the affected subject and establishes the limited exposure, resolving the original subject-risk decision block"}


def unknown(index=0):
    return {"index": index, "scoring_status": "reviewed_unscorable", "score": None,
            "reason": "Frozen item lacks identifiable subject and retrievable original",
            "decision_block": "Cannot determine candidate exposure/risk relevance",
            "evidence_attempt_ref": attempt(), "sector": "半导体", "sentiment": "利好"}


@pytest.fixture
def clean_blocks(app_module, db):
    from app.models.analysis import ScoringReviewBlock
    db.query(ScoringReviewBlock).delete()
    db.commit()
    yield
    db.rollback()
    db.query(ScoringReviewBlock).delete()
    db.commit()


def make_scoring(db, sources, items):
    from app.models.analysis import AnalysisRun
    from app.services.manual_ai_service import create_task, submit_task, apply_task
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.scoring_terminal import digest
    run = AnalysisRun(run_date=date(2026, 10, 23), status="manual_waiting")
    db.add(run)
    db.commit()
    StageCache(_stage_cache_path(run.id)).set("raw_news", sources)
    task = create_task(db, "pipeline_scoring", run_id=run.id, input_json={"news": sources,
                       "frozen_source_hashes": [digest(source) for source in sources]})
    submit_task(db, task.id, {"items": items})
    result = apply_task(db, task.id, push_dingtalk=False)
    return run, task, result


@pytest.mark.parametrize("patch", [
    {"score": 0}, {"reason": ""}, {"decision_block": ""}, {"evidence_attempt_ref": "unverified"},
    {"scoring_status": "pending"}, {"index": True}, {"index": "0"}, {"index": 0.0},
])
def test_unknown_requires_explicit_contract(patch):
    from app.services.scoring_terminal import normalize_items
    row = unknown()
    row.update(patch)
    with pytest.raises(ValueError):
        normalize_items([row], [{"title": "frozen"}])


@pytest.mark.parametrize("score", [None, "0", True, -1, 11, float("nan"), float("inf"), 10**400])
def test_numeric_terminal_rejects_missing_or_invalid(score):
    from app.services.scoring_terminal import normalize_items
    with pytest.raises(ValueError):
        normalize_items([{"index": 0, "score": score}], [{"title": "frozen"}])


def test_unique_complete_indices_and_real_zero():
    from app.services.scoring_terminal import normalize_items
    source = {"title": "frozen", "content": "unaltered", "source": "official"}
    rows = normalize_items([{"index": 0, "score": 0, "title": "forged", "content": "forged",
                             "source": "forged"}], [source])
    assert rows[0]["score"] == 0
    assert rows[0]["scoring_status"] == "scored"
    assert all(rows[0][key] == source[key] for key in source)
    for items in ([], [{"score": 0}], [{"index": 0, "score": 0}] * 2):
        with pytest.raises(ValueError):
            normalize_items(items, [source])


def test_apply_health_rebuild_db_and_explicit_resolution_chain(clean_blocks, db, client, auth_headers):
    from app.models.analysis import AnalyzedNews, ScoringReviewBlock
    from app.services.manual_ai_service import _rebuild_analyzed_news_from_applied_scoring, submit_task, apply_task
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.pipeline.persistence import _save_analysis
    from app.services.pipeline_service import _analysis_from_db, apply_manual_pipeline_decision
    from app.services.scoring_terminal import exposure_block_reason, reject_exposure_upgrade
    from app.services.trigger_monitor import evaluate_trigger_candidate
    sources = [{"title": "Subject unknown", "content": "x" * 900, "url": "https://example.test/1"},
               {"title": "Numeric zero"}, {"title": "Numeric high"}]
    run, task, result = make_scoring(db, sources, [unknown(), {"index": 1, "score": 0}, {"index": 2, "score": 9}])
    health = result["scoring_health"]
    assert health["review_complete"] is True and health["numeric_complete"] is False
    assert health["counts"]["numeric_scored"] == 2
    assert health["counts"]["reviewed_unscorable"] == 1
    assert health["counts"]["invalid_or_pending"] == 0
    assert health["rates"]["high"] == 0.5
    rows = StageCache(_stage_cache_path(run.id)).get("analyzed_news")
    assert rows[0]["score"] is None and rows[0]["index"] == 0
    assert _rebuild_analyzed_news_from_applied_scoring(db, run.id)[0]["content"] == "x" * 900
    _save_analysis(db, run.id, rows, [], [], [])
    saved = _analysis_from_db(db, run.id)[0]
    assert saved[0]["score"] is None
    assert saved[0]["decision_block"] == rows[0]["decision_block"]
    assert saved[0]["evidence_attempt_ref"] == attempt()
    assert saved[1]["score"] == 0
    assert db.query(AnalyzedNews).filter_by(run_id=run.id).first().score is None
    assert exposure_block_reason(db, saved)
    assert evaluate_trigger_candidate({}, {"price": 10}, db=db)["wait_reason"] == "unresolved_news_evidence"
    reject_exposure_upgrade(db, {"summary": [], "rec_result": {"buy_recommendations": []}}, saved)
    # Even a code apparently unrelated to the headline cannot evade unknown subject scope.
    for rec in ({"buy_recommendations": [{"code": "600999"}]},
                {"candidate_reviews": [], "watchlist_reviews": [{"action": "upgrade"}]}):
        with pytest.raises(ValueError, match="unresolved"):
            reject_exposure_upgrade(db, {"rec_result": rec}, saved)
    with pytest.raises(ValueError, match="unresolved"):
        apply_manual_pipeline_decision(db, run.id, {"rec_result": {"buy_recommendations": [{"code": "600999"}]}},
                                      decision_task_id=999, push_dingtalk=False)
    block = db.query(ScoringReviewBlock).one()
    original_output = task.output_json
    # A newer complete numeric run does not resolve the old block.
    make_scoring(db, [{"title": "New run"}], [{"index": 0, "score": 10}])
    assert exposure_block_reason(db)
    assert client.get("/api/manual-ai/scoring-review-blocks").status_code == 401
    listing = client.get("/api/manual-ai/scoring-review-blocks", headers=auth_headers).json()["data"]
    assert listing["decision_blocks"][0]["source_hash"] == rows[0]["source_hash"]
    run.status = "completed"
    db.commit()
    response = client.post(f"/api/manual-ai/scoring-review-blocks/{block.id}/resolution-task", headers=auth_headers)
    assert response.status_code == 200
    resolution_id = response.json()["data"]["id"]
    resolution = {"block_id": block.id, "score": 4.5, "reason": "New original establishes subject and limited effect",
                  "evidence_attempt_ref": {**attempt("attempt-2"), "outcome": "Retry obtained the original and identified the subject"},
                  "resolution_evidence": obtained()}
    submit_task(db, resolution_id, resolution)
    outcome = apply_task(db, resolution_id, push_dingtalk=False)
    assert outcome["status"] == "resolved" and outcome["execution_authorized"] is False
    assert not exposure_block_reason(db, saved)
    db.refresh(block)
    db.refresh(task)
    assert block.resolved_by_task_id == resolution_id and block.resolved_at
    assert task.output_json == original_output and task.status == "applied"
    assert saved[0]["score"] is None  # Historical numeric coverage is never rewritten.


def test_unknown_cannot_boost_ranking_or_be_truncated():
    from app.services.manual_ai_service import _decision_news_row, _select_decision_news
    from app.services.scoring_terminal import unknown_news
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.stock_recommender import StockRecommender
    rows = [{**unknown(i), "title": "目标科技 identical title"} for i in range(85)]
    assert len(unknown_news(rows)) == 85
    assert _select_decision_news(rows, high_threshold=0, mid_threshold=0) == ([], [])
    assert all(_decision_news_row(row)["evidence_attempt_ref"] == attempt() for row in rows)
    recommender = StockRecommender()
    snapshot = {"600001": {"name": "目标科技", "industry": "半导体", "price": 10,
                           "mkt_cap": 5e9, "pe": 10, "pb": 1}}
    with_unknown = recommender.select_candidate_details(snapshot, rows)
    without_unknown = recommender.select_candidate_details(snapshot, [])
    assert with_unknown == without_unknown
    prompt = recommender._build_news_summary(rows, n=1)
    assert prompt.count("[UNKNOWN") == 85


def test_actual_decision_input_recovers_all_unknown_rows_without_dedupe(clean_blocks, db, monkeypatch):
    from app.services import manual_ai_service as manual, factor_service
    from app.services import candidate_feature_snapshot, candidate_shadow_experiments, research_watch_daily
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    source = {"title": "Same frozen title", "content": "Frozen subject-specific original content " * 20,
              "url": "https://example.test/frozen", "pub_time": "2026-10-23T09:00:00+08:00",
              "company_code": "600001", "company_name": "Frozen company", "company_industry": "Frozen industry"}
    sources = [dict(source) for _ in range(85)]
    sources.append({"title": "Numeric"})
    run, _, _ = make_scoring(db, sources, [{**unknown(i), "brief": "Submitted summary",
        "content": "forged body", "company_code": "forged"} for i in range(85)] + [{"index": 85, "score": 9}])
    StageCache(_stage_cache_path(run.id)).drop("analyzed_news")
    monkeypatch.setattr(manual, "build_manual_state_audit", lambda *a, **kw: {})
    monkeypatch.setattr(factor_service, "build_enriched_factor_map", lambda *a, **kw: ({}, {}, {}))
    monkeypatch.setattr(candidate_feature_snapshot, "persist_candidate_feature_snapshot", lambda *a, **kw: {})
    monkeypatch.setattr(candidate_shadow_experiments, "persist_candidate_shadow_scores", lambda *a, **kw: {})
    monkeypatch.setattr(research_watch_daily, "build_daily_watch_context", lambda: {})
    payload = manual.build_pipeline_decision_input(db, run.id)
    assert payload["analyzed_news_count"] == 86
    assert len(payload["unscorable_news"]) == len(payload["decision_blocks"]) == 85
    assert {row["index"] for row in payload["unscorable_news"]} == set(range(85))
    assert all(row["score"] is None and row["decision_block"] for row in payload["unscorable_news"])
    for row in payload["unscorable_news"]:
        assert row["content"] == source["content"] and len(row["content"]) > 120
        assert row["frozen_source"] == source
        assert all(row[key] == source[key] for key in source)
    assert all(row["frozen_source"] == source for row in payload["decision_blocks"])
    assert len(payload["high_news"]) == 1
    newer, _, _ = make_scoring(db, [{"title": "Next run numeric"}], [{"index": 0, "score": 9}])
    newer_payload = manual.build_pipeline_decision_input(db, newer.id)
    assert newer_payload["unscorable_news"] == []
    assert len(newer_payload["decision_blocks"]) == 85
    assert all(row["title"] == source["title"] and row["content"] == source["content"]
               and row["company_code"] == source["company_code"] for row in newer_payload["decision_blocks"])


@pytest.mark.parametrize("patch", [{"score": None}, {"score": True}, {"score": 11},
                                  {"block_id": -1}, {"evidence_attempt_ref": attempt()}, {"reason": ""},
                                  {"evidence_attempt_ref": {**attempt(), "attempted_at": "2026-10-25T10:00:00+08:00"}},
                                  {"resolution_evidence": None},
                                  {"resolution_evidence": {**obtained(), "retrieval_status": "failed"}},
                                  {"resolution_evidence": {**obtained(), "retrieval_status": "unavailable"}},
                                  {"resolution_evidence": {**obtained(), "retrieval_status": "pending"}},
                                  {"resolution_evidence": {**obtained(), "content_sha256": "invalid"}},
                                  {"resolution_evidence": {**obtained(), "ref": " attempt-1 "}},
                                  {"resolution_evidence": {**obtained(), "decision_support": " "}},
                                  {"resolution_evidence": {**obtained(), "obtained_at": "2026-10-24T10:00:00"}}])
def test_resolution_failure_never_unlocks_original(clean_blocks, db, patch):
    from app.models.analysis import ScoringReviewBlock
    from app.services.scoring_terminal import create_resolution_task, exposure_block_reason
    from app.services.manual_ai_service import submit_task, apply_task
    make_scoring(db, [{"title": "unknown"}], [unknown()])
    block = db.query(ScoringReviewBlock).one()
    task = create_resolution_task(db, block.id)
    output = {"block_id": block.id, "score": 0, "reason": "New bounded original resolves relevance",
              "evidence_attempt_ref": attempt("new-evidence"), "resolution_evidence": obtained()}
    output.update(patch)
    submit_task(db, task.id, output)
    with pytest.raises(ValueError):
        apply_task(db, task.id, push_dingtalk=False)
    db.refresh(block)
    assert block.status == "blocked" and block.resolution_json is None
    assert exposure_block_reason(db)


def test_same_evidence_content_cannot_unlock_with_different_ref(clean_blocks, db):
    from app.models.analysis import ScoringReviewBlock
    from app.services.scoring_terminal import create_resolution_task
    from app.services.manual_ai_service import submit_task, apply_task
    row = unknown()
    row["evidence_attempt_ref"]["content_sha256"] = "a" * 64
    make_scoring(db, [{"title": "unknown"}], [row])
    block = db.query(ScoringReviewBlock).one()
    task = create_resolution_task(db, block.id)
    submit_task(db, task.id, {"block_id": block.id, "score": 4, "reason": "claimed resolution",
                             "evidence_attempt_ref": attempt("new-ref"), "resolution_evidence": obtained()})
    with pytest.raises(ValueError, match="reuse"):
        apply_task(db, task.id, push_dingtalk=False)
    db.refresh(block)
    assert block.status == "blocked"


def test_resolution_lease_loss_rolls_back_block_update(clean_blocks, db):
    from app.models.analysis import ScoringReviewBlock
    from app.services.scoring_terminal import create_resolution_task, apply_resolution
    from app.services.manual_ai_service import _mark_task_applied, ManualTaskApplyingError
    make_scoring(db, [{"title": "unknown"}], [unknown()])
    block = db.query(ScoringReviewBlock).one()
    task = create_resolution_task(db, block.id)
    task.status, task.apply_token = "applying", "replacement-worker-token"
    db.commit()
    output = {"block_id": block.id, "score": 4, "reason": "Obtained original resolves the subject gap",
              "evidence_attempt_ref": attempt("new-ref"), "resolution_evidence": obtained()}
    result = apply_resolution(db, task, output)
    with pytest.raises(ManualTaskApplyingError):
        _mark_task_applied(db, task.id, "stale-worker-token", result, status="applying")
    db.expire_all()
    assert db.get(ScoringReviewBlock, block.id).status == "blocked"
    assert db.get(ScoringReviewBlock, block.id).resolution_json is None
    assert db.get(type(task), task.id).status == "applying"


@pytest.mark.parametrize("action", ["downgrade", "deprioritize", "lower", "keep", "block"])
def test_real_lifecycle_cannot_reactivate_or_rewrite_execution(clean_blocks, db, action):
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews
    from app.repositories import position_repo
    from app.utils.legacy_bridge import init_legacy_path
    make_scoring(db, [{"title": "unknown"}], [unknown()])
    init_legacy_path()
    from tracker.position_tracker import PositionTracker
    original = {"id": "blocked-existing", "code": "600001", "name": "Frozen candidate",
        "status": "blocked", "lifecycle_status": "blocked", "position_size": "5%",
        "ref_price": 10, "target_price": 14, "stop_loss": 8,
        "trigger_rule": {"trigger_type": "breakout", "breakout_price": 11}}
    path = Path(position_repo._positions_file())
    path.write_text(json.dumps({"open": [], "closed": [], "watchlist": [original], "pending_sells": [], "history_stats": {}}), encoding="utf-8")
    tracker = PositionTracker()
    before = deepcopy(tracker.get_watchlist())
    review = {"code": "600001", "watchlist_item_id": "blocked-existing", "action": action,
              "position_size": "90%", "trigger_rule": {"trigger_type": "breakout", "breakout_price": 9}}
    with pytest.raises(ValueError, match="unresolved"):
        _apply_candidate_lifecycle_reviews(db, tracker, {"candidate_reviews": [review]})
    assert tracker.get_watchlist() == before
    assert _apply_candidate_lifecycle_reviews(db, tracker, {"research_dispositions": []}) == 0
    assert _apply_candidate_lifecycle_reviews(db, tracker, {"candidate_reviews": [{
        "code": "600001", "watchlist_item_id": "blocked-existing", "action": "block", "reason": "Keep evidence block"}]}) == 1
    saved = tracker.get_watchlist()[0]
    assert saved["status"] == "blocked" and saved["position_size"] == "5%"
    assert saved["trigger_rule"] == before[0]["trigger_rule"]


def test_real_monitor_blocked_buy_keeps_sell_and_live_checks_running(clean_blocks, db, monkeypatch):
    from app.services import trigger_monitor as monitor
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.utils.legacy_bridge import init_legacy_path
    from app.utils.time_utils import local_now
    run, _, _ = make_scoring(db, [{"title": "Unknown evidence independent of existing sell"}], [unknown()])
    init_legacy_path()
    from tracker.position_tracker import PositionTracker
    tracker = PositionTracker()
    watch = tracker.add_to_watchlist(code="600101", name="Blocked buy", ref_price=10,
        reason="Existing buy plan", target_price=14, stop_loss=8, position_size="5%", holding_type="中线3-6月",
        run_id=run.id, evidence_level="S1", invalidate_condition="跌破8元",
        trigger_rule={"trigger_type": "breakout", "breakout_price": 10.5,
        "confirm_condition": "现价站上10.5元"})
    position = tracker.open_position(code="600102", name="Independent sell", entry_price=10,
        reason="Original thesis", target_price=14, stop_loss=8, position_size="5%",
        holding_type="中线3-6月", entry_date="2026-01-05")
    pending = tracker.add_to_pending_sells(position_id=position["id"], code="600102", name="Independent sell",
        exit_price=9, exit_reason="Independent original thesis invalidated before this evidence block",
        execute_on_next_quote=True, exit_reason_category="thesis_invalidated")
    assert pending["execute_on_next_quote"] is True
    account = db.get(LiveAccount, 1)
    if account is None:
        account = LiveAccount(id=1, name="monitor fixture", initial_capital=100000, cash_balance=100000)
        db.add(account)
    account.auto_execution_paused = False
    db.flush()
    db.query(LiveTriggerCandidate).delete(synchronize_session=False)
    candidate = monitor.upsert_live_trigger_candidate(db, watch, run_id=run.id)
    db.commit()
    assert candidate.status == "pending", candidate.lifecycle_reason
    monkeypatch.setattr(monitor, "_trading_status", lambda: (True, "fixture"))
    monkeypatch.setattr(monitor, "_volume_ratio", lambda *_: 1.2)
    monkeypatch.setattr(monitor, "_latest_factor", lambda *_: {})
    monkeypatch.setattr(monitor, "_configured_notification_targets", lambda *_: [])
    monkeypatch.setattr(monitor, "_deliver_trigger_notification_outbox", lambda *a, **kw: {})
    stamp = local_now().isoformat()
    result = monitor.run_trigger_monitor_once(db, require_trading_day=False, require_trading_hours=False,
        quotes={"600101": {"price": 10.6, "change_pct": 2, "volume": 100000, "ts": stamp},
                "600102": {"price": 9, "change_pct": -2, "volume": 100000, "ts": stamp}})
    assert result["skipped"] is False
    assert result["tracker_blocked"] == 1 and result["tracker_triggered"] == 0
    assert result["pending_sell_checked"] >= 1 and result["pending_sell_triggered"] == 1
    assert result["live_blocked"] == 1 and result["live_triggered"] == 0
    refreshed = PositionTracker()
    checked = next(row for row in refreshed.get_watchlist() if row["id"] == watch["id"])
    assert checked["status"] == "blocked"
    assert checked["last_trigger_price"] == 10.6 and checked["last_trigger_volume_ratio"] == 1.2
    assert not any(row["code"] == "600102" for row in refreshed.get_open_positions())
    db.refresh(candidate)
    assert "reviewed_unscorable" in candidate.lifecycle_reason


def test_unknown_source_hash_tampering_is_rejected(clean_blocks, db):
    from app.models.analysis import ScoringReviewBlock
    from app.services.scoring_terminal import block_payload, unscorable_news_projection
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    run, _, _ = make_scoring(db, [{"title": "frozen", "content": "Original full source"}], [unknown()])
    block = db.query(ScoringReviewBlock).one()
    block.source_json = json.dumps({"title": "forged"})
    db.commit()
    with pytest.raises(ValueError, match="hash mismatch"):
        block_payload(block)
    with pytest.raises(ValueError, match="hash mismatch"):
        unscorable_news_projection(db, StageCache(_stage_cache_path(run.id)).get("analyzed_news"))


def test_schema50_migration_additive_idempotent(app_module, tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text, inspect
    from app import database
    engine = create_engine("sqlite:///" + str(tmp_path / "schema49.db"))
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE _schema_version (key TEXT PRIMARY KEY,value INTEGER NOT NULL)"))
        conn.execute(text("INSERT INTO _schema_version VALUES ('current',49)"))
        conn.execute(text("CREATE TABLE analyzed_news (id INTEGER PRIMARY KEY, title TEXT, score FLOAT)"))
        conn.execute(text("INSERT INTO analyzed_news VALUES (1,'old zero',0),(2,'old missing',NULL)"))
    monkeypatch.setattr(database, "engine", engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()
    assert "scoring_review_blocks" in inspect(engine).get_table_names()
    assert "news_collection_cursor" in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT score,scoring_metadata_json FROM analyzed_news ORDER BY id")).all() == [(0, None), (None, None)]
        assert conn.execute(text("SELECT count(*) FROM scoring_review_blocks")).scalar() == 0
        assert conn.execute(text("SELECT value FROM _schema_version WHERE key='current'")).scalar() == 51
    engine.dispose()


def test_progress_terminal_collection_keeps_pending_distinct():
    path = Path(__file__).resolve().parents[1] / "scripts/research_workspace.py"
    spec = importlib.util.spec_from_file_location("terminal_cli", path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    draft = {"final_items": [{"index": 0, "score": 0, "reason": "Actual assessment"}],
             "reviewed_unscorable": [unknown(1)]}
    summary = cli.scoring_batch_summary(draft, {0, 1}, 2)
    assert summary["review_complete"] and not summary["numeric_complete"]
    assert summary["pending"] == 0 and summary["reviewed_unscorable"] == 1
    duplicated = deepcopy(draft)
    duplicated["reviewed_unscorable"][0]["index"] = 0
    with pytest.raises(cli.ScoringBatchError):
        cli.scoring_batch_summary(duplicated, {0, 1}, 2)
