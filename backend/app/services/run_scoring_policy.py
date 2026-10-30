"""One scoring policy across scoring, decision, finalization and retrospect."""

from math import isfinite


def thresholds_for_run(db, run=None):
    from app.services.config_service import get_config

    def value(column, key, default):
        frozen = getattr(run, column, None) if run is not None else None
        raw = frozen if frozen is not None else get_config(db, key) if db is not None else default
        result = float(default if raw is None or raw == '' else raw)
        if not isfinite(result) or not 0 <= result <= 10:
            raise ValueError('invalid_run_scoring_threshold')
        return result

    high = value('high_value_threshold', 'scoring.high_value_threshold', 8.0)
    mid = value('mid_value_threshold', 'scoring.mid_value_threshold', 6.5)
    if mid > high:
        raise ValueError('inconsistent_run_scoring_thresholds')
    return high, mid
