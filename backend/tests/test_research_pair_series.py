import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import research_pair_series as series


def test_pending_has_no_usage():
    result = series.summarize([{}])
    assert result['pairs'][0]['status'] == 'pending'
    assert result['usage_of_passed_pairs'] is None


def test_missing_artifact():
    def missing(path):
        raise FileNotFoundError()
    result = series.summarize([dict.fromkeys(('bundle', 'labels', 'baseline', 'trial'), 'x')], missing)
    assert result['pairs'][0]['status'] == 'invalid_artifact'


def test_duplicate_not_counted():
    usage = dict(input=100, cached_input=60, output=10, total=110, uncached_input=40, model_calls=1)
    entry = dict.fromkeys(('bundle', 'labels', 'baseline', 'trial'), 'same')
    with patch.object(series.quality, 'compare', return_value=dict(comparable_quality_pass=True, usage=dict(baseline=usage, trial=usage))):
        result = series.summarize([entry, entry], lambda _: dict(input_hash='hash', market_date='2026-10-09'))
    assert result['passed_unique_inputs'] == 1
    assert result['pairs'][1]['status'] == 'duplicate_input'
    assert result['usage_of_passed_pairs']['baseline']['total'] == 110
    assert result['independent_forward_runs_verified'] is False
    assert result['production_promotion'] is False


def test_failed_quality_not_aggregated():
    entry = dict.fromkeys(('bundle', 'labels', 'baseline', 'trial'), 'same')
    with patch.object(series.quality, 'compare', return_value=dict(comparable_quality_pass=False)):
        result = series.summarize([entry], lambda _: dict(input_hash='hash', market_date='2026-10-09'))
    assert result['pairs'][0]['status'] == 'failed'
    assert result['usage_of_passed_pairs'] is None
