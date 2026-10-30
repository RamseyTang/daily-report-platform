from datetime import date, datetime
import gzip
import json
import sqlite3

from app.services import research_observer as observer


def test_journal_deduplicates_revisions_not_observed_time(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    first = datetime(2026, 10, 3, 12)
    assert observer.record_observation(path, 'feature', '1:600000', {'x': 1}, first)
    assert not observer.record_observation(path, 'feature', '1:600000', {'x': 1}, datetime(2026, 10, 4))
    assert observer.record_observation(path, 'feature', '1:600000', {'x': 2}, datetime(2026, 10, 4))
    with sqlite3.connect(path) as connection:
        row = connection.execute('SELECT observed_at, payload FROM observations ORDER BY observed_at LIMIT 1').fetchone()
    assert row[0] == first.isoformat()
    assert json.loads(gzip.decompress(row[1])) == {'x': 1}
    assert observer.journal_status(path)['counts'] == {'feature': 2}


def feature(db):
    from app.models.strategy_metrics import CandidateFeatureSnapshot
    db.query(CandidateFeatureSnapshot).delete()
    value = CandidateFeatureSnapshot(run_id=1, market_date=date(2026, 9, 30), code='600000',
                                     rank=1, feature_set_version='test', ranking_mode='local',
                                     eligibility_status='eligible_full', selected_for_decision=True)
    db.add(value)
    db.commit()
    return value


def test_capture_holiday_is_observation_not_historical_decision(app_module, db, tmp_path):
    feature(db)
    def no_network(codes):
        raise AssertionError('Holiday must not fetch quotes')
    result = observer.capture_once(db, path=tmp_path / 'journal.sqlite3',
                                   now=datetime(2026, 10, 3, 15, 1), quote_fetcher=no_network,
                                   calendar=lambda day: (False, 'verified'))
    assert result['new_observations']['feature'] == 1
    assert result['quotes_fetched'] == 0
    assert not db.new and not db.dirty and not db.deleted


def test_capture_rejects_invalid_close_and_keeps_database_unchanged(app_module, db, tmp_path):
    feature(db)
    from app.models.snapshot import StockSnapshot
    before = db.query(StockSnapshot).count()
    now = datetime(2026, 10, 8, 15, 2)
    quote = {'code': '600000', 'price': 10.0, 'volume': 100,
             'ts': '2026-10-08 15:00:00', 'quote_source': 'tencent'}
    path = tmp_path / 'journal.sqlite3'
    result = observer.capture_once(db, path=path, now=now,
                                   quote_fetcher=lambda codes: {'600000': quote},
                                   calendar=lambda day: (True, 'verified'))
    assert result['quotes_accepted'] == 1
    assert result['new_observations']['close'] == 1
    quote['ts'] = '2026-10-08 14:59:59'
    result = observer.capture_once(db, path=path, now=now,
                                   quote_fetcher=lambda codes: {'600000': quote},
                                   calendar=lambda day: (True, 'verified'))
    assert result['quotes_accepted'] == 0
    assert result['rejections'] == {'invalid_close_timestamp': 1}
    assert db.query(StockSnapshot).count() == before
    assert not db.dirty


def test_provider_failure_and_index_capture_remain_visible(app_module, db, tmp_path):
    feature(db)
    def failed(codes):
        raise TimeoutError('provider unavailable')
    quote = {'code': '000001', 'price': 3000.0, 'volume': 100,
             'ts': '2026-10-08 15:00:00', 'quote_source': 'tencent'}
    result = observer.capture_once(
        db, path=tmp_path / 'journal.sqlite3', now=datetime(2026, 10, 8, 15, 2),
        quote_fetcher=failed, index_fetcher=lambda: {'\u4e0a\u8bc1\u6307\u6570': quote},
        calendar=lambda day: (True, 'verified'))
    assert result['new_observations']['index'] == 1
    assert result['rejections']['provider_failure'] == 1
    assert result['rejections']['missing_quote'] == 2
    assert not result['writes_to_production']


def test_observer_status_requires_admin_and_does_not_create_journal(client, auth_headers, monkeypatch, tmp_path):
    path = tmp_path / 'absent.sqlite3'
    monkeypatch.setattr(observer, 'ROOT', path)
    assert client.get('/api/strategy-metrics/research-observer').status_code in (401, 403)
    response = client.get('/api/strategy-metrics/research-observer', headers=auth_headers)
    assert response.status_code == 200
    assert response.json()['status'] == 'not_started'
    assert not path.exists()


def test_indices_are_collected_without_candidate_features(app_module, db, tmp_path):
    from app.models.strategy_metrics import CandidateFeatureSnapshot
    db.query(CandidateFeatureSnapshot).delete()
    db.commit()
    quote = {'code': '000001', 'price': 3000.0, 'volume': 100,
             'ts': '2026-10-08 15:00:00', 'quote_source': 'tencent'}
    result = observer.capture_once(
        db, path=tmp_path / 'journal.sqlite3', now=datetime(2026, 10, 8, 15, 2),
        quote_fetcher=lambda codes: {}, index_fetcher=lambda: {'\u4e0a\u8bc1\u6307\u6570': quote},
        calendar=lambda day: (True, 'verified'))
    assert result['candidate_codes'] == 0
    assert result['new_observations']['index'] == 1


def test_late_same_day_retry_covers_unselected_candidates_and_rejects_yesterday(app_module, db, tmp_path):
    row = feature(db)
    row.selected_for_decision = False
    db.commit()
    quote = {'code': '600000', 'price': 10.0, 'volume': 100,
             'ts': '2026-10-08 15:00:00', 'quote_source': 'tencent'}
    path = tmp_path / 'journal.sqlite3'
    result = observer.capture_once(db, path=path, now=datetime(2026, 10, 8, 20),
                                   quote_fetcher=lambda codes: {'600000': quote},
                                   calendar=lambda day: (True, 'verified'))
    assert result['candidate_codes'] == result['codes_in_this_tick'] == 1
    assert result['quotes_accepted'] == 1
    assert result['collection_state'] == 'captured'
    retry = observer.capture_once(db, path=path, now=datetime(2026, 10, 9, 16),
                                  quote_fetcher=lambda codes: {'600000': quote},
                                  calendar=lambda day: (True, 'verified'))
    assert retry['quotes_accepted'] == 0
    assert retry['rejections'] == {'invalid_close_timestamp': 1}
    assert retry['collection_state'] == 'retrying'


def test_bounded_batches_rotate_and_keep_first_observed_path_alive(app_module, db, tmp_path, monkeypatch):
    feature(db)
    path = tmp_path / 'journal.sqlite3'
    observer.record_observation(path, 'feature', '2:600001',
                                {'market_date': '2026-08-01'}, datetime(2026, 10, 7, 16))
    monkeypatch.setattr(observer, 'MAX_QUOTE_CODES', 1)
    monkeypatch.setattr(observer, '_quote_cursor', 0)
    fetched = []
    for minute in (2, 12):
        result = observer.capture_once(db, path=path, now=datetime(2026, 10, 8, 15, minute),
                                       quote_fetcher=lambda codes: (fetched.extend(codes) or {}),
                                       calendar=lambda day: (True, 'verified'))
        assert result['candidate_codes'] == 2
        assert result['codes_in_this_tick'] == 1
        assert result['rotating_coverage']
    assert set(fetched) == {'600000', '600001'}
