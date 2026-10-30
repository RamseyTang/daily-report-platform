from datetime import date
import json
from types import SimpleNamespace

import pytest

from app.services.run_scoring_policy import thresholds_for_run


def test_run_thresholds_survive_configuration_changes(monkeypatch):
    from app.services import config_service
    monkeypatch.setattr(config_service, 'get_config', lambda *_: 3)
    run = SimpleNamespace(high_value_threshold=9.0, mid_value_threshold=8.0)
    assert thresholds_for_run(None, run) == (9.0, 8.0)


def test_legacy_missing_thresholds_explicitly_fall_back(monkeypatch):
    from app.services import config_service
    monkeypatch.setattr(config_service, 'get_config', lambda _db, key: 8 if 'high' in key else 6.5)
    assert thresholds_for_run(None, SimpleNamespace(high_value_threshold=None, mid_value_threshold=None)) == (8, 6.5)


@pytest.mark.parametrize('high,mid', [(float('nan'), 8), (11, 8), (7, 8)])
def test_invalid_frozen_threshold_is_not_silently_replaced(high, mid):
    with pytest.raises(ValueError):
        thresholds_for_run(None, SimpleNamespace(high_value_threshold=high, mid_value_threshold=mid))


def _preopen_run(db):
    from app.models.analysis import AnalysisRun
    run = AnalysisRun(run_date=date(2026, 10, 20), market_snapshot_date=date(2026, 10, 19),
                      status='completed', high_value_threshold=9, mid_value_threshold=8)
    db.add(run)
    db.commit()
    return run


def test_phase_c_previous_uses_review_market_date(app_module, db, monkeypatch):
    from app.models.daily_retrospect import DailyRetrospect
    from app.services import manual_ai_service as manual
    run = _preopen_run(db)
    db.query(DailyRetrospect).filter(DailyRetrospect.date.in_([date(2026, 10, 16), date(2026, 10, 19)])).delete()
    for day in [date(2026, 10, 16), date(2026, 10, 19)]:
        db.add(DailyRetrospect(date=day, metrics_json=json.dumps({
            'retrospect_schema_version': 3, 'retrospect_sections': {
                'tracking_review': {'lessons': ['fixture'], 'tomorrow_focus': []},
                'live_review': {'lessons': [], 'tomorrow_focus': []},
            }})))
    db.commit()
    for name, value in [('_live_account_audit', {}), ('_tracker_state_audit', {}),
                        ('_latest_live_advice_audit', {}), ('_trigger_candidates_audit', {}),
                        ('_recent_live_trades_audit', []), ('_run_outcomes_audit', [])]:
        monkeypatch.setattr(manual, name, lambda *_a, _v=value, **_k: _v)
    phase = manual.build_manual_state_audit(db, run.id, task_type=manual.TASK_PHASE_C)
    assert phase['previous_retrospect']['date'] == '2026-10-16'
    decision = manual.build_manual_state_audit(db, run.id, task_type=manual.TASK_PIPELINE_DECISION)
    assert decision['previous_retrospect']['date'] == '2026-10-19'


def test_real_phase_c_input_keeps_frozen_high_news(app_module, db, monkeypatch):
    from app.models.analysis import AnalyzedNews
    from app.services import manual_ai_service as manual, phase_c_service as phase, config_service
    from app.services import trigger_execution_audit, candidate_shadow_experiments
    run = _preopen_run(db)
    db.add_all([AnalyzedNews(run_id=run.id, title='mid-value fixture', score=8.5),
                AnalyzedNews(run_id=run.id, title='high-value fixture', score=9.5)])
    db.commit()
    monkeypatch.setattr(phase, 'find_review_run', lambda *_: run)
    monkeypatch.setattr(phase, 'check_review_data_quality', lambda *_a, **_k: {'valid': True})
    monkeypatch.setattr(phase, '_position_review_items', lambda *_: [])
    monkeypatch.setattr(manual, 'build_manual_state_audit', lambda *_a, **_k: {})
    monkeypatch.setattr(config_service, 'get_config', lambda *_: 8)
    monkeypatch.setattr(trigger_execution_audit, 'run_trigger_execution_audit', lambda *_a, **_k: {})
    monkeypatch.setattr(candidate_shadow_experiments, 'record_candidate_counterfactual_audit', lambda *_a, **_k: {})
    result = manual.build_phase_c_input(db, date(2026, 10, 19), run_date=date(2026, 10, 21))
    assert [r['title'] for r in result['high_news']] == ['high-value fixture']


def test_scoring_input_and_apply_thresholds_share_run_freeze(db, monkeypatch):
    from app.services import manual_ai_service as service
    from app.models.manual_ai import ManualAITask
    run = _preopen_run(db)
    monkeypatch.setattr(service, '_build_company_industry_hints_with_health', lambda _: ({}, {}))
    monkeypatch.setattr(service, 'get_config', lambda *_: 3)
    inp = service.build_pipeline_scoring_input(run.id, [], db)
    assert inp['scoring_config']['thresholds'] == {'high_value_threshold': 9, 'mid_value_threshold': 8}
    task = ManualAITask(run_id=run.id, input_json=json.dumps(inp))
    assert service._scoring_thresholds_from_task(task, db) == (9, 8)
    inp['scoring_config']['thresholds']['high_value_threshold'] = 8
    task.input_json = json.dumps(inp)
    with pytest.raises(ValueError, match='冲突'):
        service._scoring_thresholds_from_task(task, db)
