from datetime import date, timedelta

from app.services.pattern_scan_service import _backtest_one_stock, _summarize_backtest


def test_ma_retest_backtest_enters_next_open_and_takes_profit():
    start = date(2026, 1, 1)
    closes = [10.0] * 25 + [10.5, 10.8, 10.2, 10.3, 11.0]
    rows = []
    for i, close in enumerate(closes):
        rows.append({
            "date": str(start + timedelta(days=i)),
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 10000,
        })
    rows[26]["high"] = 11.0
    rows[28]["open"] = 10.3
    rows[29]["high"] = 11.0

    trades = _backtest_one_stock(
        {"code": "000001", "name": "测试股"},
        rows,
        {
            "ma_types": ["sma"],
            "periods": [20],
            "mode": "strict",
            "tolerance_pct": 2.0,
            "close_hold_pct": 0.5,
            "close_max_distance_pct": 3.0,
            "breakout_pct": 1.0,
            "min_rise_pct": 3.0,
            "breakout_window_days": 10,
            "require_ma_rising": False,
            "entry_timing": "next_open",
            "take_profit_pct": 5.0,
            "stop_loss_pct": 5.0,
            "max_hold_days": 5,
            "exit_on_ma_break": True,
            "round_trip_fee_pct": 0.0,
            "signal_start_date": start,
        },
    )

    assert trades
    assert trades[0]["entry_date"] == rows[28]["date"]
    assert trades[0]["exit_reason"] == "take_profit"
    assert trades[0]["pnl_pct"] == 5.0


def test_backtest_summary_is_explicitly_signal_theoretical():
    summary = _summarize_backtest([
        {"pnl_pct": 10.0, "exit_date": "2026-01-02", "hold_days": 2},
        {"pnl_pct": -5.0, "exit_date": "2026-01-03", "hold_days": 2},
    ])

    assert summary["signal_compounded_return_pct"] == 4.5
    assert summary["signal_sequence_max_drawdown_pct"] == -5.0
    assert "total_return_pct" not in summary
    assert "max_drawdown_pct" not in summary


def test_backtest_result_marks_latest_pool_survivorship_bias(app_module, db, monkeypatch):
    from app.services import pattern_scan_service

    monkeypatch.setattr(
        pattern_scan_service,
        "_load_snapshot_stocks",
        lambda db, **kwargs: (date(2026, 7, 31), [{"code": "000001", "name": "测试"}]),
    )
    monkeypatch.setattr(
        pattern_scan_service,
        "_history_from_local_range",
        lambda *args: ([], "000001: K线缺口", {}),
    )

    result = pattern_scan_service.backtest_ma_retest(db, periods=[20], years=1)

    assert result["statistics_basis"] == "independent_signal_theoretical"
    assert result["portfolio_accounting"] is False
    assert result["survivorship_bias"] is True
    assert "幸存者偏差" in result["survivorship_bias_warning"]
