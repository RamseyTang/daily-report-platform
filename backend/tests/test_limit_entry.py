from datetime import date
from unittest import mock
from app.services.quant_topn import quant_topn
from app.services.short_strategy import limit_buy_price, STRATEGY_DEFAULTS


def _det(code, score, price=10.0):
    return {"code": code, "score": score, "event_bucket": "company_event", "sector": "X" + code,
            "info": {"name": "N" + code, "price": price, "change_pct": 1.0}}


def test_limit_buy_price_default_2pct():
    assert limit_buy_price(10.0, STRATEGY_DEFAULTS) == 9.8


def test_rec_carries_buy_price_valid_until_stop_and_limit_rule():
    with mock.patch("app.services.short_strategy.add_trading_days", return_value=date(2026, 11, 4)):
        r = quant_topn([_det("600001", 20)], config={"signal_date": "2026-10-30"})["buy_recommendations"][0]
    assert r["buy_price"] == 9.8
    assert r["valid_until"] == "2026-11-04"
    assert r["stop_loss"] == round(9.8 * 0.94, 2)
    assert r["candidate_valid_days"] == 4
    rule = r["trigger_rule"]
    assert rule["price_max"] == 9.8 and rule["price_min"] < 9.8   # 只在回落到买入价及以下成交
    assert "实验性" in r["exit_plan"]


def test_runup_and_volatility_filters():
    pf = {"600001": {"run5": 20.0, "atr_pct": 3.0}, "600002": {"run5": 2.0, "atr_pct": 12.0},
          "600003": {"run5": 2.0, "atr_pct": 3.0}}
    res = quant_topn([_det("600001", 30), _det("600002", 25), _det("600003", 20)], price_features=pf)
    assert [p["code"] for p in res["buy_recommendations"]] == ["600003"]
    assert res["admission_stats"]["excluded"] == {"run_up_5d": 1, "high_volatility": 1}
