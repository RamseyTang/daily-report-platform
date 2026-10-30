import json
from pathlib import Path

import pytest

from app.services import research_workspace as rw
from app.services import research_handoff as h


@pytest.fixture
def sample(tmp_path):
    task = {'id': 42, 'run_id': 9, 'task_type': 'pipeline_decision', 'status': 'pending',
            'input_json': {'news': [{'title': 'risk', 'content': 'source text'}],
                           'candidate_pool': [{'code': '000001'}], 'state_audit': {'account': []}}}
    bundle = rw.prepare(task, '2026-10-15')
    saved = rw.save_progress(tmp_path, bundle, rows=[], stage='decision',
                             unresolved=['original source missing'], next_action='read original')
    progress = json.loads(Path(saved['checkpoint']).read_text())
    evidence = rw.save_artifact(tmp_path, 'evaluations', {'finding': 'not verified'})
    notes = {'next_stage': 'decision', 'owner': 'ResearchMai', 'completed_actions': [],
             'judgments': [{'text': 'wait for evidence',
                            'evidence': [{'kind': 'evaluations', 'hash': evidence.stem}]}],
             'unresolved': [], 'next_action': 'read original', 'do_not_repeat': ['do not start another run']}
    return tmp_path, task, bundle, progress, notes


def packet(sample):
    root, task, bundle, progress, notes = sample
    result = h.create(root, bundle, progress, task, notes)
    return rw._load_artifact(root, 'checkpoints', result['hash'])


def test_round_trip_preserves_unresolved_without_raw_payload(sample):
    p = packet(sample)
    assert 'original source missing' in p['unresolved']
    assert 'source text' not in json.dumps(p)
    assert p['coverage']['remaining_titles'] == 1
    result = h.resume(sample[0], p, sample[1])
    assert result['submission_authorized'] is False
    assert result['action'] == 'review_required_evidence_before_submit'


def test_evidence_ledger_survives_handoff_with_missing_work(sample):
    root, task, bundle, progress, notes = sample
    import hashlib
    original = root / 'original.txt'
    original.write_text('Unreviewed limiting clause', encoding='utf-8')
    ledger = {'version': 1, 'task_id': bundle['task_id'], 'input_hash': bundle['input_hash'],
              'sources': [{'id':'filing', 'path':str(original),
                           'sha256':hashlib.sha256(original.read_bytes()).hexdigest(),
                           'page_count':1, 'pages':[{'number':1,'text':'Unreviewed limiting clause',
                                                    'visual_required':False}]}],
              'inventory_review': {}, 'receipts': []}
    path = rw.save_artifact(root, 'checkpoints', ledger)
    notes['evidence_progress'] = {'kind': 'checkpoints', 'hash': path.stem}
    p = packet(sample)
    assert p['evidence_status']['status'] == 'blocked'
    assert p['evidence_progress']['hash'] == path.stem
    result = h.resume(root, p, task)
    assert result['recovery']['evidence_status']['status'] == 'blocked'
    assert result['recovery']['evidence_status']['next_unread'] == {
        'source':'filing', 'page':1, 'start':0, 'end':26}
    assert not result['submission_authorized']


@pytest.mark.parametrize('status,action', [
    ('applied', 'stop_no_reapply'), ('cancelled', 'stop_find_current_task'),
    ('failed', 'inspect_error_no_retry'), ('applying', 'wait_using_existing_helper'),
    ('finalizing', 'wait_using_existing_helper'), ('strange', 'inspect_unknown_state'),
    ('submitted', 'verify_current_audit_before_explicit_apply')])
def test_resume_uses_live_status(sample, status, action):
    p = packet(sample)
    sample[1]['status'] = status
    result = h.resume(sample[0], p, sample[1])
    assert result['action'] == action
    assert result['recovery']['next_action'] == action
    assert result['recovery']['historical_next_action'] == 'read original'
    assert 'historical_handoff' in result


@pytest.mark.parametrize('field,value', [('id', 43), ('run_id', 10), ('task_type', 'phase_c')])
def test_live_identity_change_fails(sample, field, value):
    p = packet(sample)
    sample[1][field] = value
    with pytest.raises(ValueError):
        h.resume(sample[0], p, sample[1])


def test_changed_input_fails_not_silently_rebased(sample):
    p = packet(sample)
    sample[1]['input_json']['state_audit']['account'].append({'cash': 1})
    with pytest.raises(ValueError):
        h.resume(sample[0], p, sample[1])


def test_missing_or_modified_evidence_fails(sample):
    p = packet(sample)
    ref = p['judgments'][0]['evidence'][0]
    path = rw.artifact_path(sample[0], ref['kind'], ref['hash'] + '.json')
    path.write_text('{}')
    with pytest.raises(ValueError):
        h.resume(sample[0], p, sample[1])


@pytest.mark.parametrize('bad', [[], [{'kind': 'evaluations', 'hash': '../secret'}]])
def test_judgments_need_valid_evidence(sample, bad):
    sample[4]['judgments'][0]['evidence'] = bad
    with pytest.raises(ValueError):
        packet(sample)


def test_long_notes_rejected_not_truncated(sample):
    sample[4]['unresolved'] = ['x' * 401]
    with pytest.raises(ValueError):
        packet(sample)


def test_unknown_fields_rejected(sample):
    sample[4]['raw_news'] = []
    with pytest.raises(ValueError):
        packet(sample)


def test_rejected_receipt_cannot_transfer(sample):
    sample[3]['bundle_hash'] = 'bad'
    with pytest.raises(ValueError):
        packet(sample)


def test_index_preserves_changed_and_removed_sections(sample):
    previous = sample[2]
    task = dict(sample[1], input_json={'news': previous['payload']['news'], 'other': 1})
    current = rw.prepare(task, '2026-10-16')
    result = h.section_index(current, previous)
    assert result['removed_sections'] == ['candidate_pool', 'state_audit']
    assert result['sections'][0]['change'] == 'unchanged'
    assert not result['reuse_authorized']


def test_read_pages_without_creating_receipts(sample):
    b = rw.prepare(dict(sample[1], input_json={'news': [], 'rows': list(range(50))}), '2026-10-15')
    result = h.read_section(b, '/rows', limit=3)
    assert result['data'] == [0, 1, 2]
    assert result['next_offset'] == 3
    assert not result['reading_recorded']
    assert h.read_section(b, '/rows', offset=48)['next_offset'] is None


def test_oversized_objects_and_rows_are_not_truncated(sample):
    b = rw.prepare(dict(sample[1], input_json={'news': [], 'big': {'text': 'x'*2000},
                                             'rows': ['x'*2000]}), '2026-10-15')
    assert 'data' not in h.read_section(b, '/big', max_chars=512)
    result = h.read_section(b, '/rows', max_chars=512)
    assert result['data'] == [] and result['next_offset'] == 0
    assert result['oversized_pointer'] == '/rows/0'


@pytest.mark.parametrize('pointer', ['', '/news/-1'])
def test_invalid_pointer(sample, pointer):
    with pytest.raises(ValueError):
        h.read_section(sample[2], pointer)


def test_pointer_escape(sample):
    b = rw.prepare(dict(sample[1], input_json={'news': [], 'a/b': {'~': 3}}), '2026-10-15')
    assert h.read_section(b, '/a~1b/~0')['data'] == 3


def test_field_changes_not_full_payload(sample):
    new = rw.prepare(dict(sample[1], input_json={'news': [], 'state_audit': {'account': [], 'fresh': True}}), '2026-10-15')
    row = next(r for r in h.section_index(new, sample[2])['sections'] if r['section'] == 'state_audit')
    assert row['changed_fields'] == ['fresh']


def test_contract_check_reports_omission_without_authorizing(sample):
    inp = dict(sample[1]['input_json'], research_decision_contract={
        'codes': ['000001'], 'forced_codes': []}, research_watch={'available': True, 'due_ids': []})
    b = rw.prepare(dict(sample[1], input_json=inp), '2026-10-15')
    result = h.check_decision(b, {'rec_result': {'research_dispositions': []}})
    assert result['status'] == 'issues' and result['issue_count'] == 1
    assert result['submission_authorized'] is False
    assert h.check_decision(sample[2], {})['status'] == 'legacy_contract_unavailable'
