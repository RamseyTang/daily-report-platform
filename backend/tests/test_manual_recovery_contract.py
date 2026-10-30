from datetime import timedelta
import json
import pytest
from app.models.manual_ai import ManualAITask
from app.services import manual_ai_service as manual, research_watch_store as store
from app.services.research_watch_daily import build_daily_watch_context
from tests.test_research_watch_store import journal
from tests.test_research_watch_closure import seed, receipt


def test_recovery_hints_respect_lease_and_result():
    now = manual.local_now()
    task = ManualAITask(status='finalizing', applying_at=now)
    assert manual.task_recovery_state(task)['allowed'] is False
    task.error_msg = 'recorded failure'
    assert manual.task_recovery_state(task)['allowed'] is True
    task.status = 'applying'
    task.error_msg = None
    task.applying_at = now - timedelta(seconds=manual.APPLY_LEASE_SECONDS + 1)
    assert manual.task_recovery_state(task)['allowed'] is True
    task.result_ref = '{}'
    assert manual.task_recovery_state(task)['allowed'] is False


def test_recovery_never_requests_notification(app_module, db, monkeypatch):
    task = ManualAITask(task_type='phase_c', status='finalizing', error_msg='failed')
    db.add(task)
    db.commit()
    seen = []
    monkeypatch.setattr(manual, 'apply_task', lambda *args, **kwargs: seen.append(kwargs) or {'ok': True})
    assert manual.recover_task(db, task.id) == {'ok': True}
    assert seen == [{'push_dingtalk': False}]
    task.status = 'applied'
    db.commit()
    with pytest.raises(manual.ManualTaskStateConflictError):
        manual.recover_task(db, task.id)


def test_reconcile_unchanged_item_across_unrelated_revision(journal):
    seed()
    frozen = build_daily_watch_context(path=journal, at=store.now())
    a = store.load_queue()['artifact']
    a['supplement_budget'] = 2
    store.save_revision(a, 1)
    out = receipt(frozen)
    assert store.apply_daily_receipts(out, frozen, 'normal')['status'] == 'conflict'
    result = store.apply_daily_receipts(out, frozen, 'rebase', reconcile_revision=2, reconcile_reason='Unrelated budget change verified')
    assert result['status'] == 'synced'
    assert store.apply_daily_receipts(out, frozen, 'rebase', reconcile_revision=2, reconcile_reason='Unrelated budget change verified') == result
    history = store.load_queue()['artifact']['candidates'][0]['daily_reviews']
    assert len(history) == 1
    assert history[0]['source_revision'] == 1
    assert history[0]['reconciled_from_revision'] == 2


def test_reconcile_never_overwrites_changed_evidence(journal):
    seed()
    frozen = build_daily_watch_context(path=journal, at=store.now())
    a = store.load_queue()['artifact']
    a['candidates'][0]['why_not_buy'] = 'New evidence arrived'
    store.save_revision(a, 1)
    result = store.apply_daily_receipts(receipt(frozen), frozen, 'changed', reconcile_revision=2, reconcile_reason='Compare current facts')
    assert result['status'] == 'conflict'
    assert result['changed_ids'] == ['test-1']
    assert store.load_queue()['revision'] == 2


def test_failed_journal_sync_is_persisted_without_reapplying(app_module, db, monkeypatch, journal):
    task = ManualAITask(task_type='pipeline_decision', status='applied',
        input_json=json.dumps({'research_watch': {'closure_version': 1, 'available': True, 'revision': 1}}),
        output_json='{}', result_ref='{"record_id": 42}')
    db.add(task)
    db.commit()
    def failed(*args, **kwargs):
        raise OSError('journal unavailable')
    monkeypatch.setattr(store, 'apply_daily_receipts', failed)
    result = manual._sync_applied_research_review(db, task.id, {'record_id': 42})
    assert result['research_watch_sync']['status'] == 'failed'
    assert json.loads(db.get(ManualAITask, task.id).result_ref) == result
    assert db.get(ManualAITask, task.id).status == 'applied'


def test_recovery_api_requires_admin_and_refuses_active_lease(app_module, db, client, auth_headers):
    task = ManualAITask(task_type='phase_c', status='finalizing', applying_at=manual.local_now())
    db.add(task)
    db.commit()
    url = f'/api/manual-ai/tasks/{task.id}/recover'
    assert client.post(url).status_code in (401, 403)
    assert client.post(url, headers=auth_headers).status_code == 409
    assert db.get(ManualAITask, task.id).status == 'finalizing'


@pytest.mark.parametrize('status,old_lease,error', [
    ('applying', True, None), ('finalizing', True, None), ('finalizing', False, 'recoverable failure')])
def test_heartbeat_between_read_and_claim_prevents_takeover(app_module, db, monkeypatch, status, old_lease, error):
    from sqlalchemy.orm import Session
    from types import SimpleNamespace
    now = manual.local_now()
    task = ManualAITask(task_type='phase_c', status=status, apply_token='original-owner',
        applying_at=now - timedelta(seconds=manual.APPLY_LEASE_SECONDS + 5) if old_lease else None,
        created_at=now - timedelta(seconds=manual.APPLY_LEASE_SECONDS + 5), error_msg=error)
    db.add(task)
    db.commit()
    task_id = task.id
    def renew_before_compare():
        with Session(db.bind) as owner:
            row = owner.get(ManualAITask, task_id)
            row.applying_at = now
            row.error_msg = None
            owner.commit()
        return SimpleNamespace(hex='recovery-owner')
    monkeypatch.setattr(manual.uuid, 'uuid4', renew_before_compare)
    with pytest.raises(manual.ManualTaskApplyingError):
        manual._claim_task_apply(db, task_id)
    db.expire_all()
    assert db.get(ManualAITask, task_id).apply_token == 'original-owner'
    assert db.get(ManualAITask, task_id).applying_at == now


def test_delayed_sync_failure_cannot_overwrite_success(app_module, db):
    task = ManualAITask(task_type='pipeline_decision', status='applied', result_ref='{"record_id": 42}')
    db.add(task)
    db.commit()
    original = task.result_ref
    success = {'record_id': 42, 'research_watch_sync': {'status': 'synced', 'revision': 3}}
    assert manual._persist_research_sync_result(db, task.id, original, success) == success
    delayed = {'record_id': 42, 'research_watch_sync': {'status': 'failed'}}
    assert manual._persist_research_sync_result(db, task.id, original, delayed) == success
    assert json.loads(db.get(ManualAITask, task.id).result_ref) == success
