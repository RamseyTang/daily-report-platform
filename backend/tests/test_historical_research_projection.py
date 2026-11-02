import copy
import hashlib
import importlib.util
import json
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def db(app_module, tmp_path):
    """Real commits/API requests stay inside this test's disposable database.

    The shared conftest session only closes; it cannot roll back committed rows.
    Leaving a pending task there can attach it to a later reused SQLite run ID.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database import Base, AppSession, get_db

    engine = create_engine("sqlite:///" + str(tmp_path / "historical_research_test.db"),
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    sessions = sessionmaker(bind=engine, class_=AppSession, autoflush=False)
    previous = app_module.dependency_overrides.get(get_db)

    def isolated_api_db():
        with sessions() as session:
            yield session

    app_module.dependency_overrides[get_db] = isolated_api_db
    try:
        with sessions() as session:
            yield session
    finally:
        if previous is None:
            app_module.dependency_overrides.pop(get_db, None)
        else:
            app_module.dependency_overrides[get_db] = previous
        engine.dispose()


@pytest.fixture
def research(app_module, db, tmp_path, monkeypatch):
    from app.services import historical_research_projection as service, research_workspace as workspace
    from app.models.analysis import AnalysisRun
    from app.models.kline import StockKline
    from app.models.manual_ai import ManualAITask
    from app.models.historical_research import HistoricalResearchProjection, HistoricalResearchAssessment
    for model in (HistoricalResearchAssessment, HistoricalResearchProjection):
        db.query(model).delete()
    monkeypatch.setattr(service, "WORKSPACE_ROOT", tmp_path / "workspace")
    monkeypatch.setattr(service, "_LOCK_FILE", str(tmp_path / "historical.lock"))
    monkeypatch.setattr(service, "local_now", lambda: datetime(2026, 10, 23, 10))
    monkeypatch.setattr(service, "fetch_historical_indices", lambda *_: pytest.fail("unexpected index fetch"))
    run = AnalysisRun(run_date=date(2026, 10, 22), market_snapshot_date=date(2026, 10, 21), status="manual_waiting", trigger="manual")
    db.add(run)
    db.flush()
    payload = {"run_id": run.id, "news": [{"index": i, "title": f"冻结标题{i}", "content": "已冻结内容", "source": "test"} for i in range(3)]}
    task = ManualAITask(run_id=run.id, task_type="pipeline_scoring", status="pending", input_json=json.dumps(payload))
    db.add(task)
    db.flush()
    bundle = workspace.prepare(dict(id=task.id, run_id=run.id, task_type=task.task_type, input_json=payload), "2026-10-21")
    progress = workspace.save_progress(service.WORKSPACE_ROOT, bundle, rows=[], stage="screening",
        unresolved=["两个分值尚未确定"], next_action="逐项继续", draft={"final_items": [{"index": 0, "score": 5.5, "reason": "真实已定结论"}]})
    checkpoint = Path(progress["checkpoint"]).stem
    db.query(StockKline).filter_by(date=date(2026, 10, 21)).delete()

    def bar(code, source="tencent_unadjusted", active=True, basis="unadjusted", **extra):
        values = dict(code=code, date=date(2026, 10, 21), year=2026, open=9, high=11, low=8, close=10, volume=1000,
            source=source, adjustment_basis=basis, source_dataset_version=service.SOURCES.get(source, "qfq_dataset"), is_active=active)
        values.update(extra)
        db.add(StockKline(**values))

    bar("000001")
    bar("000002", source="tushare_daily")
    bar("000003", source="adata_qfq", basis="qfq")
    bar("000004", close=None)
    bar("000005", active=False)
    bar("000006")
    bar("000006", source="tushare_daily")
    db.commit()
    request = dict(run_id=run.id, task_id=task.id, checkpoint_hash=checkpoint, request_id="capture-1", reason="历史研究恢复")
    return service, run, task, request


def _business_state(db, task_id, run_id):
    from app.models.snapshot import StockSnapshot, DailyIndex
    from app.models.live_trading import LiveTrade, LiveTriggerCandidate, LiveAdvice, LiveAccount
    from app.models.manual_ai import ManualAITask
    from app.models.analysis import AnalysisRun
    from app.models.daily_retrospect import DailyRetrospect
    task = db.get(ManualAITask, task_id)
    return dict(counts=[db.query(model).count() for model in (StockSnapshot, DailyIndex, LiveTrade, LiveTriggerCandidate, LiveAdvice, DailyRetrospect)],
        accounts=[(r.id, r.cash_balance, r.auto_execution_paused) for r in db.query(LiveAccount).all()],
        task=(task.status, task.input_json, task.output_json, task.result_ref), run=db.get(AnalysisRun, run_id).status)


def test_projection_uses_only_explicit_unadjusted_active_evidence_and_does_not_touch_execution(research, db):
    service, run, task, request = research
    before = _business_state(db, task.id, run.id)
    metadata = service.create_projection(db, **request)
    receipt = metadata["receipt"]
    assert receipt["market_period"] == "2026-10-21" and receipt["restored_at"].startswith("2026-10-23")
    assert receipt["bars_count"] == 2 and receipt["index_count"] == 0
    assert receipt["news_binding"]["final_count"] == 1 and receipt["news_binding"]["pending_count"] == 2
    assert not receipt["news_binding"]["scoring_complete"]
    assert receipt["exclusions"] == {"adjusted_basis_not_mixed": 1, "ambiguous_active_datasets": 1, "invalid_or_missing_ohlcv": 1}
    inputs = service.research_input(db, metadata["projection_id"], "phase_b")
    assert {r["code"] for r in inputs["market_rows"]} == {"000001", "000002"}
    assert all(r["quote_at"] is None and r["upstream_quote_at"] is None and not r["tradable"] for r in inputs["market_rows"])
    assert all(not r["raw_http_capture_available"] for r in inputs["market_rows"])
    assert all(r["money_flow"] is None and r["orderbook"] is None for r in inputs["market_rows"])
    assert not receipt["execution_eligible"] and not receipt["original_run_completed"]
    assert _business_state(db, task.id, run.id) == before
    assert service.create_projection(db, **request)["projection_id"] == metadata["projection_id"]
    with pytest.raises(ValueError, match="identity"):
        service.create_projection(db, **{**request, "reason": "changed"})


def test_phase_b_and_c_independent_assessment_persist_partial_scope_and_account_separation(research, db):
    service, run, task, request = research
    projection = service.create_projection(db, **request)["projection_id"]
    with pytest.raises(ValueError, match="requires"):
        service.input_metadata(db, projection, "phase_c")
    meta = service.input_metadata(db, projection, "phase_b")
    output = dict(summary="仅评价已定一条新闻与可用历史bar", findings=["历史期间21，补录23"], limitations=["2条新闻待定，指数缺失"], next_checks=["补全未定新闻及真实历史指数"])
    before = _business_state(db, task.id, run.id)
    saved = service.save_assessment(db, projection, "phase_b", request_id="b1", expected_input_hash=meta["input_hash"], output=output)
    assert saved["result_type"] == "historical_research_assessment" and not saved["original_run_completed"]
    assert service.save_assessment(db, projection, "phase_b", request_id="b1", expected_input_hash=meta["input_hash"], output=output)["id"] == saved["id"]
    cmeta = service.input_metadata(db, projection, "phase_c")
    review = {**output, "tracking_review": "独立Tracker研究结论，无执行", "live_review": "独立实盘研究结论，仍暂停", "integration_thoughts": ["分别评价，不合并账户"]}
    reviewed = service.save_assessment(db, projection, "phase_c", request_id="c1", expected_input_hash=cmeta["input_hash"], output=review)
    assert not reviewed["formal_phase_complete"]
    assert _business_state(db, task.id, run.id) == before
    with pytest.raises(ValueError):
        service.save_assessment(db, projection, "phase_c", request_id="c2", expected_input_hash=cmeta["input_hash"], output={**review, "actions": []})


def test_input_api_is_metadata_only_and_guarded_reader_is_hash_bound_and_paged(research, db, client, auth_headers):
    service, _, _, request = research
    assert client.post("/api/historical-research/projections", json=request).status_code == 401
    created = client.post("/api/historical-research/projections", json=request, headers=auth_headers)
    assert created.status_code == 200
    projection = created.json()["data"]["projection_id"]
    reply = client.get(f"/api/historical-research/projections/{projection}/inputs/phase_b", headers=auth_headers)
    metadata = reply.json()["data"]
    assert metadata["content_not_emitted"] and metadata["market_rows"] == 2
    assert "close" not in metadata and "冻结标题" not in reply.text
    first = service.read_input(db, projection, "phase_b", section="market_rows", expected_hash=metadata["input_hash"], limit=1)
    assert first["next_offset"] == 1 and first["total"] == 2 and not first["reading_recorded"]
    with pytest.raises(ValueError, match="hash"):
        service.read_input(db, projection, "phase_b", section="news_rows", expected_hash="a" * 64)
    with pytest.raises(ValueError):
        service.read_input(db, projection, "phase_b", section="market_rows", expected_hash=metadata["input_hash"], limit=5000)


@pytest.mark.parametrize("wrapper", [lambda x: x, lambda x: {"data": x}, lambda x: {"result": {"output": json.dumps(x)}}, lambda x: [x]])
def test_real_old_submit_route_rejects_historical_marker_before_unwrapping(research, db, client, auth_headers, wrapper):
    from app.models.manual_ai import ManualAITask
    service, run, _, _ = research
    task = ManualAITask(task_type="live_advice", status="pending", input_json="{}")
    db.add(task)
    db.commit()
    before = _business_state(db, task.id, run.id)
    payload = wrapper({"purpose": "historical_research_only", "artifact_type": "historical_research_assessment", "summary": "研究结论"})
    result = client.put(f"/api/manual-ai/tasks/{task.id}/submit", json={"output": payload}, headers=auth_headers)
    assert result.status_code == 400 and "仅供研究" in result.json()["detail"]
    db.expire_all()
    assert _business_state(db, task.id, run.id) == before


@pytest.mark.parametrize("task_type", ["pipeline_decision", "live_advice", "phase_c"])
def test_real_apply_route_rejects_stored_wrapped_research_input_without_business_claim(research, db, client, auth_headers, task_type):
    from app.models.manual_ai import ManualAITask
    _, run, _, _ = research
    task = ManualAITask(task_type=task_type, status="submitted", input_json=json.dumps({"payload": {"purpose": "historical_research_only"}}), output_json='{"summary":"研究"}')
    db.add(task)
    db.commit()
    before = _business_state(db, task.id, run.id)
    result = client.post(f"/api/manual-ai/tasks/{task.id}/apply?push_dingtalk=false", headers=auth_headers)
    assert result.status_code == 400 and "仅供研究" in result.json()["detail"]
    db.expire_all()
    assert _business_state(db, task.id, run.id) == before


def test_normal_submission_is_not_rejected_for_historical_words_in_narrative(research, db, client, auth_headers):
    from app.models.manual_ai import ManualAITask
    task = ManualAITask(task_type="live_advice", status="pending", input_json="{}")
    db.add(task)
    db.commit()
    result = client.put(f"/api/manual-ai/tasks/{task.id}/submit", json={"output": {"summary": "historical_research_only 是前期研究背景，现按正常门禁", "actions": []}}, headers=auth_headers)
    assert result.status_code == 200


def test_old_submit_rejects_actual_independent_assessment_reference_without_top_purpose(research, db, client, auth_headers):
    from app.models.manual_ai import ManualAITask
    service, _, _, request = research
    projection = service.create_projection(db, **request)["projection_id"]
    meta = service.input_metadata(db, projection, "phase_b")
    output = dict(summary="独立研究", findings=[], limitations=["数据缺项"], next_checks=["继续验证"])
    reference = service.save_assessment(db, projection, "phase_b", request_id="save-reference", expected_input_hash=meta["input_hash"], output=output)
    assert "purpose" not in reference and reference["result_type"] == "historical_research_assessment"
    task = ManualAITask(task_type="live_advice", status="pending", input_json="{}")
    db.add(task)
    db.commit()
    response = client.put(f"/api/manual-ai/tasks/{task.id}/submit", json={"output": {"data": reference}}, headers=auth_headers)
    assert response.status_code == 400 and "仅供研究" in response.json()["detail"]


def test_shared_pipeline_apply_rejects_wrapper_before_tracker_or_price_access(research, db, monkeypatch):
    from app.services import pipeline_service
    monkeypatch.setattr(pipeline_service, "init_legacy_path", lambda: pytest.fail("must reject before tracker import/market access"))
    with pytest.raises(ValueError, match="仅供研究"):
        pipeline_service.apply_manual_pipeline_decision(db, 123, {"data": {"purpose": "historical_research_only"}}, decision_task_id=123, push_dingtalk=False)


def test_actual_phase_c_assessment_as_top_level_http_body_is_rejected_before_output_unwrap(research, db, client, auth_headers, monkeypatch):
    from app.models.historical_research import HistoricalResearchAssessment
    from app.models.manual_ai import ManualAITask
    from app.services import manual_ai_service
    service, run, _, request = research
    projection = service.create_projection(db, **request)["projection_id"]
    narrative = dict(summary="历史研究叙述", findings=["历史期间证据"], limitations=["缺指数/未定新闻"], next_checks=["继续核验"])
    bmeta = service.input_metadata(db, projection, "phase_b")
    service.save_assessment(db, projection, "phase_b", request_id="unwrap-b", expected_input_hash=bmeta["input_hash"], output=narrative)
    cmeta = service.input_metadata(db, projection, "phase_c")
    saved = service.save_assessment(db, projection, "phase_c", request_id="unwrap-c", expected_input_hash=cmeta["input_hash"],
        output={**narrative, "tracking_review": "独立Tracker研究，不是正式复盘", "live_review": "独立live研究，不能执行"})
    actual_result = json.loads(db.get(HistoricalResearchAssessment, saved["id"]).result_json)
    assert actual_result["artifact_type"] == "historical_research_assessment"
    assert actual_result["output"]["tracking_review"]
    task = ManualAITask(task_type="phase_c", status="pending", input_json="{}")
    db.add(task)
    db.commit()
    before = _business_state(db, task.id, run.id)
    monkeypatch.setattr(manual_ai_service, "_claim_task_apply", lambda *_: pytest.fail("must not claim a task"))
    # This exact shape formerly lost purpose/artifact_type at body.get('output').
    # Do not add another output wrapper around the real stored result.
    response = client.put(f"/api/manual-ai/tasks/{task.id}/submit", json=actual_result, headers=auth_headers)
    assert response.status_code == 400 and "仅供研究" in response.json()["detail"]
    db.expire_all()
    assert _business_state(db, task.id, run.id) == before
    assert db.get(ManualAITask, task.id).output_json is None


def test_checkpoint_must_match_frozen_task_and_draft_scores_cannot_be_inferred(research, db):
    from app.services import research_workspace as workspace
    service, _, task, request = research
    task.input_json = json.dumps({"run_id": task.run_id, "news": []})
    db.commit()
    with pytest.raises(ValueError, match="bound"):
        service.create_projection(db, **request)


def test_projection_tamper_cannot_be_used_for_research_input(research, db):
    from app.models.historical_research import HistoricalResearchProjection
    service, _, _, request = research
    projection = service.create_projection(db, **request)["projection_id"]
    row = db.get(HistoricalResearchProjection, projection)
    content = json.loads(row.payload_json)
    content["market_rows"][0]["close"] += 1
    row.payload_json = json.dumps(content)
    db.commit()
    with pytest.raises(ValueError, match="integrity"):
        service.input_metadata(db, projection, "phase_b")


def test_cli_evidence_read_requires_context_guard_before_db_access(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("historical_read_test", scripts / "historical_research_read.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    called = []
    monkeypatch.setattr(module, "require_context", lambda *_: (_ for _ in ()).throw(ValueError("guard")))
    monkeypatch.setattr(sys, "argv", ["reader", "read", "--projection", "nonexistent", "--expected-hash", "a" * 64])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2


def test_real_historical_index_adapter_preserves_response_hash_and_period_without_tick_time(research, monkeypatch):
    service, _, _, _ = research
    # Restore the real adapter that the no-network fixture intentionally replaced.
    real = importlib.util.spec_from_file_location("historical_adapter_test", Path(service.__file__))
    module = importlib.util.module_from_spec(real)
    real.loader.exec_module(module)
    import utils.no_proxy_http as http
    from contextlib import contextmanager
    responses = []

    class Session:
        def get(self, url, params, timeout):
            symbol = params["param"].split(",")[0]
            body = {"data": {symbol: {"day": [["2026-10-21", "9", "10", "11", "8", "1000"]]}}}
            raw = json.dumps(body)
            responses.append(raw)
            return SimpleNamespace(text=raw, content=raw.encode(), json=lambda: body, raise_for_status=lambda: None)

    @contextmanager
    def session():
        yield Session()

    monkeypatch.setattr(http, "no_proxy_session", session)
    result = module.fetch_historical_indices("2026-10-21")
    assert len(result) == 3 and all(r["period"] == "2026-10-21" and r["quote_at"] is None and not r["tradable"] for r in result)
    assert all(r["response_sha256"] == hashlib.sha256(raw.encode()).hexdigest() for r, raw in zip(result, responses))


def test_runtime_migration_only_adds_research_and_scoring_audit_tables(app_module, tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text, inspect
    from app import database
    engine = create_engine("sqlite:///" + str(tmp_path / "schema48.db"))
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE _schema_version(key TEXT PRIMARY KEY,value INTEGER NOT NULL)"))
        conn.execute(text("INSERT INTO _schema_version VALUES('current',48)"))
    monkeypatch.setattr(database, "engine", engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()
    assert set(inspect(engine).get_table_names()) == {
        "_schema_version", "historical_research_projections",
        "historical_research_assessments", "scoring_review_blocks",
        "news_collection_cursor",
    }
    with engine.connect() as conn:
        assert conn.execute(text("SELECT value FROM _schema_version WHERE key='current'")).scalar_one() == 51
    engine.dispose()
