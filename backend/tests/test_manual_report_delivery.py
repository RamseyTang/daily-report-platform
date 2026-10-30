import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

import pytest


@pytest.fixture
def delivery(app_module, db, tmp_path, monkeypatch, request):
    from app.services import manual_report_delivery as service
    from app.models.manual_ai import ManualReportBatch, ManualReportReceipt, ManualReportSendRequest, ManualReportAttempt
    for model in (ManualReportAttempt, ManualReportSendRequest, ManualReportReceipt, ManualReportBatch):
        db.query(model).delete()
    db.commit()
    monkeypatch.setattr(service, "_LOCK_FILE", str(tmp_path / "delivery.lock"))
    target = {"webhook": "https://example.invalid/robot?access_token=never-store-token", "secret": "never-store-secret"}
    targets = {service._hash(target["webhook"]): target}
    monkeypatch.setattr(service, "_configured_targets", lambda *_: dict(targets))
    if not request.node.name.startswith("test_single_http_transport_classification"):
        monkeypatch.setattr(service, "_send_one", lambda *_: (_ for _ in ()).throw(AssertionError("unmocked send")))
    return service, targets


@pytest.fixture
def saved_task(app_module, db, delivery):
    from app.models.manual_ai import ManualAITask
    from app.models.live_trading import LiveAdvice
    from app.models.analysis import AnalysisRun
    run = AnalysisRun(run_date=date(2026, 10, 21), market_snapshot_date=date(2026, 10, 20), status="completed", trigger="manual")
    db.add(run)
    db.flush()
    task = ManualAITask(task_type="live_advice", status="applied", notification_state="skipped", run_id=run.id,
                        input_json="{}", output_json='{"summary":"原结论"}')
    db.add(task)
    db.flush()
    advice = LiveAdvice(account_id=1, manual_task_id=task.id, run_id=task.run_id, summary="保存结论", actions_json="[]", created_at=datetime(2026, 10, 21, 18))
    db.add(advice)
    db.flush()
    result = dict(id=advice.id, summary="保存结论", actions=[], strategy_notes="原策略", created_at="2026-10-21 18:00:00")
    task.result_ref = json.dumps(result, ensure_ascii=False)
    db.commit()
    return task


def test_prepare_preview_is_durable_idempotent_authenticated_and_not_business_apply(saved_task, delivery, db, client, auth_headers, monkeypatch):
    from app.models.manual_ai import ManualReportBatch, ManualReportSendRequest
    from app.services import manual_ai_service
    service, targets = delivery
    monkeypatch.setattr(manual_ai_service, "apply_task", lambda *_args, **_kwargs: pytest.fail("must not apply"))
    endpoint = f"/api/manual-ai/tasks/{saved_task.id}/notification"
    assert client.get(endpoint).status_code == 401
    assert client.post(endpoint + "/prepare", json={"request_id": "prepare1", "reason": "补发"}).status_code == 401
    status = client.get(endpoint, headers=auth_headers).json()["data"]
    assert status["original_state"] == "skipped" and status["can_prepare"]
    first = client.post(endpoint + "/prepare", json={"request_id": "prepare1", "reason": "补发"}, headers=auth_headers)
    assert first.status_code == 200
    preview = first.json()["data"]
    second = client.post(endpoint + "/prepare", json={"request_id": "prepare2", "reason": "重复点击"}, headers=auth_headers)
    assert second.json()["data"]["batch_id"] == preview["batch_id"]
    assert "已保存实盘运营建议" in preview["title"]
    assert preview["title"].startswith("2026-10-20")
    assert "研究日期 2026-10-20 / 建议保存时间 2026-10-21" in preview["chunks"][0]["content"]
    assert "不包含完整日报" in preview["chunks"][0]["content"]
    serialized = json.dumps(preview)
    assert "never-store-token" not in serialized and "never-store-secret" not in serialized
    assert db.query(ManualReportBatch).count() == 1
    assert db.query(ManualReportSendRequest).count() == 0
    db.refresh(saved_task)
    assert saved_task.status == "applied" and saved_task.notification_state == "skipped"


def test_send_durably_claims_before_network_and_does_not_repeat_after_restart(saved_task, delivery, db, monkeypatch):
    from app.database import SessionLocal
    from app.models.manual_ai import ManualReportReceipt, ManualAITask
    service, _ = delivery
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    calls = []

    def sent(target, title, content):
        with SessionLocal() as restarted:
            assert restarted.query(ManualReportReceipt).filter_by(batch_id=preview["batch_id"]).one().state == "unknown"
            assert restarted.get(ManualAITask, saved_task.id).notification_state == "skipped"
        calls.append(content)
        return "sent", None

    monkeypatch.setattr(service, "_send_one", sent)
    result = service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")
    assert result["state"] == "sent"
    with SessionLocal() as restarted:
        assert service.send_notification(restarted, saved_task.id, batch_id=preview["batch_id"], request_id="send1")["state"] == "sent"
        assert service.send_notification(restarted, saved_task.id, batch_id=preview["batch_id"], request_id="send2")["state"] == "sent"
    assert len(calls) == 1


def test_timeout_unknown_requires_explicit_new_attempt_and_keeps_audit(saved_task, delivery, db, monkeypatch):
    service, targets = delivery
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    calls = []

    def timeout(*_):
        calls.append(1)
        raise TimeoutError("contains-secret-webhook-that-must-not-be-stored")

    monkeypatch.setattr(service, "_send_one", timeout)
    result = service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")
    assert result["state"] == "unknown" and result["requires_unknown_confirmation"]
    assert "contains-secret" not in json.dumps(result)
    assert service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")["state"] == "unknown"
    with pytest.raises(service.DeliveryConflict, match="必须显式确认"):
        service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send2")
    targets.clear()
    result = service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send3", confirm_unknown=True, reason="接受可能重复")
    assert result["state"] == "unknown"  # missing target cannot erase uncertainty
    with pytest.raises(service.DeliveryConflict):
        service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send4")
    target = {"webhook": "https://example.invalid/robot?access_token=never-store-token", "secret": "never-store-secret"}
    targets[service._hash(target["webhook"])] = target
    monkeypatch.setattr(service, "_send_one", lambda *_: ("sent", None))
    result = service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send5", confirm_unknown=True, reason="已核对接受重复风险")
    assert result["state"] == "sent"
    assert [a["state"] for a in result["receipts"][0]["attempts"]] == ["unknown", "sent"]
    assert len(calls) == 1


def test_concurrent_different_requests_send_each_cell_once(saved_task, delivery, db, monkeypatch):
    from app.database import SessionLocal
    service, _ = delivery
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    task_id = saved_task.id
    calls = []

    def slow_send(*_):
        calls.append(1)
        time.sleep(0.05)
        return "sent", None

    monkeypatch.setattr(service, "_send_one", slow_send)

    def submit(index):
        with SessionLocal() as session:
            return service.send_notification(session, task_id, batch_id=preview["batch_id"], request_id=f"send{index}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert all(r["state"] == "sent" for r in results)
    assert len(calls) == 1


def test_partial_targets_chunks_only_retry_failed_cells(saved_task, delivery, db, monkeypatch):
    service, targets = delivery
    targets[service._hash("https://example.invalid/two")] = {"webhook": "https://example.invalid/two", "secret": ""}
    monkeypatch.setattr(service, "_CHUNK_SIZE", 50)
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    assert preview["chunk_count"] > 1
    calls = []
    failed_title = preview["chunks"][0]["title"]

    def first(target, title, content):
        calls.append((target["webhook"], title))
        return ("failed", "provider_rejected") if target["webhook"].endswith("/two") and title == failed_title else ("sent", None)

    monkeypatch.setattr(service, "_send_one", first)
    result = service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")
    assert result["state"] == "partial_failed"
    first_count = len(calls)
    service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")
    assert len(calls) == first_count
    monkeypatch.setattr(service, "_send_one", lambda *args: (calls.append(1) or "sent", None))
    result = service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send2")
    assert result["state"] == "sent"
    assert len(calls) == first_count + 1


def test_missing_targets_or_saved_sources_block_without_task_mutation(saved_task, delivery, db):
    from app.models.live_trading import LiveAdvice
    service, targets = delivery
    targets.clear()
    assert not service.notification_status(db, saved_task.id)["can_prepare"]
    with pytest.raises(service.DeliveryConflict, match="未配置"):
        service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    db.query(LiveAdvice).filter_by(manual_task_id=saved_task.id).delete()
    db.commit()
    assert "缺少" in service.notification_status(db, saved_task.id)["blocked_reason"]
    db.refresh(saved_task)
    assert saved_task.notification_state == "skipped"


def test_removed_target_blocks_and_same_request_does_not_send_later(saved_task, delivery, db, monkeypatch):
    service, targets = delivery
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    original_targets = dict(targets)
    targets.clear()
    result = service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")
    assert result["state"] == "failed"
    assert all(r["state"] == "blocked" and not r["attempts"] for r in result["receipts"])
    targets.update(original_targets)
    calls = []
    monkeypatch.setattr(service, "_send_one", lambda *_: (calls.append(1) or "sent", None))
    service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")
    assert calls == []
    assert service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send2")["state"] == "sent"
    assert calls == [1]


def test_tampered_snapshot_hash_blocks_before_transport(saved_task, delivery, db):
    from app.models.manual_ai import ManualReportBatch
    service, _ = delivery
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    batch = db.get(ManualReportBatch, preview["batch_id"])
    chunks = json.loads(batch.chunks_json)
    chunks[0]["content"] += "改写"
    batch.chunks_json = json.dumps(chunks)
    db.commit()
    with pytest.raises(service.DeliveryConflict, match="校验失败"):
        service.send_notification(db, saved_task.id, batch_id=batch.id, request_id="send1")


@pytest.mark.parametrize("state", ["sent", "pending"])
def test_original_sent_or_unresolved_pending_cannot_prepare(saved_task, delivery, db, state):
    service, _ = delivery
    saved_task.notification_state = state
    db.commit()
    with pytest.raises(service.DeliveryConflict):
        service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")


def test_original_unknown_needs_explicit_confirmation_before_first_send(saved_task, delivery, db):
    service, _ = delivery
    saved_task.notification_state = "unknown"
    db.commit()
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="核对未知结果")
    assert preview["requires_unknown_confirmation"]
    with pytest.raises(service.DeliveryConflict):
        service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")


def test_changed_source_cannot_overwrite_or_send_prepared_snapshot(saved_task, delivery, db):
    service, _ = delivery
    preview = service.prepare_notification(db, saved_task.id, request_id="p1", reason="补发")
    changed = json.loads(saved_task.result_ref)
    changed["summary"] = "结果变更"
    saved_task.result_ref = json.dumps(changed)
    db.commit()
    with pytest.raises(service.DeliveryConflict, match="来源已变化"):
        service.prepare_notification(db, saved_task.id, request_id="p2", reason="新快照")
    with pytest.raises(service.DeliveryConflict, match="来源已变化"):
        service.send_notification(db, saved_task.id, batch_id=preview["batch_id"], request_id="send1")


def test_saved_retrospect_identity_and_account_sections_are_preserved(app_module, delivery, db):
    from app.models.manual_ai import ManualAITask
    from app.models.daily_retrospect import DailyRetrospect
    service, _ = delivery
    task = ManualAITask(task_type="phase_c", status="applied", notification_state="skipped", run_id=12346)
    db.add(task)
    db.flush()
    db.query(DailyRetrospect).filter_by(date=date(2026, 10, 20)).delete()
    row = DailyRetrospect(date=date(2026, 10, 20), run_id=task.run_id,
                          verdict="原复盘", metrics_json=json.dumps({"manual_ai_task_id": task.id}))
    db.add(row)
    db.flush()
    result = dict(id=row.id, date="2026-10-20", run_date="2026-10-21", verdict="原复盘", retrospect_sections={
        "tracking_review": {"verdict": "tracker结论", "highlights": ["tracker证据"]},
        "live_review": {"verdict": "live结论", "lessons": ["live教训"]}, "integration_thoughts": []})
    task.result_ref = json.dumps(result)
    db.commit()
    preview = service.prepare_notification(db, task.id, request_id="p1", reason="补发复盘")
    content = "".join(c["content"] for c in preview["chunks"])
    assert all(text in content for text in ("Tracker 复盘", "实盘复盘", "tracker证据", "live教训", "2026-10-21"))
    row.metrics_json = json.dumps({"manual_ai_task_id": task.id + 1})
    db.commit()
    assert "覆盖" in service.notification_status(db, task.id)["blocked_reason"]


@pytest.mark.parametrize("status,body,expected", [(500, {"errcode": 0}, "unknown"), (200, {}, "unknown"), (200, {"errcode": 1}, "failed"), (200, {"errcode": 0}, "sent")])
def test_single_http_transport_classification(delivery, monkeypatch, status, body, expected):
    from types import SimpleNamespace
    service, targets = delivery
    calls = []
    monkeypatch.setattr(service.requests, "post", lambda *a, **k: (calls.append(k) or SimpleNamespace(status_code=status, json=lambda: body)))
    assert service._send_one(next(iter(targets.values())), "标题", "内容")[0] == expected
    assert len(calls) == 1


def test_schema48_is_additive_and_idempotent(app_module, tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text, inspect
    from app import database
    engine = create_engine("sqlite:///" + str(tmp_path / "schema47.db"))
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE _schema_version (key TEXT PRIMARY KEY,value INTEGER NOT NULL)"))
        conn.execute(text("INSERT INTO _schema_version VALUES ('current',47)"))
    monkeypatch.setattr(database, "engine", engine)
    database._migrate_runtime_columns()
    database._migrate_runtime_columns()
    tables = set(inspect(engine).get_table_names())
    assert {"manual_report_batches", "manual_report_receipts", "manual_report_send_requests", "manual_report_attempts"} <= tables
    with engine.connect() as conn:
        assert conn.execute(text("SELECT value FROM _schema_version WHERE key='current'")).scalar() == database.SCHEMA_HEAD
    engine.dispose()
