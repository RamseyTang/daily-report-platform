from unittest.mock import patch

import pytest


def test_pullback_plan_intraday_hard_stop_off_by_default_and_on():
    from app.services.short_strategy import STRATEGY_DEFAULTS, pullback_plan
    f = {"ma10": 10.0, "ma20": 9.5}
    off = pullback_plan(f, dict(STRATEGY_DEFAULTS), "2026-10-29")
    assert off["hard_stop_loss"] == off["stop_loss"] and off["intraday_hard_stop_pct"] == 0
    on = pullback_plan(f, {**STRATEGY_DEFAULTS, "intraday_hard_stop_pct": 8}, "2026-10-29")
    assert on["buy_price"] == 10.1
    assert on["stop_loss"] == pytest.approx(9.49) and on["hard_stop_loss"] == pytest.approx(9.29)
    assert "盘中跌破买入价-8%保险止损" in on["exit_plan"]


def test_regime_defaults_off():
    from app.services.short_strategy import STRATEGY_DEFAULTS
    assert STRATEGY_DEFAULTS["regime_filter"] == "off"
    assert STRATEGY_DEFAULTS["intraday_hard_stop_pct"] == 0


def test_regime_slots_and_text():
    from app.services.market_regime import regime_slots, regime_text
    cfg = {"regime_slots_favorable": 5, "regime_slots_unfavorable": 2}
    assert regime_slots({"favorable": True}, cfg) == 5
    assert regime_slots({"favorable": False}, cfg) == 2
    assert regime_slots(None, cfg) == 2
    t = regime_text({"favorable": False, "as_of": "2026-10-29", "index": 0.97, "index_ma": 1.06, "index_ma_n": 60,
                     "breadth": 0.14, "breadth_min": 0.45, "slots": 2, "occupied": 1, "available": 1})
    assert "不利" in t and "14.0%" in t and "可新开1" in t


def test_regime_missing_data_is_unfavorable():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.services.market_regime import compute_regime
    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.exec_driver_sql("create table stock_klines(code text, date text, close real, change_pct real, "
                          "adjustment_basis text, is_active int)")
        c.exec_driver_sql("insert into stock_klines values ('000001','2026-10-29',10,1,'unadjusted',1)")
    db = sessionmaker(bind=eng)()
    r = compute_regime(db, "2026-10-29")
    assert r["favorable"] is False and r["breadth"] is None and "不足" in r["reason"]


def test_regime_computation_small_universe(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.services import market_regime as mr
    monkeypatch.setattr(mr, "MIN_STOCKS", 3)
    monkeypatch.setattr(mr, "MIN_DATE_STOCKS", 0)
    eng = create_engine("sqlite://")
    rows = []
    for k, code in enumerate(["A", "B", "C", "D"]):
        c = 10.0
        for d in range(70):
            chg = 1.0 if code != "D" else -1.0          # 3 只上涨、1 只下跌 → 宽度 75%
            c *= 1 + chg / 100
            rows.append((code, f"2026-01-{d:03d}", c, chg, "unadjusted", 1))
    with eng.begin() as conn:
        conn.exec_driver_sql("create table stock_klines(code text, date text, close real, change_pct real, "
                             "adjustment_basis text, is_active int)")
        conn.exec_driver_sql("insert into stock_klines values (?,?,?,?,?,?)", rows)
    r = mr.compute_regime(sessionmaker(bind=eng)(), "2026-01-999")
    assert r["breadth"] == pytest.approx(0.75) and r["index"] > r["index_ma"] and r["favorable"] is True


def test_tracker_intraday_stop_uses_actual_entry_and_clear_reason(app_module, tmp_path):
    from legacy.tracker import position_tracker
    with patch.object(position_tracker, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tr = position_tracker.PositionTracker()
        pos = tr.open_position(code="600000", name="浦发银行", entry_price=10.0, reason="t", target_price=11,
                               stop_loss=9.49, position_size="5%", holding_type="短线≤5个交易日",
                               holding_plan={"hard_stop_loss": 9.29, "stop_loss": 9.49, "intraday_hard_stop_pct": 8})
        ps = [p for p in tr._data["pending_sells"] if p.get("position_id") == pos["id"]]
    assert pos["hard_stop_loss"] == pytest.approx(9.2) and pos["stop_loss"] == pytest.approx(9.49)
    assert ps and float(ps[0]["exit_price"]) == pytest.approx(9.2)
    assert "盘中-8%保险止损" in ps[0]["exit_reason"]


def test_tracker_without_intraday_pct_keeps_old_stop(app_module, tmp_path):
    from legacy.tracker import position_tracker
    with patch.object(position_tracker, "POSITIONS_FILE", str(tmp_path / "positions.json")):
        tr = position_tracker.PositionTracker()
        pos = tr.open_position(code="600000", name="浦发银行", entry_price=10.0, reason="t", target_price=11,
                               stop_loss=9.4, position_size="5%", holding_type="短线≤5个交易日")
        ps = [p for p in tr._data["pending_sells"] if p.get("position_id") == pos["id"]]
    assert float(ps[0]["exit_price"]) == pytest.approx(9.4) and ps[0]["exit_reason"].startswith("自动止损")