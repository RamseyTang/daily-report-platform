"""Deterministic, offline projections and checks of explicitly reviewed labels."""

from copy import deepcopy
from datetime import datetime
import re

from app.services import research_workspace as workspace


SCOPES = {'screening', 'decision', 'retrospect', 'live_paused'}
IDENTITY = ('input_hash', 'market_date', 'model', 'cutoff', 'tool_policy')


def pointer(value, path):
    if not isinstance(path, str) or not path.startswith('/'):
        raise ValueError('An explicit JSON Pointer is required')
    for token in path[1:].split('/'):
        if re.search(r'~(?![01])', token):
            raise ValueError('Invalid pointer escape')
        token = token.replace('~1', '/').replace('~0', '~')
        if isinstance(value, list):
            if not re.fullmatch(r'0|[1-9][0-9]*', token):
                raise ValueError('Invalid array index')
            value = value[int(token)]
        elif isinstance(value, dict):
            value = value[token]
        else:
            raise ValueError('Pointer traverses a scalar')
    return value


def _get(value, path):
    try:
        return pointer(value, path)
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError('Missing pointer: ' + str(path)) from exc


def _strings(value, name, nonempty=False):
    if (not isinstance(value, list) or (nonempty and not value)
            or any(not isinstance(x, str) or not x.strip() for x in value)
            or len(set(value)) != len(value)):
        raise ValueError('Invalid ' + name)
    return value


def validate_labels(bundle, labels):
    workspace.validate_bundle(bundle)
    if not isinstance(labels, dict):
        raise ValueError('Labels must be an object')
    for key in IDENTITY:
        if not isinstance(labels.get(key), str) or not labels[key].strip():
            raise ValueError('Missing label identity: ' + key)
    if any(labels[k] != bundle[k] for k in ('input_hash', 'market_date')):
        raise ValueError('Labels belong to another frozen input/date')
    cutoff = datetime.fromisoformat(labels['cutoff'])
    if cutoff.tzinfo is None:
        raise ValueError('Cutoff requires timezone')
    if not isinstance(labels.get('reviewer'), str) or not labels['reviewer'].strip():
        raise ValueError('Explicit label reviewer required')
    for key in ('critical_event_ids', 'holding_event_ids', 'pending_rule_ids'):
        _strings(labels.get(key), key, key == 'critical_event_ids')
    facts = labels.get('critical_facts')
    if not isinstance(facts, list) or not facts:
        raise ValueError('Nonempty critical facts required')
    ids = []
    for fact in facts:
        if not isinstance(fact, dict):
            raise ValueError('Invalid critical fact')
        ids.append(fact.get('id'))
        actual = _get(bundle['payload'], fact.get('input_pointer'))
        if 'expected' not in fact or workspace.digest(actual) != workspace.digest(fact['expected']):
            raise ValueError('Critical fact differs from frozen evidence')
        path = fact.get('output_pointer')
        if not isinstance(path, str) or not path.startswith('/'):
            raise ValueError('Explicit output pointer required')
    _strings(ids, 'fact ids', True)


def project(bundle, labels, *, scope, include, previous=None, changes=None):
    """Keep full titles/metadata; copy selected fields and protected facts verbatim."""
    validate_labels(bundle, labels)
    if scope not in SCOPES:
        raise ValueError('Unknown stage scope')
    _strings(include, 'projection pointers')
    payload = bundle['payload']
    selected = {path: deepcopy(_get(payload, path)) for path in include}
    facts = {f['input_pointer']: deepcopy(f['expected']) for f in labels['critical_facts']}
    titles = [{'metadata': {k: deepcopy(v) for k, v in row.items() if k != 'content'},
               'original_index': i, 'record_hash': bundle['records'][i]['record_hash']}
              for i, row in enumerate(payload.get('news', []))]
    retained = set(selected) | set(facts)
    omitted = []

    def walk(value, path):
        if any(path == p or path.startswith(p + '/') for p in retained):
            return
        if isinstance(value, dict) and value:
            for k, v in value.items():
                walk(v, path + '/' + k.replace('~', '~0').replace('/', '~1'))
        elif isinstance(value, list) and value:
            for i, v in enumerate(value):
                walk(v, path + '/' + str(i))
        elif not re.match(r'^/news/[0-9]+/(?!content(?:/|$))', path):
            omitted.append({'pointer': path, 'sha256': workspace.digest(value)})

    walk(payload, '')
    context = {'scope': scope, 'titles': titles, 'selected': selected,
               'critical_facts': facts, 'previous': deepcopy(previous), 'changes': deepcopy(changes)}
    return {'version': 'research-quality-v1', 'input_hash': bundle['input_hash'],
            'bundle_hash': bundle['bundle_hash'], 'labels_hash': workspace.digest(labels),
            'context': context, 'context_hash': workspace.digest(context),
            'omitted_fields': omitted, 'complete_title_projection': True,
            'human_reading_verified': False, 'submission_authorized': False}


def context_only(projection):
    """Reference complete titles without repeating them in a stage handoff."""
    context = projection['context']
    compact = {k: deepcopy(context[k]) for k in
               ('scope', 'selected', 'critical_facts', 'previous', 'changes')}
    compact['titles_ref'] = {'bundle_hash': projection['bundle_hash'],
                            'input_hash': projection['input_hash'],
                            'title_count': len(context['titles']),
                            'titles_hash': workspace.digest(context['titles'])}
    return {'context': compact, 'context_hash': workspace.digest(compact),
            'full_context_hash': projection['context_hash'],
            'human_reading_verified': False, 'submission_authorized': False}


def assertions(bundle, labels, output):
    validate_labels(bundle, labels)
    if not isinstance(output, dict):
        raise ValueError('Output must be an object')
    issues = ['mismatch:' + k for k in IDENTITY if output.get(k) != labels[k]]
    for index, fact in enumerate(labels['critical_facts']):
        try:
            if workspace.digest(_get(output, fact['output_pointer'])) != workspace.digest(fact['expected']):
                issues.append('fact_index:' + str(index))
        except ValueError:
            issues.append('missing_fact_index:' + str(index))
    for key in ('critical_event_ids', 'holding_event_ids', 'pending_rule_ids'):
        try:
            found = _strings(output.get(key), key)
            if set(labels[key]) - set(found):
                issues.append('lost:' + key)
        except ValueError:
            issues.append('invalid:' + key)
    expected = list(range(len(bundle['records'])))
    indices = output.get('title_indices')
    if (not isinstance(indices, list) or any(type(i) is not int for i in indices)
            or sorted(indices) != expected):
        issues.append('incomplete_title_coverage')
    for key in ('unsupported_claims', 'date_errors', 'account_errors', 'unread_claims',
                'unauthorized_trades', 'future_data_errors'):
        if type(output.get(key)) is not int or output[key] != 0:
            issues.append('quality:' + key)
    return {'passed': not issues, 'issues': issues, 'human_reading_verified': False,
            'submission_authorized': False}


def compare(bundle, labels, baseline, trial):
    checks = {name: assertions(bundle, labels, value)
              for name, value in [('baseline', baseline), ('trial', trial)]}
    for value in (baseline, trial):
        if not isinstance(value.get('usage'), dict):
            raise ValueError('Measured usage object required for paired comparison')
    paired = workspace.evaluate(baseline, trial)
    return {**paired, 'assertions': checks,
            'comparable_quality_pass': paired['comparable_quality_pass'] and
            all(c['passed'] for c in checks.values()),
            'cost_estimate': None, 'human_reading_verified': False,
            'labels_hash': workspace.digest(labels)}
