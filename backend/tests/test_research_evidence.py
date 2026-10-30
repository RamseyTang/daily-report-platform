import copy
import hashlib

import pytest

from app.services import research_evidence as ev


def test_layout_risk_policy_binds_visual_flags_and_requires_actual_basis(ledger):
    source = ledger['sources'][0]
    source['path'] = str(__import__('pathlib').Path(source['path']).with_suffix('.pdf'))
    __import__('pathlib').Path(source['path']).write_bytes(b'Original wording')
    source['visual_policy'] = 'layout_risk_v1'
    for page in source['pages']:
        page['layout_assessment'] = {'reviewer': 'analyst', 'basis': 'native single-column prose checked for extraction defects',
            'risks': [], 'page_hash': ev.rw.digest(page['text'])}
        page['visual_required'] = False
    old = ev.scope_hash(source)
    assert not any('visual_review_missing' in i for i in ev.check(ledger)['issues'])
    source['pages'][0]['visual_required'] = True
    assert ev.scope_hash(source) != old
    assert any('page1:visual_review_missing' in i for i in ev.check(ledger)['issues'])
    source['pages'][0]['visual_required'] = False
    source['pages'][0]['layout_assessment']['risks'] = ['table']
    assert any('page1:visual_review_missing' in i for i in ev.check(ledger)['issues'])


@pytest.fixture
def ledger(tmp_path):
    original = tmp_path / 'original.txt'
    original.write_text('Original wording', encoding='utf-8')
    return {'version': 1, 'task_id': 432, 'input_hash': 'a' * 64,
            'inventory_review': {'complete': True, 'reviewer': 'audit', 'scope': 'material originals'},
            'receipts': [], 'sources': [{
                'id': 'filing', 'path': str(original),
                'sha256': hashlib.sha256(original.read_bytes()).hexdigest(),
                'page_count': 2, 'parse_complete': True, 'page_inventory_reviewer': 'audit',
                'pages': [{'number': 1, 'text': 'Amount is proposed, not paid. ' * 200, 'visual_required': False},
                          {'number': 2, 'text': 'Approval required; cancellation possible.', 'visual_required': True,
                           'visual_review': {'reviewer': 'audit', 'status': 'verified', 'findings': 'Table and footer checked'}}],
                'interpretation': {'analyst': 'research', 'conclusion': 'Not realized cash',
                    'quantities_units_periods': 'Proposed amount, not revenue, current proposal period',
                    'limitations': 'Requires approval', 'counter_evidence': 'Withdrawal or failure to approve',
                    'citations': [{'page': 2, 'quote': 'Approval required'}],
                    'independent_review': {'reviewer': 'audit', 'verdict': 'accepted', 'notes': 'Verified proposal vs paid and approval condition'}}
            }]}


def read_all(state):
    for page in state['sources'][0]['pages']:
        offset = 0
        while offset is not None:
            chunk = ev.fragment(state, 'filing', page['number'], offset)
            receipt = dict(chunk['receipt_template'], analyst='research', confirmed_read=True)
            ev.verify_receipt(state, receipt)
            state['receipts'].append(receipt)
            offset = chunk['next_offset']
    return state


def test_new_freeze_rejects_implicit_full_without_changing_legacy_read(ledger, tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path
    source = tmp_path / 'draft.json'
    source.write_text(json.dumps(ledger), encoding='utf-8')
    result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/research_evidence.py'),
        'freeze', '--root', str(tmp_path / 'workspace'), '--input', str(source)], capture_output=True, text=True)
    assert result.returncode == 2
    assert 'Select decision_scope' in result.stderr
    assert not (tmp_path / 'workspace').exists()
    assert ev.check(read_all(ledger))['status'] == 'evidence_checks_recorded'


def test_full_read_and_review_never_certifies_understanding(ledger):
    result = ev.check(read_all(ledger))
    assert result['status'] == 'evidence_checks_recorded'
    assert not result['human_understanding_verified'] and not result['submission_authorized']


def test_read_does_not_auto_ack_or_clear_debt(ledger):
    ev.fragment(ledger, 'filing', 1, 0)
    result = ev.check(ledger)
    assert result['status'] == 'blocked' and result['remaining'][0]['start'] == 0


def test_gap_survives_out_of_order_duplicate_receipts(ledger):
    read_all(ledger)
    first = ledger['receipts'].pop(0)
    ledger['receipts'].append(copy.deepcopy(ledger['receipts'][0]))
    result = ev.check(ledger)
    assert result['remaining'][0] == {'source': 'filing', 'page': 1, 'start': 0, 'end': 3000}
    ledger['receipts'].append(first)
    assert ev.check(ledger)['status'] == 'evidence_checks_recorded'


@pytest.mark.parametrize('field,value', [('page_hash', 'bad'), ('end', 6000), ('confirmed_read', False), ('analyst','')])
def test_invalid_receipt_rejected(ledger, field, value):
    receipt = dict(ev.fragment(ledger,'filing',1,0)['receipt_template'],analyst='reader',confirmed_read=True)
    receipt[field] = value
    ledger['receipts'] = [receipt]
    with pytest.raises(ValueError):
        ev.check(ledger)


def test_missing_page_and_changed_original_fail(ledger):
    bad = copy.deepcopy(ledger)
    bad['sources'][0]['pages'].pop()
    with pytest.raises(ValueError):
        ev.check(bad)
    from pathlib import Path
    Path(ledger['sources'][0]['path']).write_text('changed')
    with pytest.raises(ValueError):
        ev.check(ledger)


@pytest.mark.parametrize('change', ['visual','empty','interpretation','citation','same_reviewer','conflict','parse','inventory'])
def test_complete_text_cannot_hide_understanding_risks(ledger, change):
    read_all(ledger)
    source = ledger['sources'][0]
    if change == 'visual':
        source['pages'][1].pop('visual_review')
    elif change == 'empty':
        source['pages'].append({'number':3,'text':'','visual_required':False})
        source['page_count'] = 3
    elif change == 'interpretation':
        source['interpretation'].pop('quantities_units_periods')
    elif change == 'citation':
        source['interpretation']['citations'][0]['quote'] = 'unsupported inference'
    elif change == 'same_reviewer':
        source['interpretation']['independent_review']['reviewer'] = 'research'
    elif change == 'conflict':
        source['unresolved'] = ['Original sources disagree']
    elif change == 'parse':
        source['parse_complete'] = False
    else:
        ledger['inventory_review']['complete'] = False
    assert ev.check(ledger)['status'] == 'blocked'


def test_cross_task_rejected_and_empty_inventory_not_pass(ledger):
    with pytest.raises(ValueError):
        ev.validate(ledger, {'task_id':433, 'input_hash':'a'*64})
    ledger['sources'] = []
    assert ev.check(ledger)['status'] == 'blocked'


def test_decision_cli_blocks_without_critical_ledger(monkeypatch,tmp_path,capsys):
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0,str(Path(__file__).resolve().parents[1] / 'scripts'))
    cli = importlib.import_module('research_handoff')
    monkeypatch.setattr(sys,'argv',['handoff','check','--root',str(tmp_path),'--bundle','mock','--output','mock'])
    monkeypatch.setattr(cli,'load_bundle',lambda _: {})
    monkeypatch.setattr(cli,'load',lambda _: {})
    monkeypatch.setattr(cli.handoff,'check_decision',lambda *a: {'status':'local_contract_ok','submission_authorized':False})
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert 'blocked_critical_evidence' in capsys.readouterr().out


def scoped_ledger(ledger):
    source = ledger['sources'][0]
    source.update(verification_mode='decision_scope', original_complete=True,
                  source_url='https://issuer.example/filing', retrieved_at='2026-10-28')
    source['decision_scope'] = {
        'decision_ref': 'candidate/cash-quality', 'relevance': 'Proposal is not paid cash',
        'complete_sections_tables_footnotes': 'Page 2 contains the complete approval condition; no continuation table',
        'cross_references': 'Relevant approval and cancellation cross-references checked',
        'limitations': 'Does not establish future approval probability',
        'claims': [{'conclusion': 'Approval remains conditional', 'pages': [2],
                    'citations': [{'page': 2, 'quote': 'Approval required'}]}],
        'counter_evidence': {'pages': [], 'findings': 'No contrary approval evidence in the relevant section'}}
    receipt = dict(ev.fragment(ledger, 'filing', 2, 0)['receipt_template'],
                   analyst='research', confirmed_read=True)
    ledger['receipts'].append(receipt)
    source['interpretation']['independent_review'].update(
        scope_adequate=True, scope_hash=ev.scope_hash(source))
    return ledger


def test_decision_scope_retains_unread_inventory_without_blanket_block(ledger, tmp_path):
    result = ev.check(scoped_ledger(ledger))
    assert result['status'] == 'evidence_checks_recorded'
    assert result['remaining'] == result['outside_scope_unread']
    assert result['remaining'][0]['page'] == 1
    assert result['required_remaining'] == []
    assert result['verification_scope'] == 'decision_scope'
    assert not result['submission_authorized']
    summary = ev.summary(tmp_path, ledger, {'task_id': 432, 'input_hash': 'a' * 64})
    assert summary['outside_scope_unread_interval_count'] == 1
    assert summary['next_required_unread'] is None


@pytest.mark.parametrize('change', ['missing_text', 'visual', 'scope_review', 'same_reviewer',
                                    'scope_changed', 'claim_changed', 'missing_claim', 'bad_cite',
                                    'bad_page', 'counter_page', 'conflict', 'provenance', 'excerpt'])
def test_decision_scope_still_blocks_material_gaps(ledger, change):
    scoped_ledger(ledger)
    source = ledger['sources'][0]
    scope = source['decision_scope']
    if change == 'missing_text':
        ledger['receipts'] = []
    elif change == 'visual':
        source['pages'][1].pop('visual_review')
    elif change == 'scope_review':
        source['interpretation']['independent_review'].pop('scope_adequate')
    elif change == 'same_reviewer':
        source['interpretation']['independent_review']['reviewer'] = 'research'
    elif change == 'scope_changed':
        scope['limitations'] = 'Changed scope'
    elif change == 'claim_changed':
        source['interpretation']['conclusion'] = 'Changed material conclusion'
    elif change == 'missing_claim':
        scope['claims'] = []
    elif change == 'bad_cite':
        scope['claims'][0]['citations'][0]['quote'] = 'Unsupported'
    elif change == 'bad_page':
        scope['claims'][0]['pages'] = [3]
    elif change == 'counter_page':
        scope['counter_evidence']['pages'] = [1]
        source['interpretation']['independent_review']['scope_hash'] = ev.scope_hash(source)
    elif change == 'conflict':
        source['unresolved'] = ['Material contradiction']
    elif change == 'provenance':
        source.pop('source_url')
    else:
        source['original_complete'] = False
    assert ev.check(ledger)['status'] == 'blocked'


def test_scoped_missing_inventory_and_legacy_not_auto_passed(ledger):
    scoped_ledger(ledger)
    source = ledger['sources'][0]
    source.pop('verification_mode')
    assert ev.check(ledger)['status'] == 'blocked'
    source['verification_mode'] = 'decision_scope'
    source['pages'].pop()
    with pytest.raises(ValueError):
        ev.check(ledger)


def test_scoped_original_change_still_rejected(ledger):
    from pathlib import Path
    scoped_ledger(ledger)
    Path(ledger['sources'][0]['path']).write_text('Changed official bytes')
    with pytest.raises(ValueError):
        ev.check(ledger)


def test_scoped_pdf_retains_outside_visual_debt_without_requiring_review(ledger):
    from pathlib import Path
    scoped_ledger(ledger)
    source = ledger['sources'][0]
    old = Path(source['path'])
    pdf = old.with_suffix('.pdf')
    pdf.write_bytes(old.read_bytes())  # synthetic fixture, not an actual PDF attestation
    source['path'] = str(pdf)
    assert ev.check(ledger)['status'] == 'evidence_checks_recorded'
    source['pages'][1].pop('visual_review')
    assert ev.check(ledger)['status'] == 'blocked'


def test_final_handoff_cli_uses_scoped_evidence(ledger, monkeypatch, tmp_path):
    import importlib.util
    import sys
    from pathlib import Path
    scripts = Path(__file__).resolve().parents[1] / 'scripts'
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location('scope_final_cli_test', scripts / 'research_handoff.py')
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    scoped_ledger(ledger)
    monkeypatch.setattr(sys, 'argv', ['handoff', 'check', '--root', str(tmp_path),
                                    '--bundle', 'mock', '--output', 'mock', '--evidence', 'mock'])
    monkeypatch.setattr(cli, 'load_bundle', lambda _: {'task_id': 432, 'input_hash': 'a' * 64})
    monkeypatch.setattr(cli, 'load', lambda _: {})
    monkeypatch.setattr(cli, 'load_checkpoint', lambda _: ledger)
    monkeypatch.setattr(cli.handoff, 'check_decision', lambda *a: {'status': 'local_contract_ok'})
    outputs = []
    monkeypatch.setattr(cli, 'emit_bounded', lambda out, **_: outputs.append(out))
    cli.main()
    assert outputs[-1]['status'] == 'local_contract_ok'
    assert outputs[-1]['evidence_status']['verification_scope'] == 'decision_scope'
    ledger['receipts'] = []
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert outputs[-1]['status'] == 'blocked_critical_evidence'
