"""均线回踩形态扫描测试。"""

from datetime import date

import pytest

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


def test_kline_dataset_switch_preserves_history_and_exposes_only_active_basis(app_module, db):
    from app.models.kline import StockKline
    from app.services.pattern_scan_service import _store_stock_klines

    code = "BASIS1"
    db.query(StockKline).filter(StockKline.code == code).delete(synchronize_session=False)
    db.add(StockKline(code=code, date=date(2026, 7, 30), year=2026, close=8.0))
    db.commit()

    history = [{
        "date": "2026-07-30", "open": 10, "high": 11, "low": 9, "close": 10,
        "volume": 100, "change_pct": 1,
    }, {
        "date": "2026-07-31", "open": 11, "high": 12, "low": 10, "close": 11,
        "volume": 120, "change_pct": 1,
    }]
    stock = {
        "code": code,
        "name": "口径测试",
        "_adjustment_basis": "qfq",
        "_source_dataset_version": "cn_daily_qfq_v1",
        "_dataset_source": "stock_universe_qfq",
    }
    _store_stock_klines(db, stock, history)
    db.commit()
    stock.update({
        "_adjustment_basis": "unadjusted",
        "_source_dataset_version": "cn_daily_unadjusted_v1",
        "_dataset_source": "tencent_unadjusted",
    })
    _store_stock_klines(db, stock, [
        {**row, "close": row["close"] + 20, "_source": "tencent_unadjusted"}
        for row in history
    ])
    db.commit()

    active = db.query(StockKline).filter(StockKline.code == code).all()
    all_versions = (
        db.query(StockKline)
        .filter(StockKline.code == code)
        .execution_options(include_inactive_klines=True)
        .all()
    )

    assert {row.adjustment_basis for row in active} == {"unadjusted"}
    assert {row.close for row in active} == {30.0, 31.0}
    assert {row.adjustment_basis for row in all_versions} == {
        "legacy_unknown", "qfq", "unadjusted",
    }
    assert len(all_versions) == 5


def test_kline_dataset_switch_rejects_shorter_provider_history(app_module, db):
    from app.models.kline import StockKline
    from app.services.pattern_scan_service import _store_stock_klines

    code = "NODOWN1"
    db.query(StockKline).filter(StockKline.code == code).delete(synchronize_session=False)
    for offset in range(5):
        db.add(StockKline(
            code=code,
            date=date(2026, 7, 25 + offset),
            year=2026,
            open=10,
            high=11,
            low=9,
            close=10,
            volume=100,
            adjustment_basis="qfq",
            source_dataset_version="cn_daily_qfq_adata_v1",
            source="adata_qfq",
            is_active=True,
        ))
    db.commit()

    stock = {
        "code": code,
        "name": "防降级",
        "_adjustment_basis": "unadjusted",
        "_source_dataset_version": "cn_daily_unadjusted_tencent_v1",
        "_dataset_source": "tencent_unadjusted",
    }
    shorter = [
        {
            "date": f"2026-07-{day}", "open": 10, "high": 11, "low": 9,
            "close": 10, "volume": 100, "_source": "tencent_unadjusted",
        }
        for day in (27, 28, 29)
    ]

    with pytest.raises(ValueError, match="拒绝降级"):
        _store_stock_klines(db, stock, shorter)

    active = db.query(StockKline).filter(StockKline.code == code).all()
    assert len(active) == 5
    assert {row.source_dataset_version for row in active} == {"cn_daily_qfq_adata_v1"}
