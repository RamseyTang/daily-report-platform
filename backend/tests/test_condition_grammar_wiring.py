"""Wiring tests: grammar is the single source of truth for parsers and generators.

These tests import application modules. conftest.py must have already pointed
DATABASE_URL and positions.json at temporary paths, and blocked HTTP POST.
This module additionally redirects PARSE_FAILURE_PATH and patches sockets.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_this_module(monkeypatch, tmp_path):
    from app.services import trigger_monitor as tm

    monkeypatch.setattr(tm, "PARSE_FAILURE_PATH", tmp_path / "trigger_parse_failures.jsonl")
    # Block unexpected network. Allow local AF_UNIX / already-opened uses by
    # raising on AF_INET / AF_INET6 connect and socket creation for those families.
    real_socket = socket.socket

    class _BlockedSocket(real_socket):
        def __init__(self, family=socket.AF_INET, *args, **kwargs):
            if family in (socket.AF_INET, socket.AF_INET6):
                raise RuntimeError("network is blocked in condition-grammar wiring tests")
            super().__init__(family, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    yield


def test_monitor_wrappers_come_from_condition_grammar():
    from app.services import condition_grammar as grammar
    from app.services import trigger_monitor as tm

    assert tm.close_exit_clause is grammar.close_exit_clause
    assert tm.invalidation_clauses is grammar.invalidation_clauses


@pytest.mark.parametrize(
    "text",
    [
        "现价低于或跌破65.50元",
        "现价高于或达到68.00元",
        "现价达到或高于16.80元",
        "现价低于或等于9元",
        "现价高于或等于10元",
        "站上或高于10.50元",
    ],
)
def test_f1_machine_condition_issue_accepts_comparison_synonyms(text):
    from app.services.trigger_monitor import machine_condition_issue

    assert machine_condition_issue(text, mode="invalidate") == ""
    assert machine_condition_issue(text, mode="trigger") == ""


@pytest.mark.parametrize(
    "text",
    [
        "持有超过5个交易日",
        "跌破5日线",
        "跌破20日线",
        "换手率高于10%",
        "亏损超过6%",
        "回撤超过5%",
        "盘中跌破8%保险止损",
        "次日开盘跌破8元",
        "收盘跌破20日均线",
    ],
)
def test_f2_condition_hit_does_not_treat_non_price_numbers_as_price(text):
    from app.services.trigger_monitor import _condition_hit, machine_condition_issue

    hit, reason, parsed = _condition_hit(text, {"price": 10, "change_pct": 0}, volume_ratio=1, mode="invalidate")
    assert not hit
    assert not parsed
    assert reason
    assert machine_condition_issue(text)


@pytest.mark.parametrize(
    "text, price, expect_hit",
    [
        ("现价<=9", 9, True),
        ("现价<=9", 9.01, False),
        ("price<=5", 5, True),
        ("price>=10", 10, True),
        ("price>=10", 9.99, False),
        ("价格<=9", 8.5, True),
        ("现价≤9元", 9, True),
        ("现价高于10元", 10, True),
    ],
)
def test_intraday_operator_forms_evaluate(text, price, expect_hit):
    from app.services.trigger_monitor import _condition_hit

    hit, reason, parsed = _condition_hit(
        text, {"price": price, "change_pct": 0}, volume_ratio=1, mode="trigger",
    )
    assert parsed, reason
    assert hit is expect_hit


def test_close_price_is_deferred_intraday_and_strict_at_close():
    from app.services.trigger_monitor import _condition_hit, machine_condition_issue
    from app.services.short_strategy import STRATEGY_DEFAULTS, apply_exit_rules

    for text in ("收盘价低于8元", "收盘价≤8元", "收盘价<=8元", "收盘跌破8元"):
        assert machine_condition_issue(text) == ""
        hit, reason, parsed = _condition_hit(
            text, {"price": 7, "change_pct": 0}, volume_ratio=1, mode="invalidate",
        )
        assert parsed and not hit
        assert "收盘" in reason

    class Tracker:
        def __init__(self):
            self.closed = []

        def get_open_positions(self):
            return [{
                "id": "p1", "code": "600001", "name": "甲",
                "entry_price": 10, "highest_price": 10, "days_held": 1,
                "entry_date": "2000-01-01",
                "invalidate_condition": "收盘价低于8元",
            }]

        def close_position(self, pid, price, reason, exit_reason_category=""):
            self.closed.append((pid, price, exit_reason_category, reason))
            return {"id": pid}

    cfg = dict(STRATEGY_DEFAULTS, max_hold_days=30, trail_enabled=False, exit_on_negative_news=False, stop_loss_pct=90)
    # close == 8 is NOT a hit (strict close < threshold)
    tracker = Tracker()
    assert not apply_exit_rules(tracker, {"600001": {"price": 8}}, cfg=cfg)
    tracker = Tracker()
    out = apply_exit_rules(tracker, {"600001": {"price": 7.99}}, cfg=cfg)
    assert len(out) == 1 and out[0]["category"] == "thesis_invalidated"


def test_macd_and_kdj_death_cross_mirror_golden_cross():
    from app.services.trigger_monitor import _condition_hit

    missing = _condition_hit("MACD死叉", {"price": 10}, volume_ratio=1, factor=None, mode="trigger")
    assert missing[2] is True and missing[0] is False and "缺失" in missing[1]

    incomplete = _condition_hit(
        "MACD死叉", {"price": 10}, volume_ratio=1,
        factor={"macd": 1.0, "macd_signal": 0.0}, mode="trigger",
    )
    assert incomplete[2] is True and incomplete[0] is False and "缺失" in incomplete[1]

    hit, reason, parsed = _condition_hit(
        "MACD死叉", {"price": 10}, volume_ratio=1,
        factor={"macd": -0.2, "macd_signal": 0.1, "macd_hist": -0.3}, mode="trigger",
    )
    assert parsed and hit

    miss, _, parsed = _condition_hit(
        "MACD死叉", {"price": 10}, volume_ratio=1,
        factor={"macd": 0.2, "macd_signal": 0.1, "macd_hist": 0.1}, mode="trigger",
    )
    assert parsed and not miss

    hit, _, parsed = _condition_hit(
        "KDJ死叉", {"price": 10}, volume_ratio=1,
        factor={"kdj_k": 20, "kdj_d": 30, "kdj_j": 15}, mode="trigger",
    )
    assert parsed and hit
    miss, _, parsed = _condition_hit(
        "KDJ死叉", {"price": 10}, volume_ratio=1,
        factor={"kdj_k": 40, "kdj_d": 30, "kdj_j": 50}, mode="trigger",
    )
    assert parsed and not miss


def test_apply_exit_rules_logs_unknown_clause_and_skips_thesis_fallback(tmp_path, monkeypatch):
    from app.services import trigger_monitor as tm
    from app.services.short_strategy import STRATEGY_DEFAULTS, apply_exit_rules

    records = []

    def _capture(item, clause, reason, side="", source=""):
        records.append({
            "symbol": item.get("code"), "clause": clause, "reason": reason,
            "side": side, "source": source,
        })

    monkeypatch.setattr(tm, "_audit_parse_failure", _capture)

    class Tracker:
        def __init__(self, pos):
            self.pos = pos
            self.closed = []

        def get_open_positions(self):
            return self.pos

        def close_position(self, *args, **kwargs):
            raise AssertionError("must not close on unparseable / thesis fallback")

    cfg = dict(STRATEGY_DEFAULTS, max_hold_days=30, trail_enabled=False, exit_on_negative_news=False)
    unknown = Tracker([{
        "id": "p1", "code": "600001", "name": "甲", "entry_price": 10,
        "highest_price": 10, "days_held": 1, "entry_date": "2000-01-01",
        "invalidate_condition": "业绩恶化或订单取消",
    }])
    assert not apply_exit_rules(unknown, {"600001": {"price": 10}}, cfg=cfg)
    assert records and all(r["side"] == "exit" for r in records)
    # Dedupe identical (symbol, clause) within one run
    first_len = len(records)
    assert not apply_exit_rules(unknown, {"600001": {"price": 10}}, cfg=cfg)
    assert len(records) == first_len

    records.clear()
    thesis_only = Tracker([{
        "id": "p2", "code": "600002", "name": "乙", "entry_price": 10,
        "highest_price": 10, "days_held": 1, "entry_date": "2000-01-01",
        "invalidate_condition": "",
        "thesis_invalidation": "订单取消、政策反转或核心催化证伪",
    }])
    assert not apply_exit_rules(thesis_only, {"600002": {"price": 10}}, cfg=cfg)
    assert records and records[0]["side"] == "exit"
    assert "thesis_invalidation" in records[0]["reason"] or "thesis" in records[0]["reason"]


def test_ma10_ma60_close_exit_uses_existing_features_only():
    from app.services.short_strategy import STRATEGY_DEFAULTS, apply_exit_rules

    class Tracker:
        def __init__(self, condition):
            self.condition = condition
            self.closed = []

        def get_open_positions(self):
            return [{
                "id": "p1", "code": "600001", "entry_price": 10, "highest_price": 10,
                "days_held": 1, "entry_date": "2000-01-01",
                "invalidate_condition": self.condition,
            }]

        def close_position(self, pid, price, reason, exit_reason_category=""):
            self.closed.append(exit_reason_category)
            return {"id": pid}

    cfg = dict(STRATEGY_DEFAULTS, max_hold_days=30, trail_enabled=False, exit_on_negative_news=False, stop_loss_pct=90)
    # Feature present: close below MA10 fires without inventing a new threshold.
    t = Tracker("收盘跌破MA10")
    out = apply_exit_rules(t, {"600001": {"price": 9}}, cfg=cfg, features={"600001": {"ma10": 9.5}})
    assert len(out) == 1
    # Feature missing: do not fire.
    t = Tracker("收盘跌破MA10")
    assert not apply_exit_rules(t, {"600001": {"price": 9}}, cfg=cfg, features={"600001": {}})
    t = Tracker("收盘跌破MA60")
    out = apply_exit_rules(t, {"600001": {"price": 9}}, cfg=cfg, features={"600001": {"ma60": 9.5}})
    assert len(out) == 1


def test_admission_issue_appends_grammar_hint():
    from app.services.condition_grammar import supported_grammar_hint
    from app.services.trigger_monitor import candidate_automation_issue, machine_condition_issue

    issue = machine_condition_issue("出现利空即取消")
    assert issue
    assert supported_grammar_hint() in issue or "受支持语法" in issue

    item = {
        "code": "600001",
        "ref_price": 10,
        "target_price": 12,
        "stop_loss": 9,
        "position_size": "3%",
        "trigger_rule": {
            "trigger_type": "breakout",
            "breakout_price": 10.5,
            "confirm_condition": "连续15分钟站稳10.50元",
            "min_volume_ratio": 1.5,
        },
        "invalidate_condition": "出现利空即取消",
    }
    reason = candidate_automation_issue(item)
    assert reason
    assert "失效条件" in reason
    assert supported_grammar_hint() in reason or "受支持语法" in reason


def test_generators_build_from_shared_builders():
    from app.services.condition_grammar import generated_condition_issue
    from app.services.short_strategy import STRATEGY_DEFAULTS, pullback_plan

    plan = pullback_plan(
        {"ma10": 10, "ma20": 9, "ma60": 8, "close": 10, "run5": 1, "atr_pct": 2, "macd_hist": 0.1, "hh20": 11, "trend": True},
        dict(STRATEGY_DEFAULTS, exit_on_ma20_break=True, exit_on_negative_news=True, stop_loss_pct=6, max_hold_days=5, negative_news_min_score=6.5),
        "2026-11-02",
    )
    assert generated_condition_issue(plan["invalidate_condition"]) == ""
    assert "收盘跌破MA20" in plan["invalidate_condition"]
    assert "出现利空（≥6.5）即取消" in plan["invalidate_condition"]
    assert isinstance(plan.get("invalidate_rules"), list)


def test_prompts_include_generated_grammar():
    from app.services.condition_grammar import supported_grammar_prompt_block
    from app.services import manual_ai_service
    import tracker.stock_recommender as rec
    import inspect

    block = supported_grammar_prompt_block()
    source = inspect.getsource(manual_ai_service)
    # The service must call the shared prompt helper, not a hardcoded stale sentence only.
    assert "supported_grammar_prompt_block" in source or block[:20] in source
    rec_src = inspect.getsource(rec)
    assert "supported_grammar_prompt_block" in rec_src or "出现利空（≥N）即取消" in rec_src
