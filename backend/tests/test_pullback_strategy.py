"""顺势回撤（entry_mode=pullback_ma）策略单测：纯函数 + 伪 tracker，不连库、不联网。"""
from app.services import short_strategy as ss
from app.services.quant_topn import quant_topn

NEW = {**ss.STRATEGY_DEFAULTS, "entry_mode": "pullback_ma", "entry_valid_days": 5, "require_trend": True,
       "require_macd_nonneg": True, "max_run5_pct": 12.0, "max_run10_pct": 20.0, "max_atr_pct": 6.0,
       "max_dist_ma20_pct": 12.0, "near_high_pct": 3.0, "negative_news_veto_days": 3,
       "exit_on_ma20_break": True, "trail_enabled": False}


def _bars(n=80, step=0.004, last_drop=0.0):
    c, out = 10.0, []
    for i in range(n):
        c *= 1 + step
        out.append((c * 1.01, c * 0.99, c))
    if last_drop:
        h, l, c = out[-1]
        c2 = c * (1 - last_drop)
        out[-1] = (h, min(l, c2), c2)
    return out


def _uptrend_pullback():
    bars = _bars(step=0.012)
    h, l, c = bars[-1]
    c2 = c * 0.97                                  # 回落，离 20 日高点 >3%
    bars[-1] = (h, c2 * 0.995, c2)
    return ss.compute_features(bars)


def test_defaults_keep_old_behavior():
    assert ss.STRATEGY_DEFAULTS["entry_mode"] == "limit_k"
    assert ss.STRATEGY_DEFAULTS["trail_enabled"] is True
    assert ss.entry_filter_reason(None, ss.STRATEGY_DEFAULTS) == ""


def test_features_trend_and_filters():
    f = ss.compute_features(_bars())
    assert f["trend"] and f["ma20"] > f["ma60"]
    assert ss.entry_filter_reason(f, NEW) == "near_20d_high"          # 收盘就在 20 日高点 = 追高
    down = ss.compute_features(_bars(step=-0.004))
    assert ss.entry_filter_reason(down, NEW) in ("not_uptrend", "macd_negative")
    assert ss.entry_filter_reason(None, NEW) == "no_price_history"


def test_pullback_plan_fields():
    f = _uptrend_pullback()
    plan = ss.pullback_plan(f, NEW, None)
    assert plan["buy_price"] == round(f["ma10"] * 1.01, 2)
    assert plan["stop_loss"] == round(plan["buy_price"] * 0.94, 2)
    assert plan["trigger_rule"]["price_max"] == plan["buy_price"]
    assert plan["candidate_valid_days"] == 6
    assert "不设移动止盈" in plan["exit_plan"] and "MA20" in plan["exit_plan"]


def test_exit_rules_ma20_break_and_no_trailing():
    feat = {"ma20": 10.5, "ma20_prev5": 10.4}
    d = ss.exit_decision(10.0, 10.3, 10.3, 1, cfg=NEW, features=feat)
    assert d["category"] == "trend_break"
    # +10% 后回撤 5%：旧规则会移动止盈，新规则关闭
    assert ss.exit_decision(10.0, 10.45, 11.0, 2, cfg=NEW, features={"ma20": 10.0, "ma20_prev5": 9.9}) is None
    assert ss.exit_decision(10.0, 10.45, 11.0, 2, cfg=ss.STRATEGY_DEFAULTS)["category"] == "trailing_take_profit"
    assert ss.exit_decision(10.0, 9.39, 10.0, 1, cfg=NEW)["category"] == "stop_loss"
    assert ss.exit_decision(10.0, 10.2, 10.2, 5, cfg=NEW, features={"ma20": 10.0, "ma20_prev5": 9.9})["category"] == "max_hold"
    assert ss.exit_decision(10.0, 10.2, 10.2, 1, cfg=NEW, negative_news=True)["category"] == "negative_news"


def _detail(code, score):
    return {"code": code, "score": score, "event_bucket": "company_event", "reasons": ["新闻直连"],
            "info": {"name": f"S{code}", "price": 10.0, "change_pct": 0.5}}


def test_quant_topn_pullback_requires_trend_and_vetoes_negative():
    good = _uptrend_pullback()
    down = ss.compute_features(_bars(step=-0.004))
    dets = [_detail("600001", 9), _detail("600002", 8), _detail("600003", 7)]
    pf = {"600001": good, "600002": down, "600003": good}
    res = quant_topn(dets, config={**NEW, "signal_date": "2026-10-30"}, price_features=pf, negative_codes={"600003"})
    picks = res["buy_recommendations"]
    assert [p["code"] for p in picks] == ["600001"]
    p = picks[0]
    assert p["entry_mode"] == "pullback_ma" and p["buy_price"] == round(good["ma10"] * 1.01, 2)
    assert p["valid_until"] and p["stop_loss"] and p["exit_plan"]
    ex = res["admission_stats"]["excluded"]
    assert ex.get("negative_news") == 1 and ex.get("not_uptrend", 0) + ex.get("macd_negative", 0) == 1


def test_quant_topn_old_mode_unchanged():
    res = quant_topn([_detail("600001", 9)], config={"signal_date": "2026-10-30"})
    assert res["buy_recommendations"][0]["buy_price"] == 9.8


class FakeTracker:
    def __init__(self, items):
        self.items = items
        self.archived, self.updated = [], {}

    def get_watchlist(self):
        return [w for w in self.items if w["status"] == "watching"]

    def archive_watchlist_item(self, item_id, reason, price=0.0):
        for w in self.items:
            if w["id"] == item_id:
                w.update(status="archived", archive_reason=reason)
                self.archived.append(w)
                return w

    def update_watchlist_item(self, item_id, **fields):
        self.updated[item_id] = fields
        return fields


def test_refresh_watchlist_archives_broken_and_reprices(monkeypatch):
    good, down = _uptrend_pullback(), ss.compute_features(_bars(step=-0.004))
    monkeypatch.setattr(ss, "price_features", lambda db, codes, as_of, snap=None: {"600001": good, "600002": down})
    monkeypatch.setattr(ss, "recent_negative_codes", lambda *a, **k: set())
    t = FakeTracker([{"id": "a", "code": "600001", "name": "A", "status": "watching", "recommend_date": "2026-10-30"},
                     {"id": "b", "code": "600002", "name": "B", "status": "watching", "recommend_date": "2026-10-30"}])
    res = ss.refresh_pullback_watchlist(t, None, "2026-10-30", cfg=NEW)
    assert [a["code"] for a in res["archived"]] == ["600002"]
    assert t.updated["a"]["buy_price"] == round(good["ma10"] * 1.01, 2)
    assert ss.refresh_pullback_watchlist(t, None, "2026-10-30", cfg=ss.STRATEGY_DEFAULTS) == {"archived": [], "updated": []}

