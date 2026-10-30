import copy
import json
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

import pytest


@pytest.fixture
def frozen_run(app_module, db, tmp_path, monkeypatch):
    from app.api import pipeline
    from app.services import pipeline_service, manual_stage_freeze as freeze
    from app.models.analysis import AnalysisRun
    from app.models.manual_ai import ManualAITask
    from app.models.snapshot import DailyIndex
    from app.services.pipeline.cache import StageCache
    now = datetime(2026, 10, 22, 8, 50)
    monkeypatch.setattr(freeze, "local_now", lambda: now)
    monkeypatch.setattr(pipeline_service, "local_now", lambda: now)
    monkeypatch.setattr(pipeline_service, "pipeline_market_date", lambda day, value: date(2026, 10, 21) if value < datetime(2026, 10, 22, 9, 15) else date(2026, 10, 22))
    monkeypatch.setitem(pipeline_service._pipeline_state, "running", False)
    monkeypatch.setattr(pipeline, "_PIPELINE_LOCK_PATH", tmp_path / "pipeline.lock")
    db.query(AnalysisRun).filter_by(status="running").update({AnalysisRun.status: "completed"})
    db.query(DailyIndex).filter_by(date=date(2026, 10, 21)).delete()
    run = AnalysisRun(run_date=date(2026, 10, 22), started_at=datetime(2026, 10, 22, 8, 41), market_snapshot_date=date(2026, 10, 21), status="manual_waiting", trigger="manual")
    db.add(run)
    db.flush()
    path = str(tmp_path / f"stages_run_{run.id}.pkl")
    monkeypatch.setattr(freeze, "_stage_cache_path", lambda run_id: path)
    raw = [{"title": "真实冻结新闻", "content": "完整原文" * 250, "source": "test", "pub_time": "2026-10-22 08:00:00"}]
    inputs = {"run_id": run.id, "raw_news_count": 1, "news": freeze._news_preview(raw)}
    task = ManualAITask(run_id=run.id, task_type="pipeline_scoring", status="pending", input_json=json.dumps(inputs), output_json=None)
    db.add(task)
    db.commit()
    cache = StageCache(path)
    cache.data = dict(raw_news=raw, raw_news_collected_at=1792630000.0, raw_news_window_start="2026-10-20T23:08:00", raw_news_window_end="2026-10-22T08:41:00", news_source_health={"frozen": True})
    cache._persist()
    quote = dict(price=10, quote_at="2026-10-21T15:00:03", captured_at="2026-10-22T08:49:00", quote_source="tencent", time_quality="upstream", is_final=True, market_phase="close")
    indices = {name: dict(quote, raw_payload_hash="a" * 64, change_pct=1, volume=100, turnover=1000) for name in ("上证指数", "深证成指", "创业板指")}
    bundle = dict(market_data={"indices": indices, "sector_flow": {}}, macro_data={"cpi": {}}, snapshot={f"{i:06d}": dict(quote) for i in range(1000)})
    monkeypatch.setattr(freeze, "_collect_bundle", lambda *_: copy.deepcopy(bundle))
    return freeze, pipeline_service, run, task, path, bundle


def test_freeze_preserves_news_and_provider_provenance_then_idempotently_reuses_after_open(frozen_run, db, monkeypatch):
    from app.models.snapshot import DailyIndex
    freeze, pipeline_service, run, task, path, bundle = frozen_run
    before = freeze._strict_cache(path).data
    result = freeze.freeze_manual_input(db, run.id)
    assert result["macro_status"] == "degraded" and not result["idempotent"]
    after = freeze._strict_cache(path)
    for key, value in before.items():
        assert after.get(key) == value
    assert after.get("snapshot") == bundle["snapshot"]
    assert result["news_binding"]["cutoff"] == before["raw_news_window_end"]
    rows = db.query(DailyIndex).filter_by(date=date(2026, 10, 21)).all()
    assert len(rows) == 3
    assert all(row.quote_at == datetime(2026, 10, 21, 15, 0, 3) and row.source == "tencent" for row in rows)
    monkeypatch.setattr(pipeline_service, "local_now", lambda: datetime(2026, 10, 22, 10))
    monkeypatch.setattr(freeze, "_collect_bundle", lambda *_: pytest.fail("must not collect on retry"))
    assert freeze.freeze_manual_input(db, run.id)["idempotent"]
    db.refresh(task)
    assert task.status == "pending" and task.output_json is None


@pytest.mark.parametrize("field", ["raw_news", "input", "window"])
def test_binding_mismatch_fails_closed_without_recollection(frozen_run, db, monkeypatch, field):
    freeze, _, run, task, path, _ = frozen_run
    freeze.freeze_manual_input(db, run.id)
    cache = freeze._strict_cache(path)
    if field == "raw_news":
        cache.data["raw_news"][0]["content"] += "修改600字之后原文"
    elif field == "window":
        cache.data["raw_news_window_end"] = "2026-10-22T09:00:00"
    else:
        inputs = json.loads(task.input_json)
        inputs["extra"] = "changed"
        task.input_json = json.dumps(inputs)
        db.commit()
    cache._persist()
    monkeypatch.setattr(freeze, "_collect_bundle", lambda *_: pytest.fail("must not recollect changed input"))
    with pytest.raises(freeze.ManualFreezeConflict):
        freeze.freeze_manual_input(db, run.id)


def test_date_fence_after_collection_does_not_publish_or_persist(frozen_run, db, monkeypatch):
    from app.models.snapshot import DailyIndex
    freeze, pipeline_service, run, _, path, bundle = frozen_run
    before = open(path, "rb").read()

    def crossed(_):
        monkeypatch.setattr(pipeline_service, "local_now", lambda: datetime(2026, 10, 22, 9, 15))
        return copy.deepcopy(bundle)

    monkeypatch.setattr(freeze, "_collect_bundle", crossed)
    with pytest.raises(RuntimeError, match="缺少历史阶段缓存"):
        freeze.freeze_manual_input(db, run.id)
    assert open(path, "rb").read() == before
    assert db.query(DailyIndex).filter_by(date=date(2026, 10, 21)).count() == 0
    assert not __import__("os").path.exists(path + ".manual-freeze.pkl")


@pytest.mark.parametrize("broken", ["index_date", "index_source", "snapshot_date", "snapshot_capture", "snapshot_intraday"])
def test_real_quote_evidence_missing_or_misdated_never_freezes(frozen_run, db, monkeypatch, broken):
    freeze, _, run, _, path, bundle = frozen_run
    bad = copy.deepcopy(bundle)
    if broken.startswith("index"):
        bad["market_data"]["indices"]["上证指数"]["quote_at" if broken == "index_date" else "quote_source"] = "2026-10-22T09:00:00" if broken == "index_date" else "unknown"
    else:
        for row in bad["snapshot"].values():
            if broken == "snapshot_intraday":
                row.update(quote_at="2026-10-21T14:30:00", is_final=False, market_phase="intraday")
            else:
                row["quote_at" if broken == "snapshot_date" else "captured_at"] = "2026-10-22T09:00:00" if broken == "snapshot_date" else ""
    monkeypatch.setattr(freeze, "_collect_bundle", lambda *_: bad)
    with pytest.raises(freeze.ManualFreezeConflict):
        freeze.freeze_manual_input(db, run.id)
    assert not freeze._strict_cache(path).has("snapshot")


def test_receipt_survives_cache_failure_and_retry_after_date_boundary(frozen_run, db, monkeypatch):
    freeze, pipeline_service, run, _, path, _ = frozen_run
    real_atomic = freeze._atomic_pickle

    def fail_publish(target, data):
        if target == path:
            raise OSError("simulated cache replace failure")
        real_atomic(target, data)

    monkeypatch.setattr(freeze, "_atomic_pickle", fail_publish)
    with pytest.raises(OSError):
        freeze.freeze_manual_input(db, run.id)
    assert __import__("os").path.exists(path + ".manual-freeze.pkl")
    assert not freeze._strict_cache(path).has("snapshot")
    monkeypatch.setattr(freeze, "_atomic_pickle", real_atomic)
    monkeypatch.setattr(pipeline_service, "local_now", lambda: datetime(2026, 10, 22, 10))
    monkeypatch.setattr(freeze, "_collect_bundle", lambda *_: pytest.fail("journal retry cannot collect"))
    assert freeze.freeze_manual_input(db, run.id)["idempotent"]


def test_hostflight_thread_race_cannot_interleave_pipeline_or_duplicate_collection(frozen_run, db, monkeypatch):
    from app.database import SessionLocal
    from app.api import pipeline
    freeze, _, run, _, _, bundle = frozen_run
    entered, release = threading.Event(), threading.Event()
    run_id = run.id

    def slow_collect(_):
        entered.set()
        assert release.wait(5)
        return copy.deepcopy(bundle)

    monkeypatch.setattr(freeze, "_collect_bundle", slow_collect)

    def first():
        with SessionLocal() as session:
            return freeze.freeze_manual_input(session, run_id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first)
        assert entered.wait(5)
        assert not pipeline._acquire_pipeline_lock()
        with pytest.raises(freeze.ManualFreezeConflict, match="正在运行"):
            freeze.freeze_manual_input(db, run_id)
        release.set()
        assert future.result(timeout=5)["market_date"] == "2026-10-21"


def test_manual_binding_ignores_ttl_but_auto_news_retains_original_ttl(frozen_run, db):
    freeze, pipeline_service, run, task, path, _ = frozen_run
    cache = freeze._strict_cache(path)
    assert pipeline_service._is_news_stage_cache_stale(cache, ttl_seconds=0)
    freeze.bind_manual_news(cache, task, run.id)
    assert not pipeline_service._is_news_stage_cache_stale(cache, ttl_seconds=0)
    assert freeze.validate_manual_news_binding(cache, db=db, run_id=run.id)
    cache.data["raw_news"][0]["content"] += "被改写"
    with pytest.raises(freeze.ManualFreezeConflict):
        pipeline_service._is_news_stage_cache_stale(cache, ttl_seconds=-1)


def test_endpoint_requires_admin_and_refuses_completed_run(frozen_run, db, client, auth_headers):
    freeze, _, run, _, _, _ = frozen_run
    url = f"/api/pipeline/{run.id}/freeze-manual-input"
    assert client.post(url).status_code == 401
    run.status = "completed"
    db.commit()
    assert client.post(url, headers=auth_headers).status_code == 409


@pytest.mark.parametrize("stage", ["market_data", "snapshot", "macro_data", "receipt"])
def test_resume_verifies_all_frozen_market_hashes_and_complete_receipt(frozen_run, db, stage):
    freeze, _, run, _, path, _ = frozen_run
    freeze.freeze_manual_input(db, run.id)
    cache = freeze._strict_cache(path)
    assert freeze.validate_manual_market_binding(cache, date(2026, 10, 21), run_id=run.id)
    if stage == "receipt":
        cache.data.pop(freeze.MARKET_MARKER)
    elif stage == "snapshot":
        cache.data[stage]["000001"]["price"] += 1
    else:
        cache.data[stage]["changed"] = True
    with pytest.raises(freeze.ManualFreezeConflict):
        freeze.validate_manual_market_binding(cache, date(2026, 10, 21), run_id=run.id)


def test_submit_claim_waits_until_freeze_publication_and_then_keeps_scored_cache(frozen_run, db, monkeypatch):
    from app.database import SessionLocal
    from app.models.manual_ai import ManualAITask
    freeze, _, run, task, path, _ = frozen_run
    in_fence, release, claimed = threading.Event(), threading.Event(), threading.Event()
    real_persist = freeze.persist_frozen_indices
    task_id, run_id = task.id, run.id

    def slow_persist(*args, **kwargs):
        in_fence.set()
        assert release.wait(5)
        return real_persist(*args, **kwargs)

    monkeypatch.setattr(freeze, "persist_frozen_indices", slow_persist)

    def freezing():
        with SessionLocal() as session:
            return freeze.freeze_manual_input(session, run_id)

    def submitting_then_apply_cache():
        with SessionLocal() as session:
            session.query(ManualAITask).filter_by(id=task_id, status="pending").update({ManualAITask.status: "submitted"})
            session.commit()
            claimed.set()
            scored = freeze._strict_cache(path)
            scored.data["analyzed_news"] = [{"title": "保留评分"}]
            scored._persist()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(freezing)
        assert in_fence.wait(5)
        second = pool.submit(submitting_then_apply_cache)
        assert not claimed.wait(0.15)
        release.set()
        assert first.result(timeout=5)["snapshot_coverage"]["required_final"]
        second.result(timeout=5)
    assert freeze._strict_cache(path).get("analyzed_news") == [{"title": "保留评分"}]


def test_existing_true_final_index_provenance_is_never_overwritten(frozen_run, db):
    from app.models.snapshot import DailyIndex
    freeze, _, run, _, path, _ = frozen_run
    row = DailyIndex(date=date(2026, 10, 21), index_name="上证指数", price=10,
        source="other_real_provider", quote_at=datetime(2026, 10, 21, 15, 1),
        captured_at=datetime(2026, 10, 21, 16), is_final=True, market_phase="close")
    db.add(row)
    db.commit()
    with pytest.raises(freeze.ManualFreezeConflict, match="禁止覆盖"):
        freeze.freeze_manual_input(db, run.id)
    db.refresh(row)
    assert row.source == "other_real_provider" and row.quote_at == datetime(2026, 10, 21, 15, 1)
    assert not freeze._strict_cache(path).has("snapshot")
