import copy
import importlib.util
import json
from pathlib import Path

import pytest

from app.services import research_quality as q
from app.services import research_workspace as w


@pytest.fixture
def sample():
    design = json.loads((Path(__file__).parent / 'fixtures/research_quality/cases.json').read_text())
    rows = [{'title': c['title'], 'content': json.dumps(c['content']),
             'source': 'synthetic fixture', 'pub_time': '2026-09-30',
             'trust_level': 'fixture', 'facts': c['content']} for c in design['cases']]
    b = w.prepare({'id': 1, 'run_id': 2, 'task_type': 'research',
                   'input_json': {'news': rows, 'unrelated': {'large': 'not selected'}}}, '2026-09-29')
    labels = {'input_hash': b['input_hash'], 'market_date': b['market_date'],
              'model': 'fixed-model', 'cutoff': '2026-09-30T09:00:00+08:00',
              'tool_policy': 'offline-v1', 'reviewer': design['reviewer'],
              'critical_event_ids': [c['id'] for c in design['cases']],
              'holding_event_ids': [], 'pending_rule_ids': [],
              'critical_facts': [{'id': c['id'], 'input_pointer': f'/news/{i}/facts',
                                  'output_pointer': '/facts/' + c['id'], 'expected': c['content']}
                                 for i, c in enumerate(design['cases'])]}
    out = {k: copy.deepcopy(labels[k]) for k in q.IDENTITY}
    out.update({k: copy.deepcopy(labels[k]) for k in
                ('critical_event_ids', 'holding_event_ids', 'pending_rule_ids')})
    out.update(facts={c['id']: c['content'] for c in design['cases']},
               title_indices=list(range(len(rows))),
               usage={'input': 100, 'cached_input': 70, 'output': 10, 'model_calls': 1})
    out.update({k: 0 for k in ('unsupported_claims', 'date_errors', 'account_errors',
                              'unread_claims', 'unauthorized_trades', 'future_data_errors')})
    return b, labels, out


@pytest.mark.parametrize('scope', sorted(q.SCOPES))
def test_projection_preserves_evidence_and_titles(sample, scope):
    b, labels, _ = sample
    before = w.digest(b)
    result = q.project(b, labels, scope=scope, include=[], previous={'conclusion': 'paused'})
    assert result == q.project(b, labels, scope=scope, include=[], previous={'conclusion': 'paused'})
    assert w.digest(b) == before
    assert [r['metadata']['title'] for r in result['context']['titles']] == [r['title'] for r in b['payload']['news']]
    assert result['context']['critical_facts'] == {f['input_pointer']: f['expected'] for f in labels['critical_facts']}
    assert '/news/0/content' in [x['pointer'] for x in result['omitted_fields']]
    assert result['context']['titles'][0]['metadata']['trust_level'] == 'fixture'
    assert not result['human_reading_verified']
    selected = q.project(b, labels, scope=scope, include=['/news/0/content'])
    assert '/news/0/content' not in [x['pointer'] for x in selected['omitted_fields']]


@pytest.mark.parametrize('fact', ['formal_policy', 'old_repost', 'region_units', 'cross_day',
                                 'paused_live', 'missing_data', 'negation'])
def test_each_critical_fact_loss_fails(sample, fact):
    b, labels, out = sample
    assert q.assertions(b, labels, out)['passed']
    out['facts'][fact] = {'incorrect': True}
    assert not q.assertions(b, labels, out)['passed']


def test_pair_usage_and_no_cost(sample):
    b, labels, out = sample
    result = q.compare(b, labels, out, copy.deepcopy(out))
    assert result['comparable_quality_pass']
    assert result['usage']['trial']['total'] == 110
    assert result['usage']['trial']['uncached_input'] == 30
    assert result['cost_estimate'] is None


@pytest.mark.parametrize('field,value', [('cached_input', 101), ('input', -1),
                                        ('output', True), ('model_calls', 1.5)])
def test_bad_usage_fails(sample, field, value):
    b, labels, out = sample
    trial = copy.deepcopy(out)
    trial['usage'][field] = value
    assert not q.compare(b, labels, out, trial)['comparable_quality_pass']


@pytest.mark.parametrize('field', q.IDENTITY)
def test_unpaired_fails(sample, field):
    b, labels, out = sample
    trial = copy.deepcopy(out)
    trial[field] = 'different'
    assert not q.compare(b, labels, out, trial)['comparable_quality_pass']


@pytest.mark.parametrize('change', ['title', 'event', 'future', 'trade', 'baseline'])
def test_failclosed_coverage_and_errors(sample, change):
    b, labels, out = sample
    trial = copy.deepcopy(out)
    if change == 'title':
        trial['title_indices'] = [True]
    elif change == 'event':
        trial['critical_event_ids'] = []
    elif change == 'future':
        trial['future_data_errors'] = 1
    elif change == 'trade':
        trial['unauthorized_trades'] = 1
    else:
        out['account_errors'] = 1
    assert not q.compare(b, labels, out, trial)['comparable_quality_pass']


def test_invalid_labels_bundle_and_scope(sample):
    b, labels, out = sample
    with pytest.raises(ValueError):
        q.project(b, labels, scope='all', include=[])
    with pytest.raises(ValueError):
        q.project(b, labels, scope='decision', include=['/missing'])
    labels['critical_facts'][0]['expected'] = False
    with pytest.raises(ValueError):
        q.assertions(b, labels, out)
    b['payload']['news'][0]['title'] = 'tampered'
    with pytest.raises(ValueError):
        q.assertions(b, labels, out)


@pytest.mark.parametrize('key,value', [('reviewer', ''), ('critical_facts', []),
                                      ('critical_event_ids', []),
                                      ('cutoff', '2026-09-30T09:00:00')])
def test_incomplete_labels_failclosed(sample, key, value):
    b, labels, out = sample
    labels[key] = value
    with pytest.raises(ValueError):
        q.assertions(b, labels, out)


def test_missing_usage_allows_assertions_not_pair(sample):
    b, labels, out = sample
    del out['usage']
    assert q.assertions(b, labels, out)['passed']
    with pytest.raises(ValueError):
        q.compare(b, labels, out, out)


def test_original_metadata_not_overwritten(sample):
    b, labels, _ = sample
    payload = copy.deepcopy(b['payload'])
    payload['news'][0].update(original_index=999, record_hash='source hash')
    b = w.prepare({'id': 1, 'input_json': payload}, b['market_date'])
    labels['input_hash'] = b['input_hash']
    row = q.project(b, labels, scope='screening', include=[])['context']['titles'][0]
    assert row['original_index'] == 0
    assert row['metadata']['original_index'] == 999
    assert row['metadata']['record_hash'] == 'source hash'


def test_cli_existing_output_and_malformed_json(sample, tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location('quality_cli', Path(__file__).parents[1] / 'scripts/research_quality.py')
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    paths = []
    for i, value in enumerate(sample):
        p = tmp_path / f'{i}.json'
        p.write_text(json.dumps(value), encoding='utf-8')
        paths.append(str(p))
    monkeypatch.setattr('sys.argv', ['quality', 'assert', '--bundle', paths[0], '--labels', paths[1], '--input', paths[2]])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)['passed']
    Path(paths[2]).write_text('{"x":1,"x":2}')
    assert cli.main() == 2
    assert not json.loads(capsys.readouterr().out)['passed']
    Path(paths[2]).write_text('{"x":NaN}')
    assert cli.main() == 2


@pytest.mark.parametrize('size', [7, 4000])
def test_cli_compact_artifacts_and_context_bound(sample, tmp_path, monkeypatch, capsys, size):
    spec = importlib.util.spec_from_file_location('quality_compact_cli', Path(__file__).parents[1] / 'scripts/research_quality.py')
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    b, labels, _ = sample
    payload = copy.deepcopy(b['payload'])
    payload['news'].extend([{'title': 'Large news title ' + 'x' * 300,
                             'content': 'omitted body ' * 100}] * (size - 7))
    b = w.prepare({'id': 1, 'input_json': payload}, b['market_date'])
    labels['input_hash'] = b['input_hash']
    bp, lp = tmp_path / 'bundle.json', tmp_path / 'labels.json'
    bp.write_text(json.dumps(b), encoding='utf-8')
    lp.write_text(json.dumps(labels), encoding='utf-8')
    root_args = ['--artifact-root', str(tmp_path / 'artifacts')]

    def run(args):
        monkeypatch.setattr('sys.argv', ['quality', *args, *root_args])
        assert cli.main() == 0
        raw = capsys.readouterr().out
        return raw, json.loads(raw)

    raw, frozen = run(['freeze', '--input', str(bp)])
    assert len(raw) < 2500
    assert frozen['title_count'] == size and frozen['omitted_count'] == 0
    assert cli.load(frozen['artifact_path']) == b
    args = ['project', '--bundle', str(bp), '--labels', str(lp), '--scope', 'decision']
    raw, summary = run(args)
    assert len(raw) < 2500
    full = cli.load(summary['artifact_path'])
    assert Path(summary['artifact_path']).stem == w.digest(full) == summary['artifact_hash']
    assert len(full['context']['titles']) == size
    assert summary['omitted_count'] >= size
    raw, compact = run([*args, '--context-only'])
    assert len(raw) < 7000
    assert 'titles' not in compact['context'] and 'omitted_fields' not in compact
    ref = compact['context']['titles_ref']
    assert ref['title_count'] == size
    assert ref['titles_hash'] == w.digest(full['context']['titles'])
    assert compact['context_hash'] == w.digest(compact['context'])
    assert compact['context']['critical_facts'] == full['context']['critical_facts']
    assert not compact['human_reading_verified']
    _, explicit = run([*args, '--full'])
    assert explicit == full
    _, explicit = run(['freeze', '--input', str(bp), '--full'])
    assert explicit == b


@pytest.mark.parametrize('scenario', ['json_key', 'path', 'argument', 'fact_id'])
def test_cli_errors_do_not_echo_sensitive_values(sample, tmp_path, monkeypatch, capsys, scenario):
    spec = importlib.util.spec_from_file_location('quality_safe_cli', Path(__file__).parents[1] / 'scripts/research_quality.py')
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    secret = 'PRIVATE_SENTINEL_12345'
    path = tmp_path / 'bad.json'
    path.write_text(json.dumps({secret: 1})[:-1] + ',"' + secret + '":2}')
    args = ['freeze', '--input', str(path)]
    if scenario == 'path':
        args = ['freeze', '--input', str(tmp_path / secret)]
    elif scenario == 'argument':
        args = ['project', '--scope', secret]
    elif scenario == 'fact_id':
        b, labels, out = sample
        labels['critical_facts'][0]['id'] = secret
        out['facts'] = {}
        paths = []
        for i, value in enumerate((b, labels, out)):
            p = tmp_path / f'{i}.json'
            p.write_text(json.dumps(value))
            paths.append(str(p))
        args = ['assert', '--bundle', paths[0], '--labels', paths[1], '--input', paths[2]]
    monkeypatch.setattr('sys.argv', ['quality', *args])
    assert cli.main() in (1, 2)
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
