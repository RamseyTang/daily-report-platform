"""p6 审计修复回归测试：情绪规范、严格打分校验、兜底分上限、复权、T+1/保险止损口径。"""
import pytest

from app.services import sentiment as sn
from app.services.manual_ai_lean import audit_scoring, expand_lean_output
from app.services.price_adjust import adjust_factors


def test_sentiment_normalize_and_veto():
    assert sn.normalize("positive") == "利好" and sn.normalize("正面") == "利好"
    assert sn.normalize("负面") == "利空" and sn.normalize("bearish") == "利空" and sn.normalize("偏空待核") == "利空"
    assert sn.normalize("风险待核") == "风险" and sn.is_veto("风险") and sn.is_veto("negative")
    assert not sn.is_veto("中性") and sn.normalize("") is None and sn.normalize("乱写") is None
    with pytest.raises(ValueError):
        sn.normalize("乱写", strict=True)


def test_negative_codes_use_shared_normalizer():
    from app.services.short_strategy import negative_codes_from_news
    news = [{"title": "某某科技：控股股东减持", "score": 7, "sentiment": "负面"},
            {"title": "另一家：被立案", "score": 7, "sentiment": "风险"}]
    out = negative_codes_from_news(news, [{"code": "000001", "name": "某某科技"}, {"code": "000002", "name": "另一家"}], 6.5)
    assert out == {"000001", "000002"}


def _src(n):
    return [{"title": f"新闻{i}"} for i in range(n)]


def test_default_score_cap_and_unknown_sentiment_rejected():
    with pytest.raises(ValueError):
        expand_lean_output({"default_score": 7, "items": []}, _src(3))
    with pytest.raises(ValueError):
        expand_lean_output({"default_score": 3, "items": [{"i": 0, "s": 7, "snt": "利好偏空", "b": "x"}]}, _src(3))
    out = expand_lean_output({"default_score": 3, "items": [{"i": 0, "s": 7, "snt": "negative", "b": "x"}]}, _src(3))
    row = out["items"][0]
    assert row["sentiment"] == "利空" and row["sentiment_raw"] == "negative"


def test_audit_reports_true_coverage_and_laziness():
    lazy = {"default_score": 3, "items": [{"i": 0, "s": 8, "snt": "利好", "b": "订单大增"}, {"i": 1, "s": 5}]}
    rep = audit_scoring(lazy, _src(4))
    assert not rep["ok"] and rep["explicit"] == 2 and rep["coverage"] == 0.5 and rep["defaulted"] == 2
    assert rep["empty_reason"] == 1 and rep["missing_sentiment"] == 1
    boiler = {"items": [{"i": i, "s": 4.6, "snt": "中性", "b": "已筛读本条标题，不足以验证"} for i in range(40)]}
    rep2 = audit_scoring(boiler, _src(40))
    assert not rep2["ok"] and rep2["boilerplate"] == 40 and any("扎堆" in p for p in rep2["problems"])
    good = {"items": [{"i": i, "s": 3 + (i % 6), "snt": "中性", "b": "公司" + chr(0x4e00 + i * 7) + chr(0x4e10 + i * 3) + "订单变化"} for i in range(40)]}
    assert audit_scoring(good, _src(40))["ok"]


def test_must_score_keywords_and_focus_stocks_only():
    src = [{"title": "甲公司：控股股东拟减持2%"}, {"title": "乙股份签署日常经营合同"}, {"title": "例行：某基金分红公告"},
           {"title": "国务院常务会议召开"}]
    focus = [("600001", "乙股份")]
    ok = {"default_score": 3, "items": [{"i": 0, "s": 6.8, "snt": "利空", "b": "大股东减持压制股价"},
                                        {"i": 1, "s": 5.5, "snt": "中性", "b": "持仓股日常合同，金额小"}]}
    rep = audit_scoring(ok, src, focus)
    assert rep["ok"] and rep["must"] == 2 and rep["defaulted"] == 2 and rep["coverage"] == 0.5
    miss = {"default_score": 3, "items": [{"i": 0, "s": 6.8, "snt": "利空", "b": "大股东减持压制股价"}]}
    rep2 = audit_scoring(miss, src, focus)
    assert not rep2["ok"] and rep2["must_missing"] == [1]
    out = expand_lean_output(ok, src)
    assert out["items"][3]["sentiment"] == "中性" and out["items"][3]["score"] == 3


def test_adjust_factors_removes_split_gap():
    closes = [10.0, 10.2, 5.2, 5.3]          # 10 送 10：原始 -49%，交易所涨跌 +2%
    chgs = [None, 2.0, 1.96, 1.92]
    f = adjust_factors(closes, chgs)
    adj = [c * k for c, k in zip(closes, f)]
    assert abs(adj[2] / adj[1] - 1 - 0.0196) < 1e-6 and f[-1] == 1.0


def test_auto_stop_intraday_immediate_and_t_plus_1(monkeypatch):
    from app.services import trigger_monitor as tm
    from datetime import datetime
    now = datetime(2026, 11, 3, 10, 0, 0)
    monkeypatch.setattr(tm, "local_now", lambda: now)
    item = {"auto_stop_loss": True, "trigger_kind": "auto_stop_loss", "exit_price": 9.2,
            "exit_reason": "盘中-8%保险止损：买入价 10.00，止损价 9.20", "position_id": "000001_2026-11-02_abc"}
    r = tm._evaluate_auto_stop_loss_candidate(item, {"price": 9.1, "change_pct": -5})
    assert r["action"] == "trigger"
    item_today = dict(item, position_id="000001_2026-11-03_abc")
    r2 = tm._evaluate_auto_stop_loss_candidate(item_today, {"price": 9.1, "change_pct": -5})
    assert r2["action"] != "trigger" and "T+1" in r2["reason"]


def test_offline_calendar_oct8_not_fixed_holiday():
    import sys, os
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "legacy"))
    from utils.trading_calendar import TradingCalendar
    from datetime import date
    assert TradingCalendar()._offline_is_trading_day(date(2026, 10, 8))