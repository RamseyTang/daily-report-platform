import json
import threading
import time
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest


MINUTE_TEST_NOW = datetime(2026, 8, 28, 10, 0).timestamp()


@pytest.fixture(autouse=True)
def _assume_trading_day(monkeypatch, request):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "is_trading_day_safe", lambda day=None: True)
    if request.node.name != "test_notification_target_resolution_does_not_construct_notifier":
        monkeypatch.setattr(trigger_monitor, "_configured_notification_targets", lambda *_: [])
    monkeypatch.setattr(
        trigger_monitor,
        "verified_trading_day",
        lambda day=None: (True, "test calendar"),
    )


def _watch_item(**overrides):
    today = datetime.now().strftime("%Y-%m-%d")
    item = {
        "id": "watch_000001_test",
        "code": "000001",
        "name": "平安银行",
        "ref_price": 10.0,
        "target_price": 14.0,
        "stop_loss": 9.0,
        "position_size": "轻仓5%",
        "holding_type": "中线3-6月",
        "reason": "测试买入逻辑",
        "news_title": "测试新闻",
        "catalyst": "测试催化",
        "recommend_date": today,
        "added_date": today,
        "status": "watching",
        "trigger_condition": "突破 10.5 元",
        "trigger_rule": {
            "trigger_type": "breakout",
            "breakout_price": 10.5,
            "confirm_condition": "现价站上10.5元",
        },
        "invalidate_condition": "跌破 9 元",
        "max_active_days": 21,
    }
    item.update(overrides)
    return item


def test_evaluate_breakout_trigger_and_overheat_cooldown(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item()
    triggered = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=0,
    )
    assert triggered["action"] == "trigger"
    assert "触发条件满足" in triggered["reason"]

    overheated = evaluate_trigger_candidate(
        item,
        {"price": 11.4, "change_pct": 9.5},
        volume_ratio=0,
    )
    assert overheated["action"] == "pending"
    assert overheated["lifecycle_status"] == "price_deviated"
    assert "追价上限" in overheated["reason"]

    recovered = evaluate_trigger_candidate(
        item,
        {"price": 10.4, "change_pct": 1.0},
        volume_ratio=0,
    )
    assert recovered["action"] == "pending"
    assert recovered["lifecycle_status"] == "watching"


def test_candidate_expiry_uses_trading_days(app_module, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "trading_days_between_safe", lambda start, end=None: 5)
    decision = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(candidate_valid_days=5),
        {"price": 10.0, "change_pct": 0.0},
    )

    assert decision["action"] == "archive"
    assert "5 个交易日" in decision["reason"]


def test_evidence_tagged_candidate_waits_when_volume_baseline_is_missing(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(evidence_level="S2")
    blocked = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=0,
    )
    triggered = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=1.1,
    )

    assert blocked["action"] == "pending"
    assert blocked["lifecycle_status"] == "watching"
    assert blocked["retryable"] is True
    assert blocked["wait_reason"] == "volume_baseline_missing"
    assert "缺少成交量基准" in blocked["reason"]
    assert triggered["action"] == "trigger"


def test_pullback_without_confirmation_does_not_auto_trigger(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        trigger_condition="回踩 10.5 元低吸",
        trigger_rule={"trigger_type": "pullback", "price_max": 10.5},
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    pending = evaluate_trigger_candidate(
        item,
        {"price": 10.4, "change_pct": -1.0},
        volume_ratio=0,
    )

    assert pending["action"] == "pending"
    assert pending["trigger_rule"]["trigger_type"] == "pullback"
    assert "缺少企稳确认" in pending["reason"]


def test_structured_breakout_rule_requires_volume_confirmation(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        trigger_condition="放量突破 10.5 元",
        trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 10.5,
            "min_volume_ratio": 1.5,
        },
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    weak_volume = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=1.1,
    )
    assert weak_volume["action"] == "pending"
    assert "量比" in weak_volume["reason"]

    strong_volume = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=1.6,
    )
    assert strong_volume["action"] == "trigger"
    assert strong_volume["trigger_rule_source"] == "structured"


@pytest.mark.parametrize(
    ("condition", "volume_ratio", "expected"),
    [
        ("量比不低于1.2", 1.5, True),
        ("量比不低于1.2", 1.0, False),
        ("量比不小于1.2", 1.5, True),
        ("量比不少于1.2", 1.5, True),
        ("量比不得低于1.2", 1.5, True),
        ("量比不能低于1.2", 1.5, True),
        ("量比不可低于1.2", 1.5, True),
        ("量比不应低于1.2", 1.5, True),
        ("量比至少1.2", 1.5, True),
        ("量比大于等于1.2", 1.5, True),
        ("量比低于1.2", 1.0, True),
        ("量比低于1.2", 1.5, False),
        ("量比小于1.2", 1.0, True),
        ("量比不高于1.2", 1.0, True),
        ("量比不高于1.2", 1.5, False),
        ("量比不超过1.2", 1.0, True),
        ("量比不得超过1.2", 1.0, True),
        ("量比至多1.2", 1.0, True),
        ("量比最多1.2", 1.0, True),
        ("量比少于1.2", 1.0, True),
        ("量比上限1.2", 1.0, True),
        ("量比1.2以内", 1.0, True),
        ("量比不足1.2", 1.0, True),
        ("量比回落1.2", 1.0, True),
    ],
)
def test_volume_ratio_explicit_bound_semantics(app_module, condition, volume_ratio, expected):
    from app.services.trigger_monitor import _condition_hit

    hit, _, parsed = _condition_hit(
        condition,
        {"price": 10.0, "change_pct": 0.0},
        volume_ratio=volume_ratio,
        mode="trigger",
    )

    assert parsed is True
    assert hit is expected


@pytest.mark.parametrize(
    ("condition", "quote", "factor", "expected"),
    [
        ("RSI不低于50", {"price": 10.0, "change_pct": 0.0}, {"rsi_14": 55}, True),
        ("RSI不低于50", {"price": 10.0, "change_pct": 0.0}, {"rsi_14": 45}, False),
        ("涨幅不低于2%", {"price": 10.0, "change_pct": 3.0}, None, True),
        ("涨幅不低于2%", {"price": 10.0, "change_pct": 1.0}, None, False),
    ],
)
def test_metric_lower_bound_negation_is_not_reversed(app_module, condition, quote, factor, expected):
    from app.services.trigger_monitor import _condition_hit

    hit, _, parsed = _condition_hit(
        condition,
        quote,
        volume_ratio=1.0,
        factor=factor,
        mode="trigger",
    )

    assert parsed is True
    assert hit is expected


@pytest.mark.parametrize(
    ("condition", "quote", "volume_ratio", "factor", "expected"),
    [
        ("RSI不大于30", {"price": 10.0}, 1.0, {"rsi_14": 25}, True),
        ("RSI不大于30", {"price": 10.0}, 1.0, {"rsi_14": 35}, False),
        ("量比不得低于1.2", {"price": 10.0}, 1.5, None, True),
        ("量比不得低于1.2", {"price": 10.0}, 1.0, None, False),
        ("量比<=1.2", {"price": 10.0}, 1.0, None, True),
        ("量比<=1.2", {"price": 10.0}, 1.5, None, False),
        ("跌幅不大于5%", {"price": 10.0, "change_pct": -4.0}, 1.0, None, True),
        ("跌幅不大于5%", {"price": 10.0, "change_pct": -6.0}, 1.0, None, False),
    ],
)
def test_metric_audit_bound_semantics(
    app_module, condition, quote, volume_ratio, factor, expected,
):
    from app.services.trigger_monitor import _condition_hit

    hit, _, parsed = _condition_hit(
        condition,
        quote,
        volume_ratio=volume_ratio,
        factor=factor,
        mode="trigger",
    )

    assert parsed is True
    assert hit is expected


@pytest.mark.parametrize(
    ("condition", "volume_ratio", "expected"),
    [
        ("量比<1.2", 1.0, True),
        ("量比<=1.2", 1.0, True),
        ("量比≤1.2", 1.0, True),
        ("量比>1.2", 1.5, True),
        ("量比>=1.2", 1.5, True),
        ("量比≥1.2", 1.5, True),
    ],
)
def test_metric_symbolic_comparisons(app_module, condition, volume_ratio, expected):
    from app.services.trigger_monitor import _condition_hit

    hit, _, parsed = _condition_hit(
        condition,
        {"price": 10.0},
        volume_ratio=volume_ratio,
        mode="trigger",
    )

    assert parsed is True
    assert hit is expected


@pytest.mark.parametrize(
    "condition",
    [
        "RSI不低于30不高于70",
        "RSI等于50",
        "RSI介于30到70区间",
        "RSI不宜低于50",
        "RSI约50",
        "RSI50左右",
        "RSI附近50",
        "RSI大致50",
    ],
)
def test_metric_ambiguous_or_unsupported_comparisons_fail_closed(app_module, condition):
    from app.services.trigger_monitor import _condition_hit

    hit, _, parsed = _condition_hit(
        condition,
        {"price": 10.0},
        volume_ratio=1.0,
        factor={"rsi_14": 50},
        mode="trigger",
    )

    assert hit is False
    assert parsed is False


@pytest.mark.parametrize("condition", ["涨幅不超过2%", "涨幅低于2%", "跌幅不超过5%"])
def test_change_pct_condition_never_treats_missing_data_as_zero(app_module, condition):
    from app.services.trigger_monitor import _condition_hit

    hit, reason, parsed = _condition_hit(
        condition,
        {"price": 10.0},
        volume_ratio=1.0,
        mode="trigger",
    )

    assert (hit, parsed) == (False, True)
    assert "涨跌幅数据缺失" in reason


@pytest.mark.parametrize(
    ("condition", "factor"),
    [
        ("RSI不高于30", {"rsi_14": float("inf")}),
        ("RSI不高于30", {"rsi_14": float("-inf")}),
        ("RSI不高于30", {"rsi_14": float("nan")}),
        ("RSI不高于30", {"rsi_14": "bad"}),
        ("MACD高于0", {"macd": 1, "macd_signal": 0, "macd_hist": float("inf")}),
        ("KDJ高于50", {"kdj_k": "bad", "kdj_d": 40, "kdj_j": 60}),
    ],
)
def test_technical_conditions_reject_non_finite_or_non_numeric_factors(
    app_module, condition, factor,
):
    from app.services.trigger_monitor import _condition_hit

    hit, reason, parsed = _condition_hit(
        condition,
        {"price": 10.0},
        volume_ratio=1.0,
        factor=factor,
        mode="trigger",
    )

    assert (hit, parsed) == (False, True)
    assert "缺失或无效" in reason


def test_structured_all_of_honors_volume_lower_bound(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(trigger_rule={
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "all_of": ["量比不低于1.2", "RSI不低于50"],
    })

    result = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=1.5,
        factor={"rsi_14": 55},
    )

    assert result["action"] == "trigger"


def test_pullback_minute_hold_confirmation_uses_local_quote_history(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    item = _watch_item(
        trigger_condition="回踩 10.0-10.5 区间低吸",
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 10.0,
            "price_max": 10.5,
            "confirm_required": True,
            "confirm_condition": "5分钟不破",
        },
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 300, 10.10),
        (now - 240, 10.12),
        (now - 180, 10.20),
        (now - 120, 10.18),
        (now - 60, 10.25),
        (now, 10.30),
    ]
    triggered = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.3, "change_pct": -0.5},
        volume_ratio=0,
    )
    assert triggered["action"] == "trigger"
    assert "5分钟最低价" in triggered["reason"]

    trigger_monitor._QUOTE_HISTORY["000001"][2] = (now - 180, 9.95)
    pending = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.3, "change_pct": -0.5},
        volume_ratio=0,
    )
    assert pending["action"] == "pending"
    assert "不破线" in pending["reason"]


def test_pullback_minute_hold_confirmation_uses_persisted_quote_samples(app_module, db, monkeypatch):
    from app.models.live_trading import LiveQuoteSample
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    db.query(LiveQuoteSample).delete()
    db.add_all([
        LiveQuoteSample(code="000001", name="平安银行", price=10.10, sampled_at=datetime.fromtimestamp(now - 300)),
        LiveQuoteSample(code="000001", name="平安银行", price=10.12, sampled_at=datetime.fromtimestamp(now - 240)),
        LiveQuoteSample(code="000001", name="平安银行", price=10.20, sampled_at=datetime.fromtimestamp(now - 180)),
        LiveQuoteSample(code="000001", name="平安银行", price=10.18, sampled_at=datetime.fromtimestamp(now - 120)),
        LiveQuoteSample(code="000001", name="平安银行", price=10.25, sampled_at=datetime.fromtimestamp(now - 60)),
    ])
    db.commit()
    item = _watch_item(
        trigger_condition="回踩 10.0-10.5 区间低吸",
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 10.0,
            "price_max": 10.5,
            "confirm_required": True,
            "confirm_condition": "5分钟不破",
        },
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    decision = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.3, "change_pct": -0.5},
        db=db,
        volume_ratio=0,
    )

    assert decision["action"] == "trigger"
    assert "5分钟最低价" in decision["reason"]


def test_quote_history_replay_does_not_read_future_samples(app_module, db):
    from app.models.live_trading import LiveQuoteSample
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    db.query(LiveQuoteSample).delete()
    db.add_all([
        LiveQuoteSample(code="000001", price=10.1, sampled_at=datetime.fromtimestamp(now - 60)),
        LiveQuoteSample(code="000001", price=99.0, sampled_at=datetime.fromtimestamp(now + 60)),
    ])
    db.commit()

    rows = trigger_monitor._quote_history_rows("000001", db=db, now_ts=now, window_secs=300)

    assert [price for _, price in rows] == [10.1]


def test_text_pullback_minute_hold_confirmation_requires_structured_rule(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    item = _watch_item(
        trigger_condition="回踩 10.0-10.5 区间低吸，5分钟不破",
        trigger_rule=None,
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 300, 10.10),
        (now - 240, 10.12),
        (now - 180, 10.20),
        (now - 120, 10.18),
        (now - 60, 10.25),
        (now, 10.30),
    ]
    decision = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.3, "change_pct": -0.5},
        volume_ratio=0,
    )

    assert decision["action"] == "pending"
    assert decision["trigger_rule"]["source"] == "inferred_text"
    assert decision["trigger_rule"]["confirm_condition"] == "5分钟不破"
    assert decision["lifecycle_status"] == "blocked"
    assert "自然语言规则" in decision["reason"]


@pytest.mark.parametrize(("trigger_condition", "expected"), [
    ("连续15分钟站稳10.50元", "连续15分钟站稳10.50元"),
    ("15分钟不破10.50元", "15分钟不破10.50元"),
    ("5/15分钟不破10.50元", "5/15分钟不破10.50元"),
    ("保持15分钟不跌回10.50元", "连续15分钟不破10.50"),
    ("站上10.50元后保持15分钟", "连续15分钟站稳10.50"),
    ("突破10.50元，保持15分钟不跌回10.50元", "连续15分钟不破10.50"),
    ("放量突破10.50元，保持15分钟不跌回10.50元", "连续15分钟不破10.50"),
    ("放量站上10.50元后保持15分钟", "连续15分钟站稳10.50"),
    ("突破10.50元并保持15分钟", "连续15分钟站稳10.50"),
    ("连续15分钟现价不低于60.50元", "连续15分钟站稳60.50"),
])
def test_normalize_trigger_rule_supports_bounded_minute_phrases(
    app_module, trigger_condition, expected,
):
    from app.services.trigger_monitor import normalize_trigger_rule

    rule = normalize_trigger_rule({
        "trigger_condition": trigger_condition,
        "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.5},
    })

    assert rule["confirm_condition"] == expected


def test_candidate_rejects_trigger_text_minute_mismatch_and_external_gate(app_module):
    from app.services.trigger_monitor import candidate_automation_issue

    minute_mismatch = _watch_item(
        trigger_condition="站上10.50元后保持15分钟",
        trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 10.5,
            "confirm_condition": "连续5分钟站稳10.50元",
        },
    )
    external_gate = _watch_item(
        trigger_condition="突破10.50元且市场广度稳定",
    )

    assert "15分钟" in candidate_automation_issue(minute_mismatch, minute_mismatch["trigger_rule"])
    minute_mismatch["trigger_condition"] = "5/15分钟不破10.50元"
    minute_mismatch["trigger_rule"]["confirm_condition"] = "15分钟不破10.50元"
    assert "5/15分钟" in candidate_automation_issue(
        minute_mismatch, minute_mismatch["trigger_rule"],
    )
    assert "市场/板块外部上下文" in candidate_automation_issue(
        external_gate, external_gate["trigger_rule"],
    )


def test_candidate_rejects_minute_semantic_threshold_and_reclaim_drift(app_module):
    from app.services.trigger_monitor import candidate_automation_issue

    item = _watch_item(
        trigger_condition="突破10.50元，保持15分钟不跌回10.50元",
        trigger_rule={
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "连续15分钟不破10.50元",
        },
    )
    assert candidate_automation_issue(item, item["trigger_rule"]) == ""

    item["trigger_condition"] = "连续15分钟站稳10.50元"
    assert "语义不一致" in candidate_automation_issue(item, item["trigger_rule"])

    item["trigger_rule"]["confirm_condition"] = "连续15分钟站稳10.40元"
    assert "阈值价位不一致" in candidate_automation_issue(item, item["trigger_rule"])

    item["trigger_condition"] = "连续15分钟站稳10.50元并重新站上10.60元"
    item["trigger_rule"]["confirm_condition"] = "连续15分钟站稳10.50元并重新站上10.55元"
    assert "重新站上价位不一致" in candidate_automation_issue(item, item["trigger_rule"])


def test_candidate_rejects_external_conditions_in_rule_fields_and_industry_shorthand(app_module):
    from app.services.trigger_monitor import candidate_automation_issue

    cases = [
        ({"confirm_condition": "半导体行业涨幅>2%"}, {}),
        ({"all_of": ["军工量比>1.5"]}, {}),
        ({"any_of": ["新能源板块涨幅>2%"]}, {}),
        ({"volume_condition": "半导体量比>1.5"}, {}),
        ({}, {"industry_condition": "军工涨幅>2%"}),
        ({}, {"confirm_condition": "军工板块量比>1.5"}),
        ({}, {"volume_condition": "军工板块涨幅>2%"}),
        ({}, {"trigger_condition": "突破10.50元且军工板块量比>1.5"}),
        ({}, {"invalidate_condition": "军工板块涨幅低于0时退出"}),
    ]
    for rule_fields, item_fields in cases:
        item = _watch_item(**item_fields)
        rule = dict(item["trigger_rule"])
        rule.update(rule_fields)
        assert "市场/板块外部上下文" in candidate_automation_issue(item, rule)


def test_candidate_rejects_unknown_minute_phrase(app_module):
    from app.services.trigger_monitor import candidate_automation_issue

    item = _watch_item(trigger_condition="突破10.50元后观察15分钟")

    assert "无法规范化的分钟确认" in candidate_automation_issue(item, item["trigger_rule"])


def test_minute_price_floor_requires_full_same_session_trajectory(app_module):
    from app.services import trigger_monitor

    start = datetime(2026, 8, 28, 9, 30).timestamp()
    item = _watch_item(
        code="300857",
        ref_price=60.5,
        target_price=70.0,
        stop_loss=55.0,
        trigger_condition="连续15分钟现价不低于60.50元",
        trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 60.5,
            "confirm_condition": "连续15分钟现价不低于60.50元",
        },
    )

    early = trigger_monitor.evaluate_trigger_candidate(
        item, {"price": 60.5, "change_pct": 0.0}, now_ts=start,
        history_rows=[(start, 60.5)],
    )
    assert early["action"] == "pending"
    assert "已观察 0 / 15 分钟" in early["reason"]

    confirmed_at = start + 15 * 60
    history_rows = [(start + offset * 60, 60.5) for offset in range(16)]
    confirmed = trigger_monitor.evaluate_trigger_candidate(
        item, {"price": 60.5, "change_pct": 0.0}, now_ts=confirmed_at,
        history_rows=history_rows,
    )
    assert confirmed["action"] == "trigger"
    assert "15分钟最低价" in confirmed["reason"]


def test_minute_hold_accepts_real_polling_jitter_and_rejects_gaps(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    rule = {
        "code": "000001",
        "breakout_price": 10.5,
        "confirm_condition": "15分钟站稳10.50元",
    }
    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 906.2 + index * 60.2, 10.6)
        for index in range(16)
    ]
    hit, reason, parsed = trigger_monitor._minute_hold_confirmation(
        rule, {"price": 10.6}, now_ts=now,
    )
    assert (hit, parsed) == (True, True)
    assert "15分钟最低价" in reason

    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 906, 10.6), (now - 846, 10.6), (now - 666, 10.6),
        (now - 606, 10.6), (now - 546, 10.6), (now - 486, 10.6),
        (now - 426, 10.6), (now - 366, 10.6), (now - 306, 10.6),
        (now - 246, 10.6), (now - 186, 10.6), (now - 126, 10.6),
        (now - 66, 10.6),
    ]
    hit, reason, parsed = trigger_monitor._minute_hold_confirmation(
        rule, {"price": 10.6}, now_ts=now,
    )
    assert (hit, parsed) == (False, True)
    assert "轨迹断档" in reason


def test_minute_hold_checks_explicit_floor_and_reclaim_price(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 306 + index * 60.2, 10.06) for index in range(6)
    ]
    rule = {
        "code": "000001",
        "trigger_type": "pullback",
        "price_min": 10.08,
        "price_max": 10.30,
        "confirm_condition": "连续5分钟不破10.05并重新站上10.20",
    }

    hit, reason, parsed = trigger_monitor._minute_hold_confirmation(
        rule, {"price": 10.15}, now_ts=now,
    )
    assert (hit, parsed) == (False, True)
    assert "不破线 10.05" in reason
    assert "收复线 10.20" in reason

    hit, _, _ = trigger_monitor._minute_hold_confirmation(
        rule, {"price": 10.22}, now_ts=now,
    )
    assert hit is True


def test_breakout_minute_hold_uses_breakout_not_stop_as_floor(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 306, 10.6),
        (now - 246, 10.6),
        (now - 186, 10.4),
        (now - 126, 10.6),
        (now - 66, 10.6),
    ]
    rule = {
        "code": "000001",
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "stop_loss": 9.0,
        "confirm_condition": "5分钟站稳10.50元",
    }

    hit, reason, _ = trigger_monitor._minute_hold_confirmation(
        rule, {"price": 10.6}, now_ts=now,
    )

    assert hit is False
    assert "不破线 10.50" in reason


def test_pullback_reclaim_can_trigger_after_price_moves_above_zone(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    trigger_monitor._QUOTE_HISTORY["600111"] = [
        (now - 906, 38.83),
        *[(now - 846 + index * 60, 38.90) for index in range(14)],
    ]
    item = _watch_item(
        code="600111",
        ref_price=37.45,
        target_price=42.5,
        stop_loss=36.7,
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 38.7,
            "price_max": 39.0,
            "confirm_required": True,
            "all_of": ["连续5/15分钟不破38.60并重新站上39.00"],
            "min_volume_ratio": 1.2,
            "max_chase_pct": 2.0,
        },
    )

    result = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 39.02, "change_pct": 3.0},
        volume_ratio=1.4,
    )

    assert result["action"] == "trigger"
    assert "回踩上沿 39.00" in result["reason"]


def test_pullback_reclaim_requires_observed_touch_of_zone(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    trigger_monitor._QUOTE_HISTORY["600111"] = [
        (now - 906 + index * 60, 39.10) for index in range(16)
    ]
    item = _watch_item(
        code="600111",
        ref_price=37.45,
        target_price=42.5,
        stop_loss=36.7,
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 38.7,
            "price_max": 39.0,
            "confirm_required": True,
            "confirm_condition": "连续15分钟不破38.60并重新站上39.00",
            "min_volume_ratio": 1.2,
            "max_chase_pct": 2.0,
        },
    )

    result = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 39.10, "change_pct": 3.0},
        volume_ratio=1.4,
    )

    assert result["action"] == "pending"
    assert "窗口最低价 39.10 > 回踩上沿 39.00" in result["reason"]


def test_pullback_any_of_does_not_leak_reclaim_permission_to_other_branch(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    item = _watch_item(
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 9.8,
            "price_max": 10.5,
            "confirm_required": True,
            "any_of": ["连续5分钟不破9.80并重新站上10.50", "MACD金叉"],
        },
    )

    result = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        factor={"macd": 1.0, "macd_signal": 0.5, "macd_hist": 0.5},
    )

    assert result["action"] == "pending"
    assert "分钟确认样本不足" in result["reason"]


def test_structured_all_of_reuses_minute_confirmation(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 306 + index * 60, 10.6) for index in range(6)
    ]
    rule = {
        "code": "000001",
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "all_of": ["连续5分钟不破10.50", "MACD金叉"],
    }

    hit, reason, parsed = trigger_monitor._confirmation_satisfied(
        rule,
        {"price": 10.6, "change_pct": 1.0},
        volume_ratio=1.2,
        factor={"macd": 0.3, "macd_signal": 0.2, "macd_hist": 0.1},
    )

    assert (hit, parsed) == (True, True)
    assert "5分钟最低价" in reason
    assert "MACD" in reason


def test_breakout_chase_anchor_is_derived_and_tracks_latest_breakout_price(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    rule = {
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "max_chase_pct": 3,
        "confirm_condition": "现价站上10.5元",
    }
    item = _watch_item(trigger_rule=rule, ref_price=10.0)
    first = evaluate_trigger_candidate(item, {"price": 10.7}, volume_ratio=0)

    assert first["action"] == "trigger"
    assert first["max_chase_anchor"] == 10.5
    assert first["max_chase_anchor_source"] == "breakout_price"
    assert first["max_chase_upper_price"] == pytest.approx(10.815)
    assert "chase_anchor_price" not in first["trigger_rule"]
    assert "chase_anchor_price" not in rule

    rule["breakout_price"] = 11.0
    second = evaluate_trigger_candidate(item, {"price": 11.1}, volume_ratio=0)
    assert second["action"] == "trigger"
    assert second["max_chase_anchor"] == 11.0
    assert "chase_anchor_price" not in second["trigger_rule"]


def test_explicit_breakout_chase_anchor_conflict_blocks_automation(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(trigger_rule={
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "max_chase_pct": 3,
        "chase_anchor_price": 10.0,
        "min_volume_ratio": 1.0,
    })
    decision = evaluate_trigger_candidate(item, {"price": 10.5}, volume_ratio=1.1)

    assert decision["action"] == "pending"
    assert decision["lifecycle_status"] == "blocked"
    assert "规则冲突" in decision["reason"]
    assert decision["max_chase_anchor_source"] == "explicit"


def test_intraday_volume_ratio_progress_is_conservative_and_lunch_freezes(app_module):
    from app.services import trigger_monitor

    assert trigger_monitor._a_share_volume_progress(datetime(2026, 7, 21, 9, 31)) == pytest.approx(0.05)
    assert trigger_monitor._a_share_volume_progress(datetime(2026, 7, 21, 11, 30)) == pytest.approx(0.55)
    assert trigger_monitor._a_share_volume_progress(datetime(2026, 7, 21, 12, 30)) == pytest.approx(0.55)
    assert trigger_monitor._a_share_volume_progress(datetime(2026, 7, 21, 15, 0)) == pytest.approx(1.0)


def test_intraday_volume_ratio_uses_same_time_expected_volume(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services import trigger_monitor
    from app.utils.time_utils import local_today

    db.query(StockSnapshot).filter(StockSnapshot.code == "009999").delete()
    for day_offset in range(1, 6):
        db.add(StockSnapshot(
            date=local_today() - timedelta(days=day_offset),
            code="009999",
            name="量能测试",
            price=10.0,
            volume=1000,
        ))
    db.commit()

    assert trigger_monitor._volume_ratio(
        db, "009999", 250, now=datetime(2026, 7, 21, 10, 0),
    ) == pytest.approx(1.0)
    assert trigger_monitor._volume_ratio(
        db, "009999", 550, now=datetime(2026, 7, 21, 12, 30),
    ) == pytest.approx(1.0)


def test_provider_quote_time_is_preserved_and_stale_quotes_are_rejected(app_module):
    from app.services import trigger_monitor

    fields = [""] * 39
    fields[1] = "平安银行"
    fields[2] = "000001"
    fields[3] = "10.50"
    fields[6] = "100000"
    fields[30] = "20260721103000"
    fields[32] = "1.20"
    parsed = trigger_monitor._parse_tencent_quote_text(
        f'v_sz000001="{"~".join(fields)}";'
    )["000001"]

    assert parsed["ts"] == "2026-07-21 10:30:00"
    fresh, _ = trigger_monitor._quote_freshness(
        parsed, now=datetime(2026, 7, 21, 10, 31),
    )
    stale, reason = trigger_monitor._quote_freshness(
        parsed, now=datetime(2026, 7, 21, 10, 40),
    )
    assert fresh is True
    assert stale is False
    assert "过期" in reason


def test_quote_fetch_keeps_per_symbol_stale_rejection_reason(app_module, monkeypatch):
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import utils.no_proxy_http as no_proxy_http

    monkeypatch.setattr(no_proxy_http, "no_proxy_session", lambda: object())
    monkeypatch.setattr(trigger_monitor, "local_now", lambda: datetime(2026, 7, 21, 10, 0, 0))
    monkeypatch.setattr(
        trigger_monitor,
        "_fetch_tencent_candidate_quotes",
        lambda session, codes: {
            "000001": {
                "code": "000001",
                "price": 10.0,
                "ts": "2026-07-21 09:00:00",
                "quote_source": "tencent",
            }
        },
    )
    monkeypatch.setattr(trigger_monitor, "_fetch_sina_candidate_quotes", lambda session, codes: {})

    assert trigger_monitor.fetch_candidate_quotes(["000001"]) == {}
    assert "腾讯: 上游行情已过期" in trigger_monitor._last_quote_rejections["000001"]


def test_minute_confirmation_with_external_context_requires_manual_confirmation(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - offset, 10.6) for offset in (360, 300, 240, 180, 120, 60, 0)
    ]
    item = _watch_item(trigger_rule={
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "confirm_condition": "5分钟站稳10.50元且板块相对强度转正",
    })
    decision = trigger_monitor.evaluate_trigger_candidate(item, {"price": 10.6}, volume_ratio=0)

    assert decision["action"] == "pending"
    assert "需人工确认" in decision["reason"]


def test_quote_sample_retention_keeps_at_least_ten_days(app_module, db):
    from app.models.live_trading import LiveQuoteSample
    from app.services import trigger_monitor
    from app.utils.time_utils import local_now

    db.query(LiveQuoteSample).delete()
    now = local_now()
    db.add_all([
        LiveQuoteSample(code="000001", name="旧样本", price=10.0, sampled_at=now - timedelta(days=11)),
        LiveQuoteSample(code="000002", name="审计样本", price=10.0, sampled_at=now - timedelta(days=9)),
    ])
    db.commit()

    trigger_monitor._cleanup_quote_samples(db)
    db.commit()
    assert [row.code for row in db.query(LiveQuoteSample).order_by(LiveQuoteSample.code).all()] == ["000002"]


def test_evaluate_technical_condition_uses_local_factor(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        trigger_condition="MACD 金叉转强",
        trigger_rule={"trigger_type": "technical", "confirm_condition": "MACD 金叉转强"},
        ref_price=10.0,
        target_price=20.0,
        stop_loss=8.0,
    )
    pending = evaluate_trigger_candidate(
        item,
        {"price": 10.2, "change_pct": 1.0},
        factor={"macd": 0.1, "macd_signal": 0.2, "macd_hist": -0.1},
    )
    assert pending["action"] == "pending"

    triggered = evaluate_trigger_candidate(
        item,
        {"price": 10.2, "change_pct": 1.0},
        factor={"macd": 0.3, "macd_signal": 0.2, "macd_hist": 0.2},
    )
    assert triggered["action"] == "trigger"
    assert "MACD" in triggered["reason"]


def test_sector_condition_is_not_treated_as_stock_change(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    sector_only = _watch_item(
        trigger_condition="军工板块当日涨幅>2%",
        trigger_rule={"trigger_type": "technical", "confirm_condition": "军工板块当日涨幅>2%"},
        ref_price=10.0,
        target_price=20.0,
        stop_loss=8.0,
    )
    pending = evaluate_trigger_candidate(
        sector_only,
        {"price": 10.2, "change_pct": 3.0},
        volume_ratio=0,
    )
    assert pending["action"] == "pending"
    assert "市场/板块外部上下文" in pending["reason"]
    assert "需人工确认" in pending["reason"]

    mixed = _watch_item(
        trigger_condition="军工板块当日涨幅>2% 或 突破 10.5 元",
        ref_price=10.0,
        target_price=20.0,
        stop_loss=8.0,
    )
    blocked = evaluate_trigger_candidate(
        mixed,
        {"price": 10.6, "change_pct": 1.0},
        volume_ratio=0,
    )
    assert blocked["action"] == "pending"
    assert blocked["lifecycle_status"] == "blocked"
    assert "市场/板块外部上下文" in blocked["reason"]


def test_external_market_condition_is_not_treated_as_stock_price(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        ref_price=36.9,
        target_price=100.0,
        stop_loss=30.0,
        trigger_condition="化工板块指数确认反弹",
        invalidate_condition="原油跌破85美元",
    )
    pending = evaluate_trigger_candidate(
        item,
        {"price": 37.08, "change_pct": 0.49},
        volume_ratio=0,
    )

    assert pending["action"] == "pending"
    assert "37.08 <= 85.00" not in pending["reason"]


def test_market_wide_volume_invalidation_is_not_treated_as_stock_volume(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        ref_price=5.0,
        target_price=5.6,
        stop_loss=4.82,
        invalidate_condition="跌破4.82元，或并购审核证据转弱，或市场再现系统性放量下杀",
    )
    pending = evaluate_trigger_candidate(
        item,
        {"price": 5.07, "change_pct": 1.0},
        volume_ratio=1.8,
    )

    assert pending["action"] == "pending"
    assert "量比 1.80x >=" not in pending["reason"]


def test_candidate_blocks_unmachineable_invalidation_and_unsatisfiable_prices(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    mixed_invalidation = _watch_item(
        invalidate_condition="现价跌破9元或公告取消",
    )
    mixed = evaluate_trigger_candidate(
        mixed_invalidation,
        {"price": 10.6, "change_pct": 2.0},
    )
    assert mixed["action"] == "pending"
    assert mixed["lifecycle_status"] == "blocked"
    assert "失效条件不可完整机器判定" in mixed["reason"]

    impossible_target = _watch_item(
        target_price=10.1,
        trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 10.0,
            "confirm_condition": "现价站上10元",
        },
    )
    impossible = evaluate_trigger_candidate(
        impossible_target,
        {"price": 9.9, "change_pct": 0.0},
    )
    assert impossible["action"] == "pending"
    assert impossible["lifecycle_status"] == "blocked"
    assert "目标价保护线" in impossible["reason"]

    ambiguous_invalidation = _watch_item(
        invalidate_condition="跌破9元且公告取消",
    )
    ambiguous = evaluate_trigger_candidate(
        ambiguous_invalidation,
        {"price": 10.6, "change_pct": 2.0},
    )
    assert ambiguous["lifecycle_status"] == "blocked"
    assert "复合条件" in ambiguous["reason"]

    for condition in ("跌破9元并公告取消", "跌破9元。公告取消", "跌破9元和被立案"):
        partially_parsed = evaluate_trigger_candidate(
            _watch_item(invalidate_condition=condition),
            {"price": 10.6, "change_pct": 2.0},
        )
        assert partially_parsed["lifecycle_status"] == "blocked"
        assert "失效条件" in partially_parsed["reason"]

    impossible_technical = _watch_item(
        target_price=10.0,
        stop_loss=10.0,
        trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "MACD金叉",
        },
    )
    technical = evaluate_trigger_candidate(
        impossible_technical,
        {"price": 9.9, "change_pct": 0.0},
        factor={"macd": 1.0, "macd_signal": 0.5},
    )
    assert technical["lifecycle_status"] == "blocked"
    assert "止损" in technical["reason"]

    impossible_technical_floor = evaluate_trigger_candidate(
        _watch_item(
            target_price=10.0,
            stop_loss=9.0,
            trigger_rule={
                "trigger_type": "technical",
                "all_of": ["MACD金叉", "现价站上12元"],
            },
        ),
        {"price": 9.9, "change_pct": 0.0},
        factor={"macd": 1.0, "macd_signal": 0.5, "macd_hist": 0.5},
    )
    assert impossible_technical_floor["lifecycle_status"] == "blocked"
    assert "最低必要执行价" in impossible_technical_floor["reason"]

    implicit_confirmation = evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "MACD金叉和现价站上12元",
        }),
        {"price": 10.0, "change_pct": 0.0},
        factor={"macd": 1.0, "macd_signal": 0.5, "macd_hist": 0.5},
    )
    assert implicit_confirmation["lifecycle_status"] == "blocked"
    assert "结构化 all_of/any_of" in implicit_confirmation["reason"]

    below_stop = evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "现价低于8元",
        }),
        {"price": 10.0, "change_pct": 0.0},
    )
    assert below_stop["lifecycle_status"] == "blocked"
    assert "不高于止损" in below_stop["reason"]

    above_chase = evaluate_trigger_candidate(
        _watch_item(
            target_price=20.0,
            trigger_rule={
                "trigger_type": "technical",
                "confirm_condition": "现价站上12元",
                "max_chase_pct": 5.0,
            },
        ),
        {"price": 10.0, "change_pct": 0.0},
    )
    assert above_chase["lifecycle_status"] == "blocked"
    assert "追价上限" in above_chase["reason"]

    negative_chase = evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 10.5,
            "confirm_condition": "现价站上10.5元",
            "max_chase_pct": -1,
        }),
        {"price": 10.6, "change_pct": 1.0},
    )
    assert negative_chase["lifecycle_status"] == "blocked"
    assert "max_chase_pct" in negative_chase["reason"]

    breakout_confirmation_above_chase = evaluate_trigger_candidate(
        _watch_item(
            target_price=20.0,
            trigger_rule={
                "trigger_type": "breakout",
                "breakout_price": 10.0,
                "all_of": ["MACD金叉", "现价站上12元"],
                "max_chase_pct": 5.0,
            },
        ),
        {"price": 10.1, "change_pct": 1.0},
        factor={"macd": 1.0, "macd_signal": 0.5, "macd_hist": 0.5},
    )
    assert breakout_confirmation_above_chase["lifecycle_status"] == "blocked"
    assert "追价上限" in breakout_confirmation_above_chase["reason"]

    for disabled_value in (False, 0, {}, "false"):
        disabled_pullback_confirmation = evaluate_trigger_candidate(
            _watch_item(trigger_rule={
                "trigger_type": "pullback",
                "price_min": 9.8,
                "price_max": 10.2,
                "confirm_required": disabled_value,
                "confirm_condition": "MACD金叉",
            }),
            {"price": 10.0, "change_pct": 0.0},
            factor={"macd": 1.0, "macd_signal": 0.5, "macd_hist": 0.5},
        )
        assert disabled_pullback_confirmation["lifecycle_status"] == "blocked"
        assert "不可关闭" in disabled_pullback_confirmation["reason"]

    for missing_field in ("ref_price", "target_price", "stop_loss"):
        unsafe = evaluate_trigger_candidate(
            _watch_item(**{missing_field: 0}),
            {"price": 10.6, "change_pct": 1.0},
        )
        assert unsafe["lifecycle_status"] == "blocked"
        assert "大于0" in unsafe["reason"]


def test_typed_confirmation_parsing_does_not_confuse_metrics_events_or_prices(app_module, monkeypatch):
    from app.services import trigger_monitor

    event_condition = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 10.0,
            "confirm_condition": "公告发布后现价站上10元",
        }),
        {"price": 10.5, "change_pct": 1.0},
    )
    assert event_condition["lifecycle_status"] == "blocked"
    assert "自动成交" in event_condition["reason"] or "复合条件" in event_condition["reason"]

    pct_condition = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "涨幅超过2%",
        }),
        {"price": 10.0, "change_pct": 1.0},
    )
    assert pct_condition["action"] == "pending"
    assert "涨幅 1.00%" in pct_condition["reason"]

    volume_condition = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "量比超过2",
        }),
        {"price": 10.0, "change_pct": 1.0},
        volume_ratio=1.2,
    )
    assert volume_condition["action"] == "pending"
    assert "量比 1.20x" in volume_condition["reason"]
    assert "2.00x" in volume_condition["reason"]

    low_volume_condition = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "量比低于1",
        }),
        {"price": 10.0, "change_pct": 1.0},
        volume_ratio=0.8,
    )
    assert low_volume_condition["action"] == "trigger"

    rsi_condition = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "RSI高于50",
        }),
        {"price": 10.0, "change_pct": 1.0},
        factor={"rsi_14": 55.0},
    )
    assert rsi_condition["action"] == "trigger"

    mixed_sequence = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "RSI高于50后现价站上10元",
        }),
        {"price": 10.5, "change_pct": 1.0},
        factor={"rsi_14": 55.0},
    )
    assert mixed_sequence["lifecycle_status"] == "blocked"

    not_below = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "technical",
            "confirm_condition": "现价不低于10元",
        }),
        {"price": 9.9, "change_pct": 0.0},
    )
    assert not_below["action"] == "pending"
    assert "9.90 < 10.00" in not_below["reason"]

    impossible_not_below = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(
            target_price=10.0,
            trigger_rule={
                "trigger_type": "technical",
                "confirm_condition": "现价不低于12元",
            },
        ),
        {"price": 9.9, "change_pct": 0.0},
    )
    assert impossible_not_below["lifecycle_status"] == "blocked"
    assert "目标价保护线" in impossible_not_below["reason"]

    impossible_any_of = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(
            target_price=14.0,
            stop_loss=9.0,
            trigger_rule={
                "trigger_type": "breakout",
                "breakout_price": 10.0,
                "any_of": ["现价站上12元", "现价低于8元"],
                "max_chase_pct": 5.0,
            },
        ),
        {"price": 10.0, "change_pct": 0.0},
    )
    assert impossible_any_of["lifecycle_status"] == "blocked"

    punctuation_mix = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 10.0,
            "confirm_condition": "现价站上10元、主力资金净流入",
        }),
        {"price": 10.5, "change_pct": 1.0},
    )
    assert punctuation_mix["lifecycle_status"] == "blocked"

    not_falling = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(invalidate_condition="跌幅超过5%"),
        {"price": 10.0, "change_pct": 0.0},
    )
    falling = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(invalidate_condition="跌幅超过5%"),
        {"price": 9.4, "change_pct": -6.0},
    )
    assert not_falling["action"] == "pending"
    assert falling["action"] == "archive"

    now = MINUTE_TEST_NOW
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 306 + index * 60, 10.1) for index in range(6)
    ]
    minute_floor = trigger_monitor.evaluate_trigger_candidate(
        _watch_item(
            target_price=20.0,
            trigger_rule={
                "trigger_type": "breakout",
                "breakout_price": 10.0,
                "confirm_condition": "连续5分钟站稳12元",
                "max_chase_pct": 20.0,
            },
        ),
        {"price": 10.1, "change_pct": 1.0},
    )
    assert minute_floor["action"] == "pending"
    assert "不破线 12.00" in minute_floor["reason"]


def test_api_buy_prompt_requires_machine_executable_trigger_rule(app_module):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from tracker.stock_recommender import SYSTEM_BUY

    assert '"trigger_rule"' in SYSTEM_BUY
    assert "不得加入市场广度" in SYSTEM_BUY
    assert "all_of/any_of" in SYSTEM_BUY

    from app.services.pipeline_service import _trigger_rule_from_rec

    rule = _trigger_rule_from_rec({
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "chase_anchor_price": 10.5,
        "all_of": ["现价站上10.5元", "MACD金叉"],
    })
    assert rule["chase_anchor_price"] == 10.5
    assert rule["all_of"] == ["现价站上10.5元", "MACD金叉"]


def test_auto_stop_loss_pending_sell_requires_confirmation(app_module, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "_is_near_market_close", lambda now=None: False)
    item = {
        "id": "pending_sell_auto_stop_loss_000001",
        "position_id": "pos_000001",
        "code": "000001",
        "name": "平安银行",
        "exit_price": 9.0,
        "exit_reason": "自动止损",
        "status": "pending",
        "trigger_kind": "auto_stop_loss",
        "auto_stop_loss": True,
        "stop_guard_hits": 0,
    }

    first = trigger_monitor.evaluate_pending_sell_candidate(
        item,
        {"price": 8.95, "change_pct": -3.0},
        volume_ratio=0,
    )
    assert first["action"] == "pending"
    assert first["pending_update"]["stop_guard_hits"] == 1
    assert first["notify_warning"] is True

    item.update(first["pending_update"])
    second = trigger_monitor.evaluate_pending_sell_candidate(
        item,
        {"price": 8.92, "change_pct": -3.4},
        volume_ratio=0,
    )
    assert second["action"] == "trigger"
    assert "连续 2/2 次" in second["reason"]


def test_auto_stop_loss_does_not_count_same_provider_quote_twice(app_module):
    from app.services import trigger_monitor

    item = {
        "id": "pending_sell_duplicate_quote",
        "code": "000001",
        "exit_price": 9.0,
        "status": "pending",
        "trigger_kind": "auto_stop_loss",
        "auto_stop_loss": True,
        "stop_guard_hits": 0,
    }
    quote = {
        "price": 8.95,
        "change_pct": -3.0,
        "ts": "2026-07-21 10:00:00",
    }
    first = trigger_monitor.evaluate_pending_sell_candidate(item, quote)
    item.update(first["pending_update"])
    second = trigger_monitor.evaluate_pending_sell_candidate(item, quote)

    assert first["pending_update"]["stop_guard_hits"] == 1
    assert second["action"] == "pending"
    assert second["pending_update"] == {}
    assert "上游报价时间" in second["reason"]


def test_pending_sell_executes_on_next_valid_quote(app_module):
    from app.services import trigger_monitor

    decision = trigger_monitor.evaluate_pending_sell_candidate(
        {"execute_on_next_quote": True, "trigger_condition": "下一有效行情立即退出"},
        {"price": 15.73, "change_pct": 2.28},
    )

    assert decision["action"] == "trigger"
    assert "15.73" in decision["reason"]

    false_string = trigger_monitor.evaluate_pending_sell_candidate(
        {"execute_on_next_quote": "false", "trigger_condition": "现价站上20元"},
        {"price": 15.73, "change_pct": 2.28},
    )
    assert false_string["action"] == "pending"

    from app.services.pipeline_service import _strict_bool

    assert _strict_bool(True) is True
    assert _strict_bool("true") is True
    assert _strict_bool("false") is False
    assert _strict_bool("0") is False


def test_pending_sell_normalizes_equivalent_price_phrase(app_module):
    from app.services import trigger_monitor

    hit = trigger_monitor.evaluate_pending_sell_candidate(
        {"trigger_condition": "现价达到或高于 16.80 元"},
        {"price": 16.82, "change_pct": 2.13},
    )
    miss = trigger_monitor.evaluate_pending_sell_candidate(
        {"trigger_condition": "现价达到或高于 16.80 元"},
        {"price": 16.79, "change_pct": 1.90},
    )

    assert hit["action"] == "trigger"
    assert miss["action"] == "pending"
    assert "不可安全自动判定" not in miss["reason"]


def test_unparseable_pending_sell_warns_once(app_module):
    from app.services import trigger_monitor

    item = {"trigger_condition": "仓位仍大于0则退出"}
    first = trigger_monitor.evaluate_pending_sell_candidate(item, {"price": 10.0})
    item.update(first["pending_update"])
    second = trigger_monitor.evaluate_pending_sell_candidate(item, {"price": 10.0})

    assert first["action"] == "pending"
    assert first["notify_warning"] is True
    assert second["notify_warning"] is False


def test_pending_sell_rejects_event_or_mixed_semantics(app_module):
    from app.services import trigger_monitor

    decision = trigger_monitor.evaluate_pending_sell_candidate(
        {
            "trigger_condition": "公告发布后现价跌破9元",
            "exit_price": 9.0,
            "max_active_days": 21,
        },
        {"price": 8.8, "change_pct": -3.0},
    )

    assert decision["action"] == "pending"
    assert "不可安全自动判定" in decision["reason"]


def test_indicator_and_change_conditions_respect_comparison_direction(app_module):
    from app.services import trigger_monitor

    def decision(condition, *, factor=None, change_pct=0.0):
        return trigger_monitor.evaluate_trigger_candidate(
            _watch_item(trigger_rule={
                "trigger_type": "technical",
                "confirm_condition": condition,
            }),
            {"price": 10.0, "change_pct": change_pct},
            factor=factor,
        )

    assert decision("RSI不高于30", factor={"rsi_14": 40})["action"] == "pending"
    assert decision("RSI不高于30", factor={"rsi_14": 25})["action"] == "trigger"
    assert decision(
        "MACD低于0.5",
        factor={"macd": 1.0, "macd_signal": 0.2, "macd_hist": 0.8},
    )["action"] == "pending"
    assert decision("涨幅低于2%", change_pct=1.0)["action"] == "trigger"
    assert decision("涨幅低于2%", change_pct=3.0)["action"] == "pending"
    assert decision("跌幅不超过5%", change_pct=-3.0)["action"] == "trigger"
    assert decision("跌幅不超过5%", change_pct=-6.0)["action"] == "pending"


def test_auto_stop_loss_can_trigger_on_strong_volume(app_module, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "_is_near_market_close", lambda now=None: False)
    item = {
        "id": "pending_sell_auto_stop_loss_000001",
        "position_id": "pos_000001",
        "code": "000001",
        "name": "平安银行",
        "exit_price": 9.0,
        "exit_reason": "自动止损",
        "status": "pending",
        "trigger_kind": "auto_stop_loss",
        "auto_stop_loss": True,
        "stop_guard_hits": 0,
    }

    decision = trigger_monitor.evaluate_pending_sell_candidate(
        item,
        {"price": 8.95, "change_pct": -3.0},
        volume_ratio=1.6,
    )

    assert decision["action"] == "trigger"
    assert "量比" in decision["reason"]


def test_auto_stop_loss_confirmation_does_not_span_monitor_gap(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = datetime(2026, 7, 21, 10, 0, 0)
    monkeypatch.setattr(trigger_monitor, "local_now", lambda: now)
    monkeypatch.setattr(trigger_monitor, "_is_near_market_close", lambda now=None: False)
    item = {
        "code": "000001",
        "exit_price": 9.0,
        "trigger_kind": "auto_stop_loss",
        "auto_stop_loss": True,
        "stop_guard_hits": 1,
        "stop_guard_last_check": "2026-07-21T09:50:00",
    }

    decision = trigger_monitor.evaluate_pending_sell_candidate(
        item, {"price": 8.95, "change_pct": -3.0}, volume_ratio=0,
    )
    assert decision["action"] == "pending"
    assert decision["pending_update"]["stop_guard_hits"] == 1


def test_fetch_candidate_quotes_falls_back_to_sina(app_module, monkeypatch):
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import utils.no_proxy_http as no_proxy_http

    class FakeResp:
        def __init__(self, text):
            self.text = text
            self.encoding = "gbk"

        def raise_for_status(self):
            return None

    class FakeSession:
        def get(self, url, **kwargs):
            if "qt.gtimg.cn" in url:
                raise RuntimeError("dns failed")
            assert "hq.sinajs.cn" in url
            return FakeResp(
                'var hq_str_sh603867="新化股份,36.380,37.330,37.720,'
                '38.680,36.150,37.710,37.720,9763783,366312497.000,'
                '0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
                '2026-06-08,14:30:00,00";'
            )

    monkeypatch.setattr(no_proxy_http, "no_proxy_session", lambda: FakeSession())
    monkeypatch.setattr(trigger_monitor, "_quote_freshness", lambda quote, now=None: (True, "test"))

    quotes = trigger_monitor.fetch_candidate_quotes(["603867"])

    assert quotes["603867"]["price"] == 37.72
    assert quotes["603867"]["quote_source"] == "sina"
    assert round(quotes["603867"]["change_pct"], 2) == 1.04


def test_notify_trigger_uses_db_multi_webhooks_and_stock_title(app_module, db, monkeypatch):
    from app.services.config_service import update_config
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import notifier.dingtalk as dingtalk

    update_config(
        db,
        "notification.dingtalk_webhook",
        "https://example.test/a\nhttps://example.test/b",
    )
    update_config(db, "notification.dingtalk_secret", "SEC_A\nSEC_B")

    sent = []

    def _fake_send(self, *, title, content, webhook, secret, target_idx):
        sent.append({
            "title": title,
            "content": content,
            "webhook": webhook,
            "secret": secret,
            "target_idx": target_idx,
        })
        return True

    monkeypatch.setattr(dingtalk.DingTalkNotifier, "_do_send", _fake_send)

    trigger_monitor._notify_trigger(
        db,
        "盘中待触发候选已执行",
        ["### 盘中待触发候选已执行", "- 实盘模拟买入：平安银行(000001)"],
        stock_names=["平安银行"],
    )

    assert len(sent) == 2
    assert {row["webhook"] for row in sent} == {
        "https://example.test/a",
        "https://example.test/b",
    }
    assert sent[0]["title"] == "盘中待触发候选已执行：平安银行"
    assert sent[1]["title"] == "盘中待触发候选已执行：平安银行"


def test_signal_title_contains_stock_prices_action_and_urgency(app_module):
    from app.services.trigger_monitor import _signal_title

    buy_title = _signal_title(
        scope="持仓追踪",
        action="买入",
        name="平安银行",
        code="000001",
        signal_price=10.6,
        target_price=14.0,
        urgency="medium",
    )
    sell_title = _signal_title(
        scope="持仓追踪",
        action="止损卖出",
        name="万科A",
        code="000002",
        signal_price=9.4,
        target_price=9.5,
        urgency="high",
    )

    assert buy_title == "【持仓追踪】【较急·买入】平安银行(000001) 买入价10.60 目标价14.00"
    assert sell_title == "【持仓追踪】【紧急·止损卖出】万科A(000002) 卖出价9.40 目标卖出价9.50"


def test_signal_lines_include_reference_position_target_and_quantity(app_module, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "local_now", lambda: datetime(2026, 6, 25, 10, 30, 0))
    lines = trigger_monitor._signal_lines(
        scope="模拟实盘",
        action="买入",
        name="平安银行",
        code="000001",
        signal_price=10.6,
        target_price=14.0,
        reference_price=10.0,
        position_target_price=15.0,
        quantity=900,
        urgency="high",
        reason="放量突破",
    )
    content = "\n".join(lines)

    assert "买入价：**10.60**" in content
    assert "目标价：**14.00**" in content
    assert "紧迫度：**紧急**" in content
    assert "原参考价：10.00" in content
    assert "持仓收益目标价：15.00" in content
    assert "数量：900 股" in content


def test_run_once_triggers_tracker_and_live_candidate(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.models.position import Position
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    item = _watch_item(evidence_level="S1", )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [item],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    notices = []

    class FakeNotifier:
        targets = [{"webhook": "https://example.test/only", "secret": ""}]
        has_targets = True

        def _do_send(self, *, title, content, **_kwargs):
            notices.append({"title": title, "content": content})
            return True

    notifier = FakeNotifier()
    monkeypatch.setattr(
        trigger_monitor, "_configured_notification_targets", lambda _db: notifier.targets,
    )
    monkeypatch.setattr(trigger_monitor, "_build_trigger_notifier", lambda _db: notifier)

    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(RecommendationOutcome).delete()
    db.query(Position).filter(Position.code == "000001").delete()
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    live_candidate = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=123)
    db.add(RecommendationOutcome(
        run_id=123,
        code="000001",
        name="平安银行",
        rec_type="buy",
        rec_date=date.today(),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id=item["id"],
        live_candidate_id=live_candidate.id,
    ))
    db.commit()
    monkeypatch.setattr(trigger_monitor, "_volume_ratio", lambda *_: 1.2)

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )

    assert result["tracker_triggered"] == 1
    assert result["live_triggered"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["watchlist"] == []
    assert data["open"][0]["code"] == "000001"
    assert data["open"][0]["entry_price"] == 10.6
    assert len(data["pending_sells"]) == 1
    assert data["pending_sells"][0]["trigger_kind"] == "auto_stop_loss"
    assert data["pending_sells"][0]["exit_price"] == 9.0
    assert data["pending_sells"][0]["position_id"] == data["open"][0]["id"]

    holding = db.query(LiveHolding).filter_by(code="000001").first()
    trade = db.query(LiveTrade).filter_by(code="000001").first()
    pos = db.query(Position).filter_by(code="000001", status="open").first()
    assert holding is not None
    assert holding.quantity >= 100
    assert trade is not None
    assert trade.source == "trigger_monitor"
    assert pos is not None
    assert pos.entry_price == 10.6
    assert pos.source_watchlist_item_id == item["id"]
    outcome = db.query(RecommendationOutcome).filter_by(code="000001").first()
    assert outcome.execution_status == "executed"
    assert outcome.position_id == pos.id
    assert outcome.execution_price == 10.6
    assert outcome.live_trade_id == trade.id
    assert outcome.live_execution_status == "executed"
    assert outcome.live_execution_price == 10.6
    assert {notice["title"] for notice in notices} == {
        "【持仓追踪】【较急·买入】平安银行(000001) 买入价10.60 目标价14.00",
        "【模拟实盘】【较急·买入】平安银行(000001) 买入价10.60 目标价14.00",
    }
    assert all("紧迫度：**较急**" in notice["content"] for notice in notices)


def test_monitor_preserves_preclose_quote_time_when_commit_crosses_close(
    app_module, db, tmp_path, monkeypatch,
):
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    quote_at = datetime.now().replace(hour=14, minute=59, second=59, microsecond=0)
    committed_at = quote_at + timedelta(seconds=2)
    item = _watch_item(
        id="watch_preclose_quote",
        added_date=quote_at.date().isoformat(),
        recommend_date=quote_at.date().isoformat(),
    )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [item], "pending_sells": [], "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "local_now", lambda: committed_at)
    monkeypatch.setattr(
        trigger_monitor,
        "fetch_candidate_quotes",
        lambda _codes: {
            "000001": {
                "price": 10.6,
                "change_pct": 2.0,
                "volume": 100000,
                "ts": quote_at.isoformat(sep=" ", timespec="seconds"),
                "quote_source": "test_upstream",
            },
        },
    )
    monkeypatch.setattr(trigger_monitor, "_configured_notification_targets", lambda _db: [])

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return committed_at if tz is None else committed_at.replace(tzinfo=tz)

    with patch.object(pt, "datetime", FixedDateTime):
        result = trigger_monitor.run_trigger_monitor_once(
            db,
            require_trading_hours=False,
        )

    assert result["tracker_triggered"] == 1
    saved = json.loads(positions_file.read_text(encoding="utf-8"))
    event = saved["execution_outbox"][0]
    assert event["signal_at"] == quote_at.isoformat(timespec="microseconds")
    assert event["quote_at"] == quote_at.isoformat(timespec="microseconds")
    assert event["committed_at"] == committed_at.isoformat(timespec="microseconds")
    assert event["committed_at"] != event["quote_at"]


def test_run_once_skips_non_trading_day_even_when_hours_forced(app_module, db, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "verified_trading_day", lambda day=None: (False, "test holiday"))
    monkeypatch.setattr(trigger_monitor, "next_trading_day_safe", lambda day=None: date(2026, 6, 15))

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )

    assert result["skipped"] is True
    assert "非交易日" in result["reason"]
    assert "2026-06-15" in result["reason"]
    assert result["checked"] == 0
    assert result["tracker_triggered"] == 0
    assert result["live_triggered"] == 0
    assert result["quote_count"] == 0


def test_run_once_fails_closed_when_calendar_is_unverified(app_module, db, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(
        trigger_monitor,
        "verified_trading_day",
        lambda day=None: (None, "calendar unavailable"),
    )
    result = trigger_monitor.run_trigger_monitor_once(db, require_trading_hours=False, quotes={})

    assert result["skipped"] is True
    assert result["calendar_verified"] is False
    assert "自动成交已关闭" in result["reason"]


def test_run_once_lock_prevents_overlapping_execution(app_module, db):
    from app.services import trigger_monitor

    assert trigger_monitor._run_lock.acquire(blocking=False)
    try:
        result = trigger_monitor.run_trigger_monitor_once(
            db, require_trading_hours=False, quotes={},
        )
    finally:
        trigger_monitor._run_lock.release()

    assert result["skipped"] is True
    assert result["busy"] is True
    assert "重复成交" in result["reason"]


def test_run_once_file_lock_prevents_cross_process_overlap(app_module, db, tmp_path, monkeypatch):
    from app.services import trigger_monitor
    from app.utils.file_lock import lock_file

    lock_path = tmp_path / "trigger-monitor.lock"
    monkeypatch.setattr(trigger_monitor, "_PROCESS_LOCK_FILE", str(lock_path))
    with lock_path.open("a+") as handle:
        lock_file(handle, blocking=False)
        result = trigger_monitor.run_trigger_monitor_once(
            db, require_trading_hours=False, quotes={},
        )

    assert result["skipped"] is True
    assert result["cross_process_busy"] is True


def test_run_once_marks_unexecutable_external_rule_blocked(
    app_module, db, tmp_path, monkeypatch,
):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    item = _watch_item(trigger_rule={
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "confirm_condition": "连续5分钟站稳10.50且市场广度稳定",
    })
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [item], "pending_sells": [], "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    candidate = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=456)
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )

    db.refresh(candidate)
    assert result["tracker_blocked"] == 1
    assert result["live_blocked"] == 0
    assert result["blocked"] == 1
    assert candidate.status == "blocked"
    assert "需人工确认" in candidate.lifecycle_reason
    saved = json.loads(positions_file.read_text(encoding="utf-8"))
    assert saved["watchlist"][0]["status"] == "blocked"


def test_run_once_blocks_invalid_legacy_live_candidate_without_quote(
    app_module, db, tmp_path, monkeypatch,
):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [], "pending_sells": [], "closed": [],
        "history_stats": {},
    }), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    candidate = LiveTriggerCandidate(
        account_id=1, tracker_item_id="legacy_no_rule", code="000777", name="旧候选",
        ref_price=10, target_price=12, stop_loss=9, position_size="3%",
        trigger_condition="站上10.50元后保持15分钟", invalidate_condition="跌破9元",
        trigger_rule_json=json.dumps({
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "现价站上10.50元",
        }), status="pending",
    )
    db.add(candidate)
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db, require_trading_hours=False, quotes={},
    )

    db.refresh(candidate)
    assert result["live_blocked"] == 1
    assert candidate.status == "blocked"
    assert "trigger_rule 缺少对应的分钟确认" in candidate.lifecycle_reason
    assert json.loads(candidate.last_eval_json)["quote_available"] is False


def test_upsert_live_candidate_blocks_rule_that_bypasses_pipeline_validation(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services.trigger_monitor import upsert_live_trigger_candidate

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    item = _watch_item(trigger_condition="突破10.50元且半导体涨幅>2%")

    candidate = upsert_live_trigger_candidate(db, item, run_id=99)
    db.commit()

    assert candidate.status == "blocked"
    assert "外部上下文" in candidate.lifecycle_reason


def test_missing_quote_preblock_updates_live_outcome_without_mutating_tracker(
    app_module, db, tmp_path, monkeypatch,
):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    tracker_item = _watch_item(id="tracker_stays_independent", code="000001")
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [tracker_item], "pending_sells": [], "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    db.query(RecommendationOutcome).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    candidate = LiveTriggerCandidate(
        account_id=1, tracker_item_id="legacy_outcome", code="000777", name="旧候选",
        ref_price=10, target_price=12, stop_loss=9, position_size="3%",
        trigger_condition="突破10.50元，保持15分钟不跌回10.50元",
        trigger_rule_json=json.dumps({
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "连续5分钟站稳10.50元",
        }),
        invalidate_condition="跌破9元", status="pending",
    )
    db.add(candidate)
    db.flush()
    db.add(RecommendationOutcome(
        run_id=99, code="000777", name="旧候选", rec_type="buy", rec_date=date.today(),
        execution_status="pending", candidate_status="accepted",
        live_candidate_id=candidate.id, live_execution_status="pending",
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db, require_trading_hours=False, quotes={},
    )

    outcome = db.query(RecommendationOutcome).filter_by(live_candidate_id=candidate.id).one()
    assert result["live_blocked"] == 1
    assert candidate.status == "blocked"
    assert outcome.live_execution_status == "blocked"
    assert json.loads(positions_file.read_text(encoding="utf-8"))["watchlist"][0]["status"] == "watching"
    assert db.query(LiveHolding).filter_by(code="000777").count() == 0
    assert db.query(LiveTrade).filter_by(code="000777").count() == 0


def test_missing_quote_preblock_rolls_back_candidate_and_outcome_on_failure(
    app_module, db, tmp_path, monkeypatch,
):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [], "pending_sells": [], "closed": [],
        "history_stats": {},
    }), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    db.query(RecommendationOutcome).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    candidate = LiveTriggerCandidate(
        account_id=1, tracker_item_id="rollback_candidate", code="000778", name="回滚候选",
        ref_price=10, target_price=12, stop_loss=9, position_size="3%",
        trigger_condition="突破10.50元且市场广度稳定", invalidate_condition="跌破9元",
        trigger_rule_json=json.dumps({
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "现价站上10.50元",
        }), status="pending",
    )
    db.add(candidate)
    db.flush()
    db.add(RecommendationOutcome(
        run_id=100, code="000778", name="回滚候选", rec_type="buy", rec_date=date.today(),
        execution_status="pending", candidate_status="accepted",
        live_candidate_id=candidate.id, live_execution_status="pending",
    ))
    db.commit()

    monkeypatch.setattr(
        trigger_monitor, "_mark_outcome_live_status",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("forced outcome failure")),
    )
    with pytest.raises(RuntimeError, match="forced outcome failure"):
        trigger_monitor.run_trigger_monitor_once(db, require_trading_hours=False, quotes={})
    db.rollback()
    db.expire_all()

    assert db.get(LiveTriggerCandidate, candidate.id).status == "pending"
    assert db.query(RecommendationOutcome).filter_by(live_candidate_id=candidate.id).one().live_execution_status == "pending"


def test_blocked_add_position_candidate_reserves_its_execution_slot(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    blocked = _watch_item(
        id="watch_add_blocked",
        status="blocked",
        lifecycle_status="blocked",
        is_add_position=True,
        target_position_id="pos_existing",
    )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [blocked], "pending_sells": [], "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))

    tracker = pt.PositionTracker()
    duplicate = tracker.add_to_watchlist(
        code="000001",
        name="平安银行",
        ref_price=10.0,
        reason="重复加仓候选",
        target_price=14.0,
        stop_loss=9.0,
        position_size="轻仓5%",
        holding_type="中线",
        is_add_position=True,
        target_position_id="pos_existing",
    )

    assert duplicate == {}
    assert len(tracker.get_watchlist()) == 1


def test_run_once_triggers_add_position_and_syncs_db(app_module, db, tmp_path, monkeypatch):
    from app.models.position import Position
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    open_pos = {
        "id": "pos_add_000001",
        "code": "000001",
        "name": "平安银行",
        "entry_price": 10.0,
        "entry_date": datetime.now().strftime("%Y-%m-%d"),
        "report_date": datetime.now().strftime("%Y-%m-%d"),
        "reason": "已有持仓",
        "news_title": "测试新闻",
        "target_price": 13.0,
        "stop_loss": 9.0,
        "position_size": "轻仓5%",
        "holding_type": "中线",
        "current_price": 10.2,
        "highest_price": 10.5,
        "unrealized_pnl": 2.0,
        "days_held": 1,
        "last_updated": datetime.now().strftime("%Y-%m-%d"),
        "status": "open",
        "add_position_notes": [],
    }
    add_item = _watch_item(
        id="watch_add_000001",
        is_add_position=True,
        target_position_id="pos_add_000001",
        position_size="轻仓5%",
        trigger_condition="突破 10.5 元",
        ref_price=10.0,
        target_price=13.0,
        stop_loss=9.0,
    )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [open_pos],
        "watchlist": [add_item],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)

    db.query(Position).filter(Position.id == "pos_add_000001").delete()
    db.add(Position(
        id="pos_add_000001",
        code="000001",
        name="平安银行",
        entry_price=10.0,
        entry_date=date.today(),
        report_date=date.today(),
        reason="已有持仓",
        target_price=13.0,
        stop_loss=9.0,
        position_size="轻仓5%",
        holding_type="中线",
        status="open",
        current_price=10.2,
        highest_price=10.5,
        unrealized_pnl=2.0,
        days_held=1,
        last_updated=date.today(),
        sector="银行",
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )

    assert result["tracker_triggered"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["open"][0]["position_size"] == "累计8%"
    assert round(data["open"][0]["entry_price"], 4) == 10.225
    assert round(data["open"][0]["unrealized_pnl"], 4) == round((10.6 - 10.225) / 10.225 * 100, 4)
    assert data["open"][0]["add_position_notes"][0]["action"] == "add"

    row = db.query(Position).filter_by(id="pos_add_000001").first()
    assert row.position_size == "累计8%"
    assert round(row.entry_price, 4) == 10.225
    notes = json.loads(row.add_position_notes)
    assert notes[0]["action"] == "add"
    assert round(notes[0]["new_entry_price"], 4) == 10.225


def test_run_once_archives_invalid_candidate_without_live_trade(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveQuoteSample, LiveTrade, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    item = _watch_item(evidence_level="S1", )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [item],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)

    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveQuoteSample).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(RecommendationOutcome).delete()
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    live_candidate = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=123)
    db.add(RecommendationOutcome(
        run_id=123,
        code="000001",
        name="平安银行",
        rec_type="buy",
        rec_date=date.today(),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id=item["id"],
        live_candidate_id=live_candidate.id,
        pnl_1d=1.23,
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {
            "price": 8.8,
            "change_pct": -5.0,
            "volume": 100000,
            "quote_source": "tencent",
        }},
    )

    assert result["archived"] == 2
    assert result["quote_sources"] == {"000001": "tencent"}
    sample = db.query(LiveQuoteSample).filter_by(code="000001").one()
    assert sample.source == "tencent"
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["watchlist"] == []
    assert data["watchlist_archive"][0]["code"] == "000001"
    assert db.query(LiveTrade).count() == 0
    live_candidate = db.query(LiveTriggerCandidate).filter_by(code="000001").first()
    assert live_candidate.status == "archived"
    assert "止损" in live_candidate.archive_reason
    outcome = db.query(RecommendationOutcome).filter_by(code="000001").first()
    assert outcome.execution_status == "skipped"
    assert outcome.candidate_status == "skipped_archived"
    assert outcome.pnl_1d is None
    assert "止损" in outcome.skip_reason
    assert outcome.live_execution_status == "skipped"


def test_run_once_refreshes_tracker_watchlist_and_pending_sell_prices(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    watch_item = _watch_item(trigger_condition="突破 10.5 元")
    pending_sell = {
        "id": "pending_sell_000002_test",
        "position_id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "exit_price": 9.5,
        "exit_reason": "测试待卖",
        "urgency": "medium",
        "status": "pending",
        "added_date": datetime.now().strftime("%Y-%m-%d"),
    }
    open_pos = {
        "id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "entry_price": 9.0,
        "current_price": 9.1,
    }
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [open_pos],
        "watchlist": [watch_item],
        "pending_sells": [pending_sell],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    db.query(LiveTriggerCandidate).delete()
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={
            "000001": {"price": 10.1, "change_pct": 1.0, "volume": 100000},
            "000002": {"price": 9.2, "change_pct": -0.5, "volume": 100000},
        },
    )

    assert result["checked"] == 1
    assert result["pending_sell_checked"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["watchlist"][0]["current_price"] == 10.1
    assert data["watchlist"][0]["last_trigger_price"] == 10.1
    assert data["pending_sells"][0]["current_price"] == 9.2
    assert data["pending_sells"][0]["last_trigger_price"] == 9.2


def test_pending_sell_triggers_tracker_close_and_db_sync(app_module, db, tmp_path, monkeypatch):
    from app.models.position import Position
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    pending_sell = {
        "id": "pending_sell_000002_test",
        "position_id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "exit_price": 9.5,
        "exit_reason": "止损破位",
        "urgency": "high",
        "status": "pending",
        "added_date": datetime.now().strftime("%Y-%m-%d"),
        "trigger_condition": "现价低于或跌破 9.5 元",
    }
    open_pos = {
        "id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "entry_price": 10.0,
        "entry_date": datetime.now().strftime("%Y-%m-%d"),
        "report_date": datetime.now().strftime("%Y-%m-%d"),
        "reason": "测试持仓",
        "news_title": "测试新闻",
        "target_price": 12.0,
        "stop_loss": 9.0,
        "position_size": "轻仓5%",
        "holding_type": "中线",
        "current_price": 9.6,
        "highest_price": 10.5,
        "unrealized_pnl": -4.0,
        "days_held": 1,
        "last_updated": datetime.now().strftime("%Y-%m-%d"),
        "status": "open",
    }
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [open_pos],
        "watchlist": [],
        "pending_sells": [pending_sell],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)

    db.query(Position).filter(Position.id == "pos_000002_test").delete()
    db.add(Position(
        id="pos_000002_test",
        code="000002",
        name="万科A",
        entry_price=10.0,
        entry_date=date.today(),
        report_date=date.today(),
        reason="测试持仓",
        news_title="测试新闻",
        target_price=12.0,
        stop_loss=9.0,
        position_size="轻仓5%",
        holding_type="中线",
        status="open",
        current_price=9.6,
        highest_price=10.5,
        unrealized_pnl=-4.0,
        days_held=1,
        last_updated=date.today(),
        sector="地产",
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000002": {"price": 9.4, "change_pct": -2.0, "volume": 100000}},
    )

    assert result["pending_sell_checked"] == 1
    assert result["pending_sell_triggered"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["pending_sells"] == []
    assert data["open"] == []
    assert data["closed"][0]["code"] == "000002"
    assert data["closed"][0]["exit_price"] == 9.4

    row = db.query(Position).filter(Position.id == "pos_000002_test").first()
    assert row.status == "closed"
    assert row.exit_price == 9.4
    assert row.realized_pnl == -6.0


def test_watchlist_id_uses_run_id_to_avoid_same_day_reuse(app_module, tmp_path, monkeypatch):
    from app.repositories import position_repo
    from app.utils.legacy_bridge import init_legacy_path

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt
    from tracker.position_tracker import PositionTracker

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))

    tracker = PositionTracker()
    first = tracker.add_to_watchlist(
        code="000001", name="平安银行", ref_price=10,
        reason="测试", target_price=12, stop_loss=9,
        position_size="轻仓5%", holding_type="中线", run_id=11,
    )
    tracker.archive_watchlist_item(first["id"], "测试归档", price=10.1)
    second = tracker.add_to_watchlist(
        code="000001", name="平安银行", ref_price=10.2,
        reason="再次推荐", target_price=12, stop_loss=9,
        position_size="轻仓5%", holding_type="中线", run_id=12,
    )

    assert first["id"] != second["id"]
    assert first["id"].endswith("_run11")
    assert second["id"].endswith("_run12")


def test_reduce_position_preserves_fractional_tail_and_zero_closes(
    app_module, tmp_path, monkeypatch
):
    from app.utils.legacy_bridge import init_legacy_path

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [{
            "id": "pos_fractional_tail",
            "code": "000001",
            "name": "平安银行",
            "entry_price": 10.0,
            "entry_date": "2026-06-01",
            "position_size": "轻仓5%",
            "current_price": 11.0,
            "status": "open",
            "add_position_notes": [],
        }],
        "watchlist": [],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt
    from tracker.position_tracker import PositionTracker

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    tracker = PositionTracker()

    immediate = tracker.add_to_pending_sells(
        position_id="pos_fractional_tail",
        code="000001",
        name="平安银行",
        exit_price=11.0,
        exit_reason="退出尾仓",
        trigger_condition="若仓位仍大于0，按最新snapshot退出",
    )
    assert immediate["execute_on_next_quote"] is True

    note = tracker.apply_reduce_position(
        "pos_fractional_tail",
        reason="保留趋势尾仓",
        reduce_to="0.5%",
        ref_price=11.0,
    )
    assert note["new_position_pct"] == 0.5
    assert tracker.get_open_positions()[0]["position_size"] == "剩余0.5%"

    ranged = tracker.apply_reduce_position(
        "pos_fractional_tail",
        reason="保守保留尾仓",
        reduce_to="剩余0%-0.5%观察仓",
        ref_price=10.9,
    )
    assert ranged["execution_status"] == "noop"
    assert ranged["reduced_position_pct"] == 0
    assert tracker.get_open_positions()[0]["position_size"] == "剩余0.5%"
    assert len(tracker.get_open_positions()[0]["add_position_notes"]) == 1

    above_current = tracker.apply_reduce_position(
        "pos_fractional_tail",
        reason="目标仓位高于当前仓位",
        reduce_to="剩余1%",
        ref_price=10.9,
    )
    assert above_current["execution_status"] == "noop"
    assert tracker.get_open_positions()[0]["position_size"] == "剩余0.5%"

    closed = tracker.apply_reduce_position(
        "pos_fractional_tail",
        reason="尾仓退出",
        reduce_to="剩余0%",
        ref_price=10.8,
    )
    assert closed["status"] == "closed"
    assert tracker.get_open_positions() == []
    assert tracker.get_closed_positions()[0]["exit_price"] == 10.8


def test_ambiguous_reduce_instruction_does_not_trade(tmp_path, monkeypatch, app_module):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt
    from tracker.position_tracker import PositionTracker

    positions_file = tmp_path / "positions.json"
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    tracker = PositionTracker()
    pos = tracker.open_position(
        code="000009", name="歧义减仓", entry_price=10, reason="测试",
        target_price=12, stop_loss=9, position_size="5%", holding_type="短线",
    )

    result = tracker.apply_reduce_position(
        pos["id"], reason="歧义", reduce_to="清尾或剩余1%", ref_price=10.5,
    )

    assert result["execution_status"] == "invalid"
    assert tracker.get_open_positions()[0]["position_size"] == "5%"
    assert tracker.get_open_positions()[0].get("add_position_notes", []) == []


def test_live_trigger_candidates_expose_reference_and_current_price(client, db, auth_headers):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.models.snapshot import StockSnapshot
    from app.utils.trading_dates import latest_trading_day_on_or_before

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(StockSnapshot).filter(StockSnapshot.code == "000003").delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.add(LiveTriggerCandidate(
        account_id=1,
        run_id=123,
        tracker_item_id="watch_000003_test",
        code="000003",
        name="测试银行",
        ref_price=10.0,
        target_price=12.0,
        stop_loss=9.0,
        position_size="轻仓5%",
        status="pending",
    ))
    db.add(StockSnapshot(
        date=latest_trading_day_on_or_before(date.today()),
        code="000003",
        name="测试银行",
        price=10.35,
        change_pct=1.2,
    ))
    db.commit()

    resp = client.get("/api/live-trading/trigger-candidates?status=all", headers=auth_headers)
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert row["ref_price"] == 10.0
    assert row["reference_price"] == 10.0
    assert row["current_price"] == 10.35
    assert row["current_price_source"] == "stock_snapshot"


def test_upsert_live_trigger_candidate_persists_rule_and_lifecycle(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services import trigger_monitor

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.commit()

    item = _watch_item(evidence_level="S1",
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 10.0,
            "price_max": 10.5,
            "confirm_required": True,
            "confirm_condition": "MACD 金叉",
        },
        lifecycle_status="watching",
        lifecycle_reason="等待回踩确认",
    )
    row = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=321)
    db.commit()

    saved = db.query(LiveTriggerCandidate).filter_by(id=row.id).first()
    assert saved is not None
    assert saved.lifecycle_status == "watching"
    assert saved.lifecycle_reason == "等待回踩确认"
    rule = json.loads(saved.trigger_rule_json)
    assert rule["trigger_type"] == "pullback"
    assert rule["confirm_condition"] == "MACD 金叉"


def test_candidate_lifecycle_review_archive_closes_outcome(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews

    class FakeTracker:
        def __init__(self):
            self.items = [_watch_item()]
            self.archived = []

        def get_watchlist(self):
            return list(self.items)

        def archive_watchlist_item(self, item_id, reason, *, price=0.0):
            item = next((x for x in self.items if x["id"] == item_id), None)
            if not item:
                return None
            self.items = [x for x in self.items if x["id"] != item_id]
            item["status"] = "archived"
            item["archive_reason"] = reason
            self.archived.append(item)
            return item

        def update_watchlist_item(self, item_id, **fields):
            return None

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(RecommendationOutcome).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    live = LiveTriggerCandidate(
        account_id=1,
        run_id=100,
        tracker_item_id="watch_000001_test",
        code="000001",
        name="平安银行",
        status="pending",
    )
    db.add(live)
    db.flush()
    db.add(RecommendationOutcome(
        run_id=100,
        code="000001",
        name="平安银行",
        rec_type="buy",
        rec_date=date.today(),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id="watch_000001_test",
        live_candidate_id=live.id,
    ))
    db.commit()

    tracker = FakeTracker()
    updated = _apply_candidate_lifecycle_reviews(
        db,
        tracker,
        {"candidate_reviews": [{
            "watchlist_item_id": "watch_000001_test",
            "review_action": "archive",
            "reason": "催化证伪",
        }]},
        run_id=100,
    )
    db.commit()

    assert updated == 1
    assert tracker.archived[0]["archive_reason"] == "催化证伪"
    live = db.query(LiveTriggerCandidate).filter_by(code="000001").first()
    assert live.status == "archived"
    assert live.lifecycle_status == "archived"
    outcome = db.query(RecommendationOutcome).filter_by(code="000001").first()
    assert outcome.execution_status == "skipped"
    assert outcome.candidate_status == "skipped_archived"


def test_candidate_lifecycle_review_downgrade_syncs_live_candidate(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews

    class FakeTracker:
        def __init__(self):
            self.items = [_watch_item(evidence_level="S1", )]

        def get_watchlist(self):
            return self.items

        def archive_watchlist_item(self, item_id, reason, *, price=0.0):
            return None

        def update_watchlist_item(self, item_id, **fields):
            item = next((x for x in self.items if x["id"] == item_id), None)
            if not item:
                return None
            for k, v in fields.items():
                if v not in (None, "", {}, []):
                    item[k] = v
            return item

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.commit()

    tracker = FakeTracker()
    updated = _apply_candidate_lifecycle_reviews(
        db,
        tracker,
        {"watchlist_reviews": [{
            "code": "000001",
            "review_action": "downgrade",
            "reason": "板块强度下降，保留但降低优先级",
            "trigger_rule": {
                "trigger_type": "breakout",
                "breakout_price": 10.8,
                "confirm_condition": "连续5分钟站稳10.80",
            },
        }]},
        run_id=101,
    )
    db.commit()

    assert updated == 1
    assert tracker.items[0]["lifecycle_status"] == "downgraded"
    assert tracker.items[0]["status"] == "watching"
    assert "10.80" in tracker.items[0]["trigger_condition"]
    row = db.query(LiveTriggerCandidate).filter_by(code="000001").first()
    assert row is not None
    assert row.lifecycle_status == "downgraded"
    assert "降低优先级" in row.lifecycle_reason
    assert json.loads(row.trigger_rule_json)["breakout_price"] == 10.8

    blocked = _apply_candidate_lifecycle_reviews(
        db,
        tracker,
        {"candidate_reviews": [{
            "watchlist_item_id": "watch_000001_test",
            "review_action": "keep",
            "stop_loss": 9.2,
        }]},
        run_id=101,
    )
    db.commit()

    assert blocked == 1
    assert tracker.items[0]["status"] == "blocked"
    assert tracker.items[0]["lifecycle_status"] == "blocked"
    assert "完整 trigger_rule" in tracker.items[0]["lifecycle_reason"]
    blocked_row = db.query(LiveTriggerCandidate).filter_by(code="000001").one()
    assert blocked_row.status == "blocked"

    recovery_payload = {"candidate_reviews": [{
        "watchlist_item_id": "watch_000001_test",
        "review_action": "keep",
        "reason": "规则已修正",
        "target_price": 14.0,
        "stop_loss": 9.0,
        "trigger_rule": {
            "trigger_type": "breakout",
            "breakout_price": 10.8,
            "confirm_condition": "连续5分钟站稳10.80",
        },
    }]}
    tracker.items.append(_watch_item(evidence_level="S1", id="watch_000001_sibling", status="watching"))
    conflict = _apply_candidate_lifecycle_reviews(
        db,
        tracker,
        recovery_payload,
        run_id=101,
    )
    db.commit()

    assert conflict == 1
    assert tracker.items[0]["status"] == "blocked"
    assert "已有活跃候选" in tracker.items[0]["lifecycle_reason"]

    tracker.items.pop()
    recovered = _apply_candidate_lifecycle_reviews(
        db,
        tracker,
        recovery_payload,
        run_id=101,
    )
    db.commit()

    assert recovered == 1
    assert tracker.items[0]["status"] == "watching"
    assert db.query(LiveTriggerCandidate).filter_by(code="000001").count() == 1
    assert db.query(LiveTriggerCandidate).filter_by(code="000001").one().status == "pending"


def test_tracker_mutations_reload_under_shared_lock(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    first = pt.PositionTracker()
    stale_second = pt.PositionTracker()

    first.add_to_watchlist(
        code="000101", name="甲", ref_price=10, reason="测试",
        target_price=12, stop_loss=9, position_size="5%", holding_type="短线",
    )
    stale_second.add_to_watchlist(
        code="000102", name="乙", ref_price=20, reason="测试",
        target_price=24, stop_loss=18, position_size="5%", holding_type="短线",
    )

    saved = json.loads(positions_file.read_text(encoding="utf-8"))
    assert {row["code"] for row in saved["watchlist"]} == {"000101", "000102"}


def test_blocked_tracker_candidate_stays_blocked_in_live_pool(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount
    from app.services.trigger_monitor import upsert_live_trigger_candidate
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    tracker = pt.PositionTracker()
    item = tracker.add_to_watchlist(
        code="000103", name="阻塞股", ref_price=10, reason="规则待补",
        target_price=12, stop_loss=9, position_size="5%", holding_type="短线",
        lifecycle_status="blocked", lifecycle_reason="缺少机器确认条件",
    )
    assert item["status"] == "blocked"

    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    candidate = upsert_live_trigger_candidate(db, item, run_id=1)
    db.commit()

    assert candidate.status == "blocked"
    assert candidate.lifecycle_status == "blocked"


def test_condition_parser_preserves_negative_threshold_and_explicit_rsi_semantics(app_module):
    from app.services.trigger_monitor import _condition_hit

    factor = {
        "macd": -0.2, "macd_signal": -0.1, "macd_hist": -0.2,
        "kdj_k": 20.0, "kdj_d": 25.0, "kdj_j": 10.0, "rsi_14": 25.0,
    }
    hit, reason, parsed = _condition_hit(
        "MACD低于-0.1", {"price": 10}, volume_ratio=1, factor=factor, mode="trigger",
    )
    assert (hit, parsed) == (True, True)
    assert "-0.10" in reason

    assert _condition_hit(
        "RSI超卖", {"price": 10}, volume_ratio=1, factor=factor, mode="trigger",
    )[0] is True
    factor["rsi_14"] = 55.0
    assert _condition_hit(
        "RSI超卖", {"price": 10}, volume_ratio=1, factor=factor, mode="trigger",
    )[0] is False
    assert _condition_hit(
        "RSI转好", {"price": 10}, volume_ratio=1, factor=factor, mode="trigger",
    )[2] is False

    assert _condition_hit(
        "涨幅低于-2%", {"price": 10, "change_pct": 1},
        volume_ratio=1, factor=factor, mode="trigger",
    )[:3:2] == (False, True)
    assert _condition_hit(
        "涨幅低于-2%", {"price": 10, "change_pct": -3},
        volume_ratio=1, factor=factor, mode="trigger",
    )[:3:2] == (True, True)
    assert _condition_hit(
        "跌幅超过-2%", {"price": 10, "change_pct": -3},
        volume_ratio=1, factor=factor, mode="trigger",
    )[2] is False


def test_technical_factor_missing_field_never_becomes_zero(app_module):
    from app.services.trigger_monitor import _condition_hit

    hit, reason, parsed = _condition_hit(
        "RSI不高于30", {"price": 10}, volume_ratio=1,
        factor={"rsi_14": None}, mode="trigger",
    )
    assert (hit, parsed) == (False, True)
    assert "字段缺失" in reason


def test_latest_factor_rejects_stale_technical_snapshot(app_module, db, monkeypatch):
    from app.models.factor import StockFactor
    from app.services import trigger_monitor

    db.query(StockFactor).filter(StockFactor.code == "000108").delete()
    db.add(StockFactor(
        date=date(2026, 7, 17), technical_as_of=date(2026, 7, 17),
        code="000108", name="陈旧因子", rsi_14=25.0,
    ))
    db.commit()
    monkeypatch.setattr(trigger_monitor, "local_today", lambda: date(2026, 7, 21))
    monkeypatch.setattr(
        trigger_monitor, "latest_trading_day_on_or_before", lambda day=None: date(2026, 7, 21),
    )
    monkeypatch.setattr(trigger_monitor, "trading_days_between_safe", lambda start, end=None: 2)

    assert trigger_monitor._latest_factor(db, "000108") is None


def test_trigger_rule_rejects_simultaneous_all_of_and_any_of(app_module):
    from app.services.trigger_monitor import candidate_automation_issue

    item = _watch_item(trigger_rule={
        "trigger_type": "technical",
        "all_of": ["RSI不高于30"],
        "any_of": ["MACD金叉"],
    })
    assert "不能同时存在" in candidate_automation_issue(item, item["trigger_rule"])


def test_trigger_rule_rejects_malformed_structured_condition_arrays(app_module):
    from app.services.trigger_monitor import candidate_automation_issue, evaluate_trigger_candidate

    item = _watch_item(trigger_rule={
        "trigger_type": "technical",
        "all_of": "现价站上10.5元",
    })
    issue = candidate_automation_issue(item, item["trigger_rule"])
    decision = evaluate_trigger_candidate(
        item, {"price": 10.8, "change_pct": 2.0}, volume_ratio=1.5,
    )

    assert "非空字符串数组" in issue
    assert decision["action"] == "pending"
    assert decision["lifecycle_status"] == "blocked"

    empty = _watch_item(trigger_rule={
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "min_volume_ratio": 1.2,
        "all_of": [],
    })
    empty_decision = evaluate_trigger_candidate(
        empty, {"price": 10.8, "change_pct": 2.0}, volume_ratio=1.5,
    )
    assert empty_decision["action"] == "pending"
    assert empty_decision["lifecycle_status"] == "blocked"
    assert "非空字符串数组" in empty_decision["reason"]


def test_string_false_is_not_treated_as_add_position(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    item = pt.PositionTracker().add_to_watchlist(
        code="000104", name="普通候选", ref_price=10, reason="测试",
        target_price=12, stop_loss=9, position_size="5%", holding_type="短线",
        is_add_position="false",
    )
    assert item["is_add_position"] is False
    from app.services.pipeline_service import _strict_bool
    assert _strict_bool("false") is False


def test_tracker_add_does_not_create_first_live_position(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    today = datetime.now().strftime("%Y-%m-%d")
    open_pos = {
        "id": "tracker_only_position", "code": "000105", "name": "独立账户股",
        "entry_price": 10.0, "entry_date": today, "report_date": today,
        "reason": "tracker 已持有", "target_price": 13.0, "stop_loss": 9.0,
        "position_size": "2%", "holding_type": "短线", "current_price": 10.0,
        "highest_price": 10.0, "unrealized_pnl": 0.0, "days_held": 0,
        "last_updated": today, "status": "open", "add_position_notes": [],
    }
    add_item = _watch_item(evidence_level="S1",
        id="watch_tracker_add_only", code="000105", name="独立账户股",
        is_add_position=True, target_position_id="tracker_only_position",
        ref_price=10.0, target_price=13.0, stop_loss=9.0, position_size="2%",
    )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [open_pos], "watchlist": [add_item], "pending_sells": [],
        "closed": [], "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    candidate = trigger_monitor.upsert_live_trigger_candidate(db, add_item, run_id=1)
    db.commit()
    monkeypatch.setattr(trigger_monitor, "_volume_ratio", lambda *_: 1.2)

    result = trigger_monitor.run_trigger_monitor_once(
        db, require_trading_hours=False,
        quotes={"000105": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )
    db.refresh(candidate)

    assert result["tracker_triggered"] == 1
    assert result["live_triggered"] == 0
    assert candidate.status == "blocked"
    assert "实盘账户没有该股持仓" in candidate.lifecycle_reason
    assert db.query(LiveHolding).filter(LiveHolding.code == "000105").count() == 0


def test_live_add_semantics_survive_tracker_candidate_loss(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [], "pending_sells": [], "closed": [],
        "history_stats": {},
    }), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    item = _watch_item(evidence_level="S1",
        id="lost_tracker_add", code="000109", name="加仓恢复测试",
        is_add_position=True, target_position_id="missing_tracker_position",
    )
    candidate = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=1)
    db.commit()
    monkeypatch.setattr(trigger_monitor, "_volume_ratio", lambda *_: 1.2)

    assert candidate.is_add_position is True
    result = trigger_monitor.run_trigger_monitor_once(
        db, require_trading_hours=False,
        quotes={"000109": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )
    db.refresh(candidate)

    assert result["live_triggered"] == 0
    assert candidate.status == "blocked"
    assert "实盘账户没有该股持仓" in candidate.lifecycle_reason
    assert db.query(LiveTrade).filter(LiveTrade.code == "000109").count() == 0


def test_unknown_legacy_live_position_semantics_fail_closed(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveTrade, LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [], "pending_sells": [], "closed": [],
        "history_stats": {},
    }), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveTrade).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    candidate = LiveTriggerCandidate(evidence_level="S1", execution_constraints_version=1, execution_constraints_json=json.dumps({"id": "fixture-context"}),
        account_id=1, tracker_item_id="legacy_missing_item", code="000115",
        name="旧候选", ref_price=10, target_price=12, stop_loss=9,
        position_size="3%", is_add_position=False, position_semantics_known=False,
        trigger_condition="突破10.5元",
        trigger_rule_json=json.dumps({
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "现价站上10.5元",
        }),
        invalidate_condition="跌破9元", status="pending",
    )
    db.add(candidate)
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db, require_trading_hours=False,
        quotes={"000115": {"price": 10.8, "change_pct": 2.0, "volume": 100000}},
    )
    db.refresh(candidate)

    assert result["live_triggered"] == 0
    assert candidate.status == "blocked"
    assert "无法确认首仓/加仓语义" in candidate.lifecycle_reason
    assert db.query(LiveTrade).filter(LiveTrade.code == "000115").count() == 0


def test_invalid_position_size_never_becomes_default_trade(app_module, tmp_path, monkeypatch):
    from app.services.trigger_monitor import evaluate_trigger_candidate
    from app.utils.legacy_bridge import init_legacy_path

    invalid = _watch_item(position_size="-5%")
    decision = evaluate_trigger_candidate(
        invalid, {"price": 10.8, "change_pct": 2.0}, volume_ratio=1.5,
    )
    assert decision["action"] == "pending"
    assert decision["lifecycle_status"] == "blocked"
    assert "仓位必须" in decision["reason"]

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    tracker = pt.PositionTracker()
    item = tracker.add_to_watchlist(
        code="000116", name="非法仓位", ref_price=10, reason="测试",
        target_price=12, stop_loss=9, position_size="0%", holding_type="短线",
        trigger_rule={
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "现价站上10.5元",
        },
        invalidate_condition="跌破9元",
    )
    assert item["status"] == "blocked"
    assert item["position_size"] == ""
    assert tracker.trigger_watchlist_item(item["id"], 10.8, "不应执行") is None


def test_tracker_execution_outbox_is_synced_after_relational_commit(
    app_module, db, tmp_path, monkeypatch,
):
    from app.models.position import Position
    from app.models.live_trading import LiveNotificationOutbox
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    item = _watch_item(id="watch_outbox", code="000106", name="补偿测试")
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [item], "pending_sells": [], "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    tracker = pt.PositionTracker()
    db.query(LiveNotificationOutbox).delete()
    monkeypatch.setattr(
        trigger_monitor,
        "_configured_notification_targets",
        lambda _db: [{"webhook": "https://example.test/recovery", "secret": ""}],
    )
    real_replace = pt.os.replace
    replace_calls = []
    monkeypatch.setattr(
        pt.os,
        "replace",
        lambda source, target: (replace_calls.append((source, target)), real_replace(source, target))[1],
    )
    observed_at = datetime.now().replace(hour=14, minute=59, second=59, microsecond=900000)
    result = tracker.trigger_watchlist_item(
        item["id"], 10.6, "突破确认",
        signal_at=observed_at, quote_at=observed_at,
    )
    assert result["_execution_event_id"]
    assert result["entry_at"]
    assert tracker.get_watchlist() == []
    terminal = next(row for row in tracker.get_watchlist_archive() if row["id"] == item["id"])
    assert terminal["lifecycle_status"] == "triggered"
    assert terminal["triggered_at"] == observed_at.isoformat(timespec="microseconds")
    assert terminal["committed_at"] == result["entry_at"]
    # One validated atomic replacement maintains last-good, then one updates
    # the primary state file.
    assert len(replace_calls) == 2
    pending_events = tracker.get_pending_execution_events()
    assert pending_events[0]["notification_payload"]["code"] == "000106"
    assert pending_events[0]["signal_at"] == observed_at.isoformat(timespec="microseconds")
    assert pending_events[0]["quote_at"] == observed_at.isoformat(timespec="microseconds")
    assert pending_events[0]["committed_at"] == pending_events[0]["executed_at"]
    assert pending_events[0]["result"]["item"]["id"] == item["id"]

    tracker.apply_add_position(
        result["id"], reason="outbox 提交前继续加仓", size="2%", ref_price=12.0,
    )
    current = next(p for p in tracker.get_open_positions() if p["id"] == result["id"])

    synced = trigger_monitor._reconcile_tracker_execution_outbox(db, tracker)
    assert synced == 1
    row = db.query(Position).filter(Position.code == "000106", Position.status == "open").one()
    assert row.entry_price == pytest.approx(current["entry_price"])
    assert row.position_size == current["position_size"]
    assert tracker.get_pending_execution_events() == []
    notice = db.query(LiveNotificationOutbox).one()
    assert notice.event_key == trigger_monitor._notification_event_key(result["_execution_event_id"])
    assert "补偿测试" in notice.title


def test_incomplete_outbox_event_stays_pending(app_module, db):
    from app.services import trigger_monitor

    class BrokenTracker:
        marked = []

        def get_pending_execution_events(self):
            return [{"id": "watchlist:broken", "kind": "watchlist", "status": "pending"}]

        def mark_execution_events_synced(self, event_ids):
            self.marked.extend(event_ids)

    tracker = BrokenTracker()
    assert trigger_monitor._reconcile_tracker_execution_outbox(db, tracker) == 0
    assert tracker.marked == []


def test_same_day_reopen_and_repeated_reductions_keep_unique_audit_ids(
    app_module, tmp_path, monkeypatch,
):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    tracker = pt.PositionTracker()
    first = tracker.open_position(
        code="000110", name="同日重开", entry_price=10, reason="首次",
        target_price=13, stop_loss=9, position_size="5%", holding_type="中线",
    )
    tracker.close_position(first["id"], 10.2, "先平仓")
    second = tracker.open_position(
        code="000110", name="同日重开", entry_price=10.3, reason="再次",
        target_price=13, stop_loss=9, position_size="5%", holding_type="中线",
    )
    assert first["id"] != second["id"]

    reduce_one = tracker.add_to_pending_sells(
        second["id"], "000110", "同日重开", 10.5, "第一次减仓",
        is_reduce=True, reduce_to="3%", trigger_condition="现价站上10.5元",
    )
    event_one = tracker.trigger_pending_sell_item(reduce_one["id"], 10.5, "首次达到")
    tracker.mark_execution_events_synced([event_one["_execution_event_id"]])
    reduce_two = tracker.add_to_pending_sells(
        second["id"], "000110", "同日重开", 10.6, "第二次减仓",
        is_reduce=True, reduce_to="1%", trigger_condition="现价站上10.6元",
    )
    event_two = tracker.trigger_pending_sell_item(reduce_two["id"], 10.6, "再次达到")

    assert reduce_one["id"] != reduce_two["id"]
    assert event_one["_execution_event_id"] != event_two["_execution_event_id"]
    assert [event["id"] for event in tracker.get_pending_execution_events()] == [
        event_two["_execution_event_id"]
    ]


def test_pending_sell_rejects_ambiguous_reduce_and_dedupes_same_target(
    app_module, tmp_path, monkeypatch,
):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    tracker = pt.PositionTracker()
    position = tracker.open_position(
        code="601872", name="招商轮船", entry_price=14.98, reason="测试",
        target_price=16.8, stop_loss=13.95, position_size="2%", holding_type="中线",
    )

    rejected = tracker.add_to_pending_sells(
        position["id"], "601872", "招商轮船", 16.79, "减仓但未写目标",
        is_reduce=True, reduce_to="", trigger_condition="现价站上16.79元",
    )
    first = tracker.add_to_pending_sells(
        position["id"], "601872", "招商轮船", 16.80, "减至1%",
        is_reduce=True, reduce_to="累计1%", trigger_condition="现价达到或高于16.80元",
        trigger_kind="ai_sell",
    )
    second = tracker.add_to_pending_sells(
        position["id"], "601872", "招商轮船", 16.85, "同一减仓目标更新",
        is_reduce=True, reduce_to="剩余1%", trigger_condition="现价站上16.85元",
    )

    assert rejected["status"] == "rejected"
    assert first["id"] != second["id"]
    assert second["replaces"] == first["id"]
    assert second["rule_version"] == 2
    archived = tracker._data["pending_sells_archive"][-1]
    assert archived["id"] == first["id"]
    assert archived["exit_price"] == 16.80
    reduce_items = [item for item in tracker.get_pending_sells() if item.get("is_reduce")]
    assert len(reduce_items) == 1
    assert reduce_items[0]["exit_price"] == 16.85


def test_same_day_recreated_watchlist_keeps_unique_outbox_chain(
    app_module, tmp_path, monkeypatch,
):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    tracker = pt.PositionTracker()

    def add_candidate(reason):
        return tracker.add_to_watchlist(
            code="000117", name="同日候选", ref_price=10, reason=reason,
            target_price=12, stop_loss=9, position_size="3%", holding_type="短线",
            trigger_rule={
                "trigger_type": "breakout", "breakout_price": 10.5,
                "confirm_condition": "现价站上10.5元",
            },
            invalidate_condition="跌破9元",
        )

    first_item = add_candidate("第一次")
    first_result = tracker.trigger_watchlist_item(first_item["id"], 10.6, "第一次触发")
    tracker.mark_execution_events_synced([first_result["_execution_event_id"]])
    tracker.close_position(first_result["id"], 10.7, "同日退出")
    second_item = add_candidate("第二次")
    second_result = tracker.trigger_watchlist_item(second_item["id"], 10.8, "第二次触发")

    assert first_item["id"] != second_item["id"]
    assert first_result["_execution_event_id"] != second_result["_execution_event_id"]
    assert [event["id"] for event in tracker.get_pending_execution_events()] == [
        second_result["_execution_event_id"]
    ]


def test_corrupt_tracker_file_is_preserved_and_fails_closed(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    original = "{not-valid-json"
    positions_file.write_text(original, encoding="utf-8")
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))

    with pytest.raises(pt.PositionDataCorruptionError):
        pt.PositionTracker()
    assert positions_file.read_text(encoding="utf-8") == original


def test_existing_tracker_recovers_lock_state_after_corrupt_reload(app_module, tmp_path, monkeypatch):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    positions_file = tmp_path / "positions.json"
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    tracker = pt.PositionTracker()
    positions_file.write_text("{broken", encoding="utf-8")

    with pytest.raises(pt.PositionDataCorruptionError):
        tracker.get_watchlist()

    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [], "pending_sells": [], "closed": [],
        "history_stats": {},
    }), encoding="utf-8")
    item = tracker.add_to_watchlist(
        code="000118", name="恢复测试", ref_price=10, reason="恢复后写入",
        target_price=12, stop_loss=9, position_size="3%", holding_type="短线",
    )
    saved = json.loads(positions_file.read_text(encoding="utf-8"))

    assert item["id"]
    assert saved["watchlist"][0]["code"] == "000118"


def test_same_code_different_tracker_items_keep_separate_live_candidates(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services.trigger_monitor import upsert_live_trigger_candidate

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    first = upsert_live_trigger_candidate(
        db, _watch_item(id="watch_chain_one", code="000119"), run_id=1,
    )
    second = upsert_live_trigger_candidate(
        db, _watch_item(id="watch_chain_two", code="000119"), run_id=2,
    )
    db.commit()

    assert first.id != second.id
    assert db.query(LiveTriggerCandidate).filter_by(code="000119").count() == 2
    assert {first.tracker_item_id, second.tracker_item_id} == {
        "watch_chain_one", "watch_chain_two",
    }


def test_stale_tracker_archive_closes_live_and_outcome_audit_chain(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.trigger_monitor import (
        sync_archived_tracker_candidates,
        upsert_live_trigger_candidate,
    )

    db.query(RecommendationOutcome).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    item = _watch_item(id="watch_expired_chain", code="000120")
    candidate = upsert_live_trigger_candidate(db, item, run_id=9)
    db.add(RecommendationOutcome(
        run_id=9, code="000120", name="过期链路", rec_type="buy",
        rec_date=date.today(), execution_status="pending", candidate_status="accepted",
        watchlist_item_id=item["id"], live_candidate_id=candidate.id,
        live_execution_status="pending",
    ))
    db.commit()

    archived = dict(item)
    archived.update(status="archived", lifecycle_status="archived", archive_reason="超过有效期")
    candidate.status = "archived"
    candidate.lifecycle_status = "archived"
    candidate.archived_at = datetime(2026, 7, 1, 15, 0)
    db.commit()
    synced = sync_archived_tracker_candidates(db, [archived])
    db.commit()
    db.refresh(candidate)
    outcome = db.query(RecommendationOutcome).filter_by(code="000120").one()

    assert synced == 1
    assert candidate.status == "archived"
    assert candidate.archived_at == datetime(2026, 7, 1, 15, 0)
    assert outcome.execution_status == "skipped"
    assert outcome.candidate_status == "skipped_archived"
    assert outcome.live_execution_status == "skipped"


def test_archive_replay_never_downgrades_valid_live_trade(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTrade, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.trigger_monitor import (
        sync_archived_tracker_candidates,
        upsert_live_trigger_candidate,
    )

    db.query(RecommendationOutcome).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveTrade).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    item = _watch_item(id="watch_archived_but_traded", code="000121")
    candidate = upsert_live_trigger_candidate(db, item, run_id=10)
    trade = LiveTrade(
        account_id=1, code="000121", name="成交权威", action="buy",
        price=10.8, quantity=100, amount=1080, source="trigger_monitor",
    )
    db.add(trade)
    db.flush()
    candidate.status = "archived"
    candidate.lifecycle_status = "archived"
    candidate.live_trade_id = trade.id
    db.add(RecommendationOutcome(
        run_id=10, code="000121", name="成交权威", rec_type="buy",
        rec_date=date.today(), execution_status="pending", candidate_status="accepted",
        watchlist_item_id=item["id"], live_candidate_id=candidate.id,
        live_trade_id=trade.id, live_execution_status="pending",
    ))
    db.commit()

    archived = dict(item)
    archived.update(status="archived", archive_reason="JSON 已归档")
    sync_archived_tracker_candidates(db, [archived])
    db.commit()
    db.refresh(candidate)
    outcome = db.query(RecommendationOutcome).filter_by(code="000121").one()

    assert candidate.status == "triggered"
    assert outcome.execution_status == "skipped"
    assert outcome.live_execution_status == "executed"
    assert outcome.live_execution_price == 10.8
    assert outcome.live_trade_id == trade.id


def test_candidate_from_previous_account_epoch_cannot_trade(
    app_module, db, tmp_path, monkeypatch,
):
    from datetime import timedelta
    from app.models.live_trading import LiveAccount, LiveTrade, LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path
    from app.utils.time_utils import local_now

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [], "watchlist": [], "pending_sells": [], "closed": [],
        "history_stats": {},
    }), encoding="utf-8")
    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveTrade).delete()
    db.query(LiveAccount).delete()
    current_epoch = local_now()
    db.add(LiveAccount(auto_execution_paused=False,
        id=1, name="重置后账户", initial_capital=100000, cash_balance=100000,
        created_at=current_epoch,
    ))
    candidate = LiveTriggerCandidate(evidence_level="S1", execution_constraints_version=1, execution_constraints_json=json.dumps({"id": "fixture-context"}),
        account_id=1, tracker_item_id="previous-account-epoch", code="000122",
        name="旧代次候选", ref_price=10, target_price=12, stop_loss=9,
        position_size="3%", position_semantics_known=True,
        account_epoch=current_epoch - timedelta(minutes=1),
        trigger_rule_json=json.dumps({
            "trigger_type": "breakout", "breakout_price": 10.5,
            "confirm_condition": "现价站上10.5元",
        }),
        trigger_condition="现价站上10.5元", invalidate_condition="跌破9元",
        status="pending", lifecycle_status="watching",
    )
    db.add(candidate)
    db.commit()

    monkeypatch.setattr(trigger_monitor, "_volume_ratio", lambda *_: 1.2)
    result = trigger_monitor.run_trigger_monitor_once(
        db, require_trading_hours=False,
        quotes={"000122": {"price": 10.8, "change_pct": 2, "volume": 100000}},
    )
    db.refresh(candidate)

    assert result["live_triggered"] == 0
    assert candidate.status == "blocked"
    assert "账户重置前" in candidate.lifecycle_reason
    assert db.query(LiveTrade).filter_by(code="000122").count() == 0


def test_archive_commit_prevents_stale_session_from_executing_candidate(app_module, db):
    from app.database import SessionLocal
    from app.models.live_trading import LiveAccount, LiveTrade, LiveTriggerCandidate
    from app.services import trigger_monitor

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveTrade).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="归档竞争", initial_capital=100000, cash_balance=100000))
    db.flush()
    item = _watch_item(id="archive-before-trade", code="000123")
    candidate = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=11)
    db.commit()

    stale_db = SessionLocal()
    try:
        stale_candidate = stale_db.query(LiveTriggerCandidate).filter_by(id=candidate.id).one()
        archived = dict(item)
        archived.update(status="archived", archive_reason="归档先提交")
        trigger_monitor.sync_archived_tracker_candidates(db, [archived])
        db.commit()

        trade = trigger_monitor._execute_live_buy(
            stale_db,
            stale_candidate,
            {"price": 10.8, "change_pct": 2, "quote_source": "test"},
            "过期会话不应成交",
        )
        stale_db.commit()
        assert trade is None
    finally:
        stale_db.close()

    db.expire_all()
    candidate = db.query(LiveTriggerCandidate).filter_by(id=candidate.id).one()
    assert candidate.status == "archived"
    assert db.query(LiveTrade).filter_by(code="000123").count() == 0


def test_live_auto_buy_respects_core_and_t_cap(app_module, db):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.services import trigger_monitor
    from app.utils.time_utils import local_now

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveAccount).delete()
    epoch = local_now()
    db.add(LiveAccount(auto_execution_paused=False,
        id=1, name="自动上限", initial_capital=100000, cash_balance=99800,
        strategy_code="000124", core_quantity=100, max_t_quantity=100,
        created_at=epoch,
    ))
    db.add(LiveHolding(
        account_id=1, code="000124", name="自动上限",
        quantity=200, avg_cost=1.0, current_price=1.0,
    ))
    candidate = LiveTriggerCandidate(evidence_level="S1", execution_constraints_version=1, execution_constraints_json=json.dumps({"id": "fixture-context"}),
        account_id=1, tracker_item_id="auto-cap", code="000124", name="自动上限",
        ref_price=1.0, target_price=1.2, stop_loss=0.9, position_size="3%",
        account_epoch=epoch, status="pending", lifecycle_status="watching",
    )
    db.add(candidate)
    db.commit()

    trade = trigger_monitor._execute_live_buy(
        db, candidate, {"price": 1.0, "quote_source": "test"}, "达到触发条件",
    )
    db.commit()

    assert trade is None
    assert candidate.status == "blocked"
    assert "底仓+T仓上限" in candidate.lifecycle_reason
    assert db.query(LiveTrade).filter_by(code="000124").count() == 0
    assert db.query(LiveHolding).filter_by(code="000124").one().quantity == 200


def test_trigger_notification_outbox_retries_only_failed_webhook(app_module, db, monkeypatch):
    from app.models.live_trading import LiveNotificationOutbox
    from app.services import trigger_monitor
    from app.database import SessionLocal

    first_commit_visible = []

    class FakeNotifier:
        targets = [
            {"webhook": "https://example.test/one", "secret": ""},
            {"webhook": "https://example.test/two", "secret": ""},
        ]
        has_targets = True

        def __init__(self):
            self.fail_second = True

        def _do_send(self, *, target_idx, **_kwargs):
            if target_idx == 2:
                with SessionLocal() as check_db:
                    first_commit_visible.append(
                        check_db.query(LiveNotificationOutbox)
                        .filter_by(target_index=1)
                        .one()
                        .status
                    )
            return not (self.fail_second and target_idx == 2)

    db.query(LiveNotificationOutbox).delete()
    notifier = FakeNotifier()
    row_ids = trigger_monitor._queue_trigger_notification(
        db, notifier.targets, "触发测试", ["内容"], stock_names=["测试股"],
    )
    db.commit()
    monkeypatch.setattr(trigger_monitor, "_build_trigger_notifier", lambda _db: notifier)

    first = trigger_monitor._deliver_trigger_notification_outbox(db, row_ids)
    assert first == {"attempted": 2, "sent": 1, "failed": 1}
    rows = db.query(LiveNotificationOutbox).order_by(LiveNotificationOutbox.target_index).all()
    assert [row.status for row in rows] == ["sent", "failed"]
    assert all(row.event_key in row.content for row in rows)
    assert first_commit_visible == ["sent"]

    notifier.fail_second = False
    second = trigger_monitor._deliver_trigger_notification_outbox(db)
    assert second == {"attempted": 1, "sent": 1, "failed": 0}
    assert [row.status for row in rows] == ["sent", "sent"]
    assert [row.attempts for row in rows] == [1, 2]


def test_trigger_notification_outbox_ignores_duplicate_webhook_config(app_module, db):
    from app.models.live_trading import LiveNotificationOutbox
    from app.services import trigger_monitor

    class FakeNotifier:
        targets = [
            {"webhook": "https://example.test/same", "secret": "one"},
            {"webhook": "https://example.test/same", "secret": "two"},
        ]
        has_targets = True

    db.query(LiveNotificationOutbox).delete()
    row_ids = trigger_monitor._queue_trigger_notification(
        db, FakeNotifier.targets, "触发测试", ["内容"], stock_names=["测试股"],
    )
    db.commit()

    assert len(row_ids) == 1
    assert db.query(LiveNotificationOutbox).count() == 1


def test_notification_config_failure_recovers_into_per_target_rows(app_module, db, monkeypatch):
    from app.models.live_trading import LiveNotificationOutbox
    from app.services import trigger_monitor

    class FakeNotifier:
        targets = [{"webhook": "https://example.test/recovered", "secret": ""}]

        def _do_send(self, **_kwargs):
            return True

    db.query(LiveNotificationOutbox).delete()
    event_key = "config-recovery-event"
    ids = trigger_monitor._queue_notification_config_failure(
        db,
        event_key=event_key,
        title="配置恢复测试",
        lines=["内容"],
        error=RuntimeError("temporary config error"),
    )
    db.commit()
    monkeypatch.setattr(trigger_monitor, "_build_trigger_notifier", lambda _db: FakeNotifier())

    recovered = trigger_monitor._deliver_trigger_notification_outbox(db, ids)
    assert recovered == {"attempted": 1, "sent": 1, "failed": 0}
    rows = db.query(LiveNotificationOutbox).order_by(LiveNotificationOutbox.id).all()
    assert [row.status for row in rows] == ["sent", "pending"]
    assert rows[1].event_key == event_key

    delivered = trigger_monitor._deliver_trigger_notification_outbox(db)
    assert delivered == {"attempted": 1, "sent": 1, "failed": 0}
    assert [row.status for row in rows] == ["sent", "sent"]


def test_notification_target_resolution_does_not_construct_notifier(app_module, db, monkeypatch):
    from app.services import config_service, trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from notifier.dingtalk import DingTalkNotifier

    monkeypatch.setattr(
        config_service,
        "get_notification_config_dict",
        lambda _db: {
            "dingtalk_webhook": "https://example.test/only",
            "dingtalk_secret": "secret",
        },
    )
    monkeypatch.setattr(
        DingTalkNotifier,
        "__init__",
        lambda self, *args, **kwargs: (_ for _ in ()).throw(AssertionError("不应构造 notifier")),
    )

    assert trigger_monitor._configured_notification_targets(db) == [{
        "webhook": "https://example.test/only", "secret": "secret",
    }]


def test_shared_tracker_instance_serializes_mutations_across_threads(
    app_module, tmp_path, monkeypatch,
):
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(pt, "POSITIONS_FILE", str(tmp_path / "positions.json"))
    tracker = pt.PositionTracker()
    real_load = tracker._load
    first_load_entered = threading.Event()
    release_first = threading.Event()
    second_done = threading.Event()

    def blocking_load():
        if not first_load_entered.is_set():
            first_load_entered.set()
            assert release_first.wait(timeout=2)
        return real_load()

    monkeypatch.setattr(tracker, "_load", blocking_load)

    def add(code):
        tracker.add_to_watchlist(
            code=code, name=code, ref_price=10, reason="并发测试",
            target_price=12, stop_loss=9, position_size="3%", holding_type="中线",
        )
        if code == "000112":
            second_done.set()

    first = threading.Thread(target=add, args=("000111",))
    second = threading.Thread(target=add, args=("000112",))
    first.start()
    assert first_load_entered.wait(timeout=1)
    second.start()
    assert not second_done.wait(timeout=0.1)
    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive() and not second.is_alive()
    assert {item["code"] for item in tracker.get_watchlist()} == {"000111", "000112"}


@pytest.mark.parametrize("condition", ["收盘跌破20日均线"])
def test_moving_average_period_is_not_a_price(condition):
    from app.services.trigger_monitor import _condition_hit
    hit, _, parsed = _condition_hit(condition, {"price": 10}, volume_ratio=1, mode="invalidate")
    assert not hit
    assert not parsed


@pytest.mark.parametrize("condition", ["收盘跌破MA20或MA20拐头、出现利空（≥6.5）即取消；收盘跌破8元止损", "收盘跌破8元或持有满10个交易日"])
def test_close_exit_disjunction_is_accepted_and_deferred(condition):
    from app.services.trigger_monitor import machine_condition_issue, _condition_hit
    assert machine_condition_issue(condition) == ""
    hit, _, parsed = _condition_hit(condition, {"price": 5}, volume_ratio=1, mode="invalidate")
    assert parsed and not hit


def test_close_exit_disjunction_rejects_unknown_clause():
    from app.services.trigger_monitor import machine_condition_issue
    assert machine_condition_issue("收盘跌破MA20或业绩恶化")
