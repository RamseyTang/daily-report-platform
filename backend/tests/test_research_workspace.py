import copy
import importlib.util
import json
from pathlib import Path

import pytest

from app.services import research_workspace as r


def bundle(rows=None, task=1):
    return r.prepare({'id': task, 'run_id': 142, 'task_type': 'pipeline_scoring',
                      'input_json': {'news': rows if rows is not None else [
                          {'title': 'Issuer bond', 'content': 'Planned 21bn, not issued.',
                           'source': 'Issuer', 'url': 'https://example.org/a', 'pub_time': '2026-09-22'},
                          {'title': 'Meeting', 'content': ''}]}}, '2026-09-22')


def test_bundle_integrity_and_metadata():
    b = bundle()
    assert b['records'][1]['text_hash'] is None
    b['payload']['news'][0]['pub_time'] = '2026-09-23'
    with pytest.raises(ValueError):
        r.validate_bundle(b)


def test_receipts_are_explicit_and_not_reading_certification():
    b = bundle()
    with pytest.raises(ValueError):
        r.receipt(b, 0, level='cached_content', quote='issued 21bn', analyst='research')
    with pytest.raises(ValueError):
        r.receipt(b, True, level='title', quote='Issuer', analyst='research')
    content = r.receipt(b, 0, level='cached_content', quote='Planned 21bn', analyst='research')
    result = r.coverage(b, [content, content])
    assert result['cached_content_receipts'] == 1
    assert result['title_receipts'] == 0 and result['missing_title_indices'] == [0, 1]
    assert not result['human_reading_verified']
    assert r.coverage(bundle(task=2), [content])['rejected_receipts'] == 1


def test_delta_changes_metadata_not_scores_or_receipts():
    old = bundle()
    receipt = r.receipt(old, 0, level='cached_content', quote='Planned 21bn', analyst='research')
    rows = copy.deepcopy(old['payload']['news'])
    rows[0]['pub_time'] = '2026-09-23'
    rows[0]['source'] = 'Repost'
    new = bundle(rows, task=2)
    result = r.delta(new, old, [receipt])['rows']
    assert result[0]['status'] == 'same_text_metadata_changed'
    assert not result[0]['score_reusable'] and not result[0]['receipt_created']
    assert result[1]['status'] == 'needs_reading'
    rows[0]['content'] = 'Issued 21bn; not planned.'
    assert r.delta(bundle(rows), old, [receipt])['rows'][0]['status'] == 'needs_reading'


def test_shadow_never_discards_duplicate_dates_or_missing_content():
    b = bundle([{'title': 'Bond Issued', 'content': 'A', 'pub_time': '2026-09-21'},
                {'title': 'Bond Issued', 'content': 'B', 'pub_time': '2026-09-22'},
                {'title': 'Bond planned', 'content': ''}])
    result = r.shadow_groups(b)
    assert result['groups'][0]['indices'] == [0, 1]
    assert result['original_count'] == 3 and not result['production_filtering']
    assert not result['scores_propagated']


def test_immutable_artifact_and_checkpoint(tmp_path):
    value = {'a': 1}
    path = r.save_artifact(tmp_path, 'reports', value)
    assert r.save_artifact(tmp_path, 'reports', value) == path
    path.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError):
        r.save_artifact(tmp_path, 'reports', value)
    with pytest.raises(ValueError):
        r.save_artifact(tmp_path, '../escape', value)
    cp = r.checkpoint(bundle(), stage='research', unresolved=['original filing'], next_action='read filing')
    assert not cp['submission_authorized']


def test_render_single_canonical_object_preserves_scope_and_sources():
    report = {'title': 'Research', 'market_date': '2026-09-22', 'analysis_date': '2026-09-23',
              'account_scope': 'live_paused', 'changes': ['New issuance'], 'decisions': [],
              'risks': ['Original missing'], 'next_checks': ['Read original'], 'sources': ['https://example.org']}
    md = r.render_report(report)
    assert 'live_paused' in md and 'Original missing' in md and 'https://example.org' in md
    assert r.render_report(report) == md


def measurement():
    return dict(input_hash='abc', market_date='2026-09-22', model='same-model', cutoff='2026-09-22T23:00',
                tool_policy='same', critical_event_ids=['risk1'], holding_event_ids=['hold1'], pending_rule_ids=['stop1'],
                unsupported_claims=0, date_errors=0, account_errors=0, unread_claims=0,
                usage={'input': 10000, 'cached_input': 8000, 'output': 100, 'model_calls': 4})


def test_quality_gate_and_accounting_no_cached_double_count():
    baseline = measurement()
    trial = measurement()
    trial['usage']['input'] = 9000
    result = r.evaluate(baseline, trial)
    assert result['comparable_quality_pass'] and not result['production_promotion']
    assert result['usage']['trial']['total'] == 9100
    trial['critical_event_ids'] = []
    assert not r.evaluate(baseline, trial)['comparable_quality_pass']
    trial = measurement()
    trial['date_errors'] = 1
    assert not r.evaluate(baseline, trial)['comparable_quality_pass']
    assert not r.evaluate({}, {})['comparable_quality_pass']


def test_cli_page_is_bounded_without_dropping_rows():
    path = Path(__file__).resolve().parents[1] / 'scripts' / 'research_workspace.py'
    spec = importlib.util.spec_from_file_location('research_cli', path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    b = bundle([{'title': str(i), 'content': 'x' * 2000} for i in range(10)])
    indices, offset = [], 0
    while offset is not None:
        result = cli.page(b, offset, max_chars=1600)
        assert len(json.dumps(result, ensure_ascii=False)) <= 1600
        indices.extend(x['index'] for x in result['data'])
        offset = result['next_offset']
    assert indices == list(range(10))
    oversized = cli.page(b, max_chars=1000, body=True)
    assert not oversized['data'] and oversized['next_offset'] == 0
    assert oversized['oversized_index'] == 0


def test_thesis_incremental_state_and_account_boundary():
    old = {'thesis_id': 'poly', 'scope': 'research', 'as_of': '2026-09-21',
           'next_review': '2026-09-22', 'conclusion': 'wait', 'invalidation': 'cash weakens',
           'evidence': [{'id': 'bond', 'source': 'issuer', 'available_at': '2026-09-21T17:00:00+08:00',
                         'fact': 'planned', 'content_hash': 'a' * 64}], 'unresolved': ['cash use']}
    new = copy.deepcopy(old)
    new['as_of'] = '2026-09-22'
    new['evidence'][0]['fact'] = 'issued'
    new['evidence'][0]['content_hash'] = 'b' * 64
    result = r.thesis_delta(old, new)
    assert result['changed'] == ['bond'] and result['review_due']
    assert not result['automatic_decision'] and 'price' in result['must_refresh']
    new['scope'] = 'tracker'
    with pytest.raises(ValueError):
        r.thesis_delta(old, new)
    new = copy.deepcopy(old)
    new['as_of'] = '2026-09-22'
    new['evidence'][0]['available_at'] = '2026-09-22T23:30:00-07:00'
    with pytest.raises(ValueError):
        r.thesis_delta(old, new)


@pytest.mark.parametrize('key,value', [('task_id', 2), ('run_id', 999),
                                     ('market_date', '2026-09-23'), ('task_type', 'live_advice')])
def test_bundle_identity_is_bound(key, value):
    b = bundle()
    b[key] = value
    with pytest.raises(ValueError):
        r.validate_bundle(b)


@pytest.mark.parametrize('ids', [[None], [''], [True], [1], [[]]])
def test_invalid_quality_ids_fail_closed(ids):
    baseline, trial = measurement(), measurement()
    baseline['critical_event_ids'] = ids
    trial['critical_event_ids'] = ids
    assert not r.evaluate(baseline, trial)['comparable_quality_pass']


def test_linked_artifact_directory_rejected(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    root = tmp_path / 'root'
    root.mkdir()
    try:
        (root / 'reports').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Host does not permit creating test symlinks')
    with pytest.raises(ValueError):
        r.save_artifact(root, 'reports', {'a': 1})
    assert not list(outside.iterdir())


def test_windows_reparse_attribute_rejected(tmp_path, monkeypatch):
    original = Path.lstat
    def lstat(path):
        if path == tmp_path:
            return type('Stat', (), {'st_file_attributes': 0x400})()
        return original(path)
    monkeypatch.setattr(Path, 'lstat', lstat)
    # Avoid platform-specific Path.is_symlink internals consuming the fake stat.
    monkeypatch.setattr(Path, 'is_symlink', lambda _: False)
    with pytest.raises(ValueError):
        r.save_artifact(tmp_path, 'reports', {'a': 1})


def test_cli_content_address_is_checked(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts' / 'research_workspace.py'
    spec = importlib.util.spec_from_file_location('research_cli_identity', path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    b = bundle()
    wrong = tmp_path / 'renamed.json'
    wrong.write_text(json.dumps(b), encoding='utf-8')
    with pytest.raises(ValueError):
        cli.load_bundle(wrong)
    good = r.save_artifact(tmp_path, 'bundles', b)
    assert cli.load_bundle(good) == b


def test_batch_validation_is_constant_and_preserves_checks(monkeypatch):
    b = bundle([{'title': str(i), 'content': 'body'} for i in range(100)])
    original = r.validate_bundle
    calls = []
    def counted(value):
        calls.append(1)
        return original(value)
    monkeypatch.setattr(r, 'validate_bundle', counted)
    rows = [{'index': i, 'level': 'title', 'quote': str(i), 'analyst': 'owner'}
            for i in range(100)]
    receipts = r.receipt_batch(b, rows)
    assert len(calls) == 2
    calls.clear()
    assert r.coverage(b, receipts)['complete_title_receipts']
    assert len(calls) == 2
    receipts[0]['text_hash'] = 'tampered'
    assert r.coverage(b, receipts)['rejected_receipts'] == 1
    rows[0]['quote'] = 'not present'
    with pytest.raises(ValueError):
        r.receipt_batch(b, rows)


def test_batch_exit_detects_input_mutation(monkeypatch):
    b = bundle()
    original = r._receipt
    def mutate(*args, **kwargs):
        value = original(*args, **kwargs)
        b['payload']['news'][0]['content'] = 'changed'
        return value
    monkeypatch.setattr(r, '_receipt', mutate)
    with pytest.raises(ValueError):
        r.receipt_batch(b, [{'index': 0, 'level': 'title', 'quote': 'Issuer', 'analyst': 'owner'}])


def test_progress_resume_preserves_draft_and_only_remaining_titles(tmp_path):
    b = bundle()
    first = r.save_progress(tmp_path, b, rows=[{'index': 0, 'level': 'title',
                            'quote': 'Issuer', 'analyst': 'owner'}], stage='screening',
                            unresolved=['read second title'], next_action='continue',
                            draft={'scores': [{'index': 0, 'score': 1}]})
    cp = json.loads(Path(first['checkpoint']).read_text(encoding='utf-8'))
    task = {'id': b['task_id'], 'run_id': b['run_id'], 'task_type': b['task_type'],
            'input_json': b['payload'], 'status': 'pending'}
    resumed = r.resume_progress(tmp_path, b, cp, task)
    assert resumed['remaining_titles'] == 1 and resumed['next_title_index'] == 1
    assert resumed['draft_hash'] == first['draft_hash']
    task['status'] = 'applied'
    assert 'do not resubmit' in r.resume_progress(tmp_path, b, cp, task)['next_action']
    second = r.save_progress(tmp_path, b, rows=[{'index': 1, 'level': 'title',
                             'quote': 'Meeting', 'analyst': 'owner'}], stage='research',
                             unresolved=[], next_action='read bodies', previous=cp)
    assert second['remaining_titles'] == 0
    task['id'] = 999
    with pytest.raises(ValueError):
        r.resume_progress(tmp_path, b, cp, task)
    receipt_path = r.artifact_path(tmp_path, 'receipts', cp['receipt_artifacts'][0] + '.json')
    receipt_path.write_text('[]', encoding='utf-8')
    with pytest.raises(ValueError):
        r.save_progress(tmp_path, b, rows=[], stage='research', unresolved=[],
                        next_action='continue', previous=cp)
