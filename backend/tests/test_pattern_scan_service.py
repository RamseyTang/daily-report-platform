"""均线回踩形态扫描测试。"""

from app.services.pattern_scan_service import find_ma_retest_matches


def _row(i: int, close: float, *, low: float = None, high: float = None, volume: float = 1000):
    return {
        "date": f"2026-01-{i:02d}",
        "open": close,
        "high": high if high is not None else close,
        "low": low if low is not None else close,
        "close": close,
        "volume": volume,
    }


def test_find_sma_retest_after_breakout():
    history = []
    for i in range(1, 21):
        history.append(_row(i, 100))
    history.append(_row(21, 99))
    history.append(_row(22, 103, high=104))
    history.append(_row(23, 107, high=108))
    history.append(_row(24, 111, high=112))
    history.append(_row(25, 110, high=111))
    history.append(_row(26, 108, high=109))
    history.append(_row(27, 104, low=101.8, high=105, volume=1800))

    matches = find_ma_retest_matches(
        history,
        ma_types=["sma"],
        periods=[20],
        mode="loose",
        tolerance_pct=2.0,
        close_max_distance_pct=4.0,
        breakout_pct=1.0,
        min_rise_pct=3.0,
        breakout_window_days=20,
    )

    assert matches
    m = matches[0]
    assert m["ma_name"] == "SMA20"
    assert m["breakout_date"] == "2026-01-22"
    assert m["max_rise_pct"] >= 3
    assert m["low_distance_pct"] <= 2.0


def test_no_match_without_post_breakout_rise():
    history = []
    for i in range(1, 21):
        history.append(_row(i, 100))
    history.append(_row(21, 99))
    history.append(_row(22, 102))
    history.append(_row(23, 101.5, low=100.8))

    matches = find_ma_retest_matches(
        history,
        ma_types=["sma"],
        periods=[20],
        mode="loose",
        tolerance_pct=2.0,
        breakout_pct=1.0,
        min_rise_pct=3.0,
        breakout_window_days=10,
    )

    assert matches == []
