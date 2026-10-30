import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('accounting_gap_audit', Path(__file__).parents[1] / 'scripts/accounting_gap_audit.py')
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def coverage(missing=1):
    return dict(schema_version='tracker-accounting-coverage-v1', account_scope='tracker', all_positions=dict(
        position_count=1, open_count=0, closed_count=1, closed_contribution_missing_count=missing,
        open_partial_exit_missing_count=0, db_only_position_count=0, json_only_position_count=0,
        open_notes_malformed_count=0, open_notes_mismatch_count=0))


def test_missing_is_actionable_without_inventing_returns():
    result = audit.build_report(coverage(), [dict(id='a', code='600000', status='closed')])
    assert result['record_issues'][0]['id'] == 'a'
    assert result['net_return_verified'] is False
    assert result['historical_market_asof'] is None


def test_zero_is_known_but_still_not_net_verified():
    result = audit.build_report(coverage(0), [dict(id='a', status='closed', realized_account_contribution_pct=0)])
    assert result['record_issues'] == []
    assert result['unresolved_evidence']


def test_inconsistent_capture_fails_closed():
    with pytest.raises(ValueError):
        audit.build_report(coverage(0), [dict(id='a', status='closed')])
    with pytest.raises(ValueError):
        audit.build_report(coverage(), [])


def test_live_scope_is_rejected():
    value = coverage()
    value['account_scope'] = 'live'
    with pytest.raises(ValueError):
        audit.build_report(value, [])


def test_unknown_partial_execution_is_not_a_confirmed_fill():
    value = coverage(0)
    value['all_positions'].update(open_count=1, closed_count=0, open_partial_exit_missing_count=1)
    row = dict(id='a', status='open', add_position_notes=[
        dict(action='reduce', realized_account_contribution_pct=1),
        dict(action='reduce', execution_status='noop'),
        dict(action='reduce', execution_status='executed', realized_account_contribution_pct=0),
    ])
    result = audit.build_report(value, [row])
    assert len(result['record_issues']) == 1
    assert result['record_issues'][0]['reason'] == 'partial_execution_unknown'
    assert 'execution_status' not in row['add_position_notes'][0]
