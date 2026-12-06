from app.services.short_strategy import (
    STRATEGY_DEFAULTS, apply_sector_cap, exit_decision, apply_exit_rules, max_positions_reached,
    negative_codes_from_news,
)
from app.services.quant_topn import quant_topn


def test_sector_cap_fills_from_next_rank():
    items = [{"code": c, "sector": s} for c, s in
             [("a", "证券"), ("b", "证券"), ("c", "证券"), ("d", "半导体"), ("e", "半导体"), ("f", "半导体"), ("g", "有色")]]
    picks, skipped = apply_sector_cap(items, 5, 2)
    assert [p["code"] for p in picks] == ["a", "b", "d", "e", "g"]
    assert [s["code"] for s in skipped] == ["c", "f"]


def test_sector_of_prefers_market_industry_map():
    from app.services.short_strategy import sector_of
    assert sector_of({"code": "600958", "sector": "券商"}) in ("证券", "券商")
    assert sector_of({"code": "XXXXXX", "sector": "测试"}) == "测试"


def test_quant_topn_applies_sector_cap():
    det = [{"code": f"T0000{i}", "score": 30 - i, "sector": "证券" if i < 3 else "其他%d" % i,
            "event_bucket": "company_event", "info": {"name": "N%d" % i, "price": 10, "change_pct": 1}} for i in range(7)]
    r = quant_topn(det, config={"top_n": 5, "sector_cap": 2})
    codes = [p["code"] for p in r["buy_recommendations"]]
    assert codes == ["T00000", "T00001", "T00003", "T00004", "T00005"]
    assert r["admission_stats"]["excluded"]["sector_cap"] == 1
    assert r["buy_recommendations"][0]["position_pct"] == 10


def test_exit_rules_priority_and_thresholds():
    c = dict(STRATEGY_DEFAULTS, max_hold_days=10)
    assert exit_decision(10, 9.4, 10, 1, cfg=c)["category"] == "stop_loss"
    assert exit_decision(10, 9.41, 10, 1, cfg=c) is None
    assert exit_decision(10, 10.36, 10.8, 3, cfg=c)["category"] == "trailing_take_profit"
    assert exit_decision(10, 10.4, 10.79, 3, cfg=c) is None  # peak < +8%
    assert exit_decision(10, 10.2, 10.3, 2, negative_news=True, cfg=c)["category"] == "negative_news"
    assert exit_decision(10, 10.2, 10.3, 10, cfg=c)["category"] == "max_hold"
    assert exit_decision(10, 10.2, 10.3, 9, cfg=c) is None


class FakeTracker:
    def __init__(self, pos):
        self.pos = pos
        self.closed = []

    def get_open_positions(self):
        return [p for p in self.pos if p["id"] not in {c[0] for c in self.closed}]

    def close_position(self, pid, price, reason, exit_reason_category=""):
        self.closed.append((pid, price, exit_reason_category))
        return {"id": pid}


def test_apply_exit_rules_closes_and_records_reason():
    t = FakeTracker([
        {"id": "1", "code": "600001", "name": "甲", "entry_price": 10, "highest_price": 10, "days_held": 1},
        {"id": "2", "code": "600002", "name": "乙", "entry_price": 10, "highest_price": 11, "days_held": 2},
        {"id": "3", "code": "600003", "name": "丙丙", "entry_price": 10, "highest_price": 10.2, "days_held": 2},
        {"id": "4", "code": "600004", "name": "丁", "entry_price": 10, "highest_price": 10.1, "days_held": 3},
    ])
    snap = {"600001": {"price": 9.3}, "600002": {"price": 10.5}, "600003": {"price": 10.1}, "600004": {"price": 10.0}}
    news = [{"title": "丙丙公司遭立案调查", "sentiment": "利空", "score": 7.0}]
    out = apply_exit_rules(t, snap, news, STRATEGY_DEFAULTS)
    assert {(c[0], c[2]) for c in t.closed} == {("1", "stop_loss"), ("2", "trailing_take_profit"), ("3", "negative_news")}
    assert len(out) == 3


def test_negative_news_needs_score_and_sentiment():
    pos = [{"code": "600003", "name": "丙丙"}]
    assert negative_codes_from_news([{"title": "丙丙 利空", "sentiment": "利空", "score": 5}], pos) == set()
    assert negative_codes_from_news([{"title": "丙丙 利好", "sentiment": "利好", "score": 9}], pos) == set()


def test_max_positions():
    open_ = [{"code": str(i)} for i in range(5)]
    assert max_positions_reached(open_, "9")
    assert not max_positions_reached(open_, "1")
    assert not max_positions_reached(open_[:4], "9")


def test_explicit_close_invalidation_executes_without_treating_ma_as_price():
    cfg = dict(STRATEGY_DEFAULTS, max_hold_days=30, trail_enabled=False)
    for condition, features, days in [
        ("收盘跌破MA20或MA20拐头", {"ma20": 11, "ma20_prev5": 10}, 1),
        ("收盘跌破8元或持有满10个交易日", {}, 10),
        ("收盘跌破10.5元", {}, 1),
    ]:
        tracker = FakeTracker([{"id": "x", "code": "600001", "entry_price": 10,
                                "days_held": days, "invalidate_condition": condition}])
        result = apply_exit_rules(tracker, {"600001": {"price": 10}}, cfg=dict(cfg, exit_on_ma20_break=True),
                                  features={"600001": features})
        assert len(result) == 1
        assert result[0]["category"] in ("thesis_invalidated", "trend_break")


def test_explicit_news_threshold_and_unknown_condition_do_not_spuriously_exit():
    cfg = dict(STRATEGY_DEFAULTS, max_hold_days=30, trail_enabled=False)
    tracker = FakeTracker([{"id": "x", "code": "600001", "name": "甲甲", "entry_price": 10,
                            "days_held": 1, "invalidate_condition": "出现利空（≥8）即取消"}])
    assert not apply_exit_rules(tracker, {"600001": {"price": 10}}, cfg=cfg)
    result = apply_exit_rules(tracker, {"600001": {"price": 10}},
                             [{"title": "甲甲", "sentiment": "利空", "score": 8}],
                             dict(cfg, exit_on_negative_news=False))
    # Live path honors a fully parseable stored news threshold even when the
    # generator flag is off. Score 8 meets the stored clause.
    assert len(result) == 1
    assert result[0]["category"] == "thesis_invalidated"
    assert result[0]["kind"] == "negative_news"


def test_stored_ma_exit_text_is_honored_when_flag_is_off():
    tracker = FakeTracker([{"id": "x", "code": "600001", "entry_price": 10,
                            "days_held": 1, "entry_date": "2000-01-01",
                            "invalidate_condition": "收盘跌破MA20或MA20拐头"}])
    result = apply_exit_rules(
        tracker, {"600001": {"price": 10}},
        cfg=dict(STRATEGY_DEFAULTS, exit_on_ma20_break=False, max_hold_days=30,
                 trail_enabled=False, stop_loss_pct=90, exit_on_negative_news=False),
        features={"600001": {"ma20": 11, "ma20_prev5": 12}},
    )
    assert len(result) == 1
    assert result[0]["category"] == "thesis_invalidated"
