from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest


def _trade(
    trade_id,
    action,
    price,
    quantity,
    *,
    fees,
    slippage,
    bucket="t",
    t_quantity=None,
):
    return SimpleNamespace(
        id=trade_id,
        code="600048",
        action=action,
        price=price,
        quantity=quantity,
        fees=fees,
        slippage=slippage,
        strategy_bucket=bucket,
        t_matched_quantity=quantity if t_quantity is None else t_quantity,
        t_cycle_id="600048-2026-07",
        traded_at=datetime(2026, 7, 9) + timedelta(minutes=trade_id),
    )


def test_t_accounting_matches_known_broker_records_without_inventing_costs(app_module):
    from app.api.live_trading import _t_accounting_summary

    summary = _t_accounting_summary([
        _trade(3, "buy", 4.87, 1200, fees=5.06, slippage=0),
        _trade(4, "buy", 4.95, 2000, fees=5.10, slippage=0),
        _trade(5, "sell", 5.18, 1800, fees=9.75, slippage=0),
        _trade(
            6, "sell", 5.30, 2000, fees=None, slippage=None,
            bucket="mixed", t_quantity=1400,
        ),
    ])

    assert summary["closed_quantity"] == 3200
    assert summary["gross_pnl"] == 1000.0
    assert summary["known_costs"] == 19.91
    assert summary["net_pnl"] is None
    assert summary["costs_complete"] is False
    assert summary["open_buy_quantity"] == 0
    assert summary["open_sell_quantity"] == 0


def test_t_accounting_supports_reverse_t(app_module):
    from app.api.live_trading import _t_accounting_summary

    summary = _t_accounting_summary([
        _trade(1, "sell", 5.30, 1000, fees=5, slippage=0),
        _trade(2, "buy", 5.00, 1000, fees=5, slippage=0),
    ])

    assert summary["gross_pnl"] == 300.0
    assert summary["known_costs"] == 10.0
    assert summary["net_pnl"] == 290.0
    assert summary["costs_complete"] is True


def test_trade_bucket_respects_persisted_core_boundary(app_module):
    from app.api.live_trading import _infer_trade_bucket

    account = SimpleNamespace(core_quantity=60000, strategy_code="600048")

    assert _infer_trade_bucket(account, "600048", 60000, "buy", 1200) == ("t", 1200)
    assert _infer_trade_bucket(account, "600048", 61200, "sell", 1800) == ("mixed", 1200)
    assert _infer_trade_bucket(account, "600048", 60000, "sell", 1000) == ("core", 0)
    assert _infer_trade_bucket(account, "000001", 60000, "buy", 1200) == ("unclassified", 0)


def test_shared_strategy_cap_rejects_automatic_overflow(app_module):
    from app.services.live_trade_rules import strategy_buy_limit_error

    account = SimpleNamespace(core_quantity=100, max_t_quantity=100, strategy_code="000099")
    assert strategy_buy_limit_error(account, "000099", 200, 100)
    assert strategy_buy_limit_error(account, "000099", 100, 100) == ""


def test_t_accounting_never_pairs_different_codes_or_cycles(app_module):
    from app.api.live_trading import _t_accounting_summary

    buy = _trade(1, "buy", 10.0, 100, fees=0, slippage=0)
    sell_other_code = _trade(2, "sell", 20.0, 100, fees=0, slippage=0)
    sell_other_code.code = "000002"
    buy.code = "000001"
    summary = _t_accounting_summary([buy, sell_other_code])

    assert summary["closed_quantity"] == 0
    assert summary["gross_pnl"] == 0
    assert summary["open_buy_quantity"] == 100
    assert summary["open_sell_quantity"] == 100

    sell_other_code.code = "000001"
    sell_other_code.t_cycle_id = "different-cycle"
    summary = _t_accounting_summary([buy, sell_other_code])
    assert summary["closed_quantity"] == 0
    assert summary["open_buy_quantity"] == 100
    assert summary["open_sell_quantity"] == 100


@pytest.mark.parametrize(("max_t_quantity", "held_quantity"), [(100, 200), (0, 100)])
def test_trade_rejects_t_sleeve_overflow_even_if_client_labels_it_core(
    app_module, client, db, auth_headers, monkeypatch, max_t_quantity, held_quantity,
):
    from app.api import live_trading
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade

    db.query(LiveTrade).filter_by(account_id=1).delete()
    db.query(LiveHolding).filter_by(account_id=1).delete()
    db.query(LiveAccount).filter_by(id=1).delete()
    db.add(LiveAccount(
        id=1, name="T上限测试", initial_capital=100000, cash_balance=99800,
        strategy_code="000099", core_quantity=100, max_t_quantity=max_t_quantity,
    ))
    db.add(LiveHolding(
        account_id=1, code="000099", name="T上限测试",
        quantity=held_quantity, avg_cost=1.0, current_price=1.0,
    ))
    db.commit()
    monkeypatch.setattr(live_trading, "_require_trading_day_for_trade", lambda: None)
    monkeypatch.setattr(live_trading, "_get_fresh_market_price", lambda _code: 1.0)

    response = client.post("/api/live-trading/trade", json={
        "code": "000099", "name": "T上限测试", "action": "buy",
        "price": 1.0, "quantity": 100,
        "strategy_bucket": "core", "t_matched_quantity": 0,
    }, headers=auth_headers)

    assert response.status_code == 400
    assert "底仓+T仓上限" in response.json()["detail"]
    db.rollback()
    db.query(LiveTrade).filter_by(account_id=1).delete()
    db.query(LiveHolding).filter_by(account_id=1).delete()
    db.query(LiveAccount).filter_by(id=1).delete()
    db.commit()
