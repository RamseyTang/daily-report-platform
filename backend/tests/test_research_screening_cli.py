"""Preliminary checks must never masquerade as final evidence verification."""
import importlib.util
import sys
from pathlib import Path

import pytest

from app.services import research_workspace as rw


@pytest.fixture
def cli(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / 'scripts'
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location('screening_cli_test', scripts / 'research_handoff.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    bundle = rw.prepare({'id': 42, 'run_id': 9, 'task_type': 'pipeline_decision',
                         'status': 'pending', 'input_json': {
        'research_decision_contract': {'codes': ['000001'], 'forced_codes': []},
        'research_watch': {'available': True, 'due_ids': []},
    }}, '2026-10-25')
    output = {'rec_result': {'buy_recommendations': [], 'research_dispositions': [
        {'codes': ['000001'], 'outcome': 'candidate_review',
         'reason': 'Screening lead, valuation not verified', 'next_check': 'Verify cash and valuation'}]}}
    emitted = []
    monkeypatch.setattr(module, 'load_bundle', lambda _: bundle)
    monkeypatch.setattr(module, 'load', lambda _: output)
    monkeypatch.setattr(module, 'emit_bounded', lambda value, **_: emitted.append(value))
    monkeypatch.setattr(sys, 'argv', ['research_handoff.py', 'check', '--root', '.',
                                    '--bundle', 'fixture', '--output', 'fixture'])
    return module, output, emitted


def test_screening_does_not_require_or_certify_originals(cli, monkeypatch):
    module, _, emitted = cli
    monkeypatch.setattr(sys, 'argv', sys.argv + ['--screening-only'])
    module.main()
    assert emitted[0]['status'] == 'screening_contract_ok'
    assert emitted[0]['evidence_status']['status'] == 'not_checked'
    assert emitted[0]['final_precheck_passed'] is False
    assert emitted[0]['submission_authorized'] is False


def test_screening_still_rejects_missing_candidate_coverage(cli, monkeypatch):
    module, output, emitted = cli
    output['rec_result']['research_dispositions'] = []
    monkeypatch.setattr(sys, 'argv', sys.argv + ['--screening-only'])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert emitted[0]['status'] == 'issues'
    assert emitted[0]['submission_authorized'] is False


def test_normal_final_check_still_requires_evidence(cli):
    module, _, emitted = cli
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert emitted[0]['status'] == 'blocked_critical_evidence'


def test_cannot_mix_screening_and_final_evidence(cli, monkeypatch):
    module, _, emitted = cli
    monkeypatch.setattr(sys, 'argv', sys.argv + ['--screening-only', '--evidence', 'checkpoint'])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert emitted == []
