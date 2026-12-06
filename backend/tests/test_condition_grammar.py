"""Table-driven tests for the shared condition grammar (pure module, no I/O)."""
from __future__ import annotations

import pytest

from app.services.condition_grammar import (
    build_close_price,
    build_holding_days,
    build_invalidate_condition,
    build_ma_break,
    build_ma_turn,
    build_negative_news,
    classify_clause,
    close_exit_clause,
    generated_condition_issue,
    has_explicit_price_context,
    invalidation_clauses,
    looks_like_non_price_number,
    normalize_condition_text,
    parse_intraday_price_clause,
    render_invalidate_rules,
    supported_grammar_hint,
    supported_grammar_prompt_block,
    trigger_clauses,
)


# ---------------------------------------------------------------------------
# F1: comparison synonyms are normalized BEFORE logical OR splitting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, expected",
    [
        ("现价低于或跌破65.50元", ["现价跌破65.50元"]),
        ("现价低于或跌破 9.5 元", ["现价跌破 9.5 元"]),
        ("现价高于或达到68.00元", ["现价高于68.00元"]),
        ("现价达到或高于 16.80 元", ["现价高于 16.80 元"]),
        ("达到或高于16.80元", ["高于16.80元"]),
        ("现价低于或等于9元", ["现价低于9元"]),
        ("现价高于或等于10元", ["现价高于10元"]),
        ("站上或高于10元", ["站上10元"]),
        ("现价低于或者跌破65.50元", ["现价跌破65.50元"]),
    ],
)
def test_synonym_or_is_not_logical_or(text, expected):
    assert invalidation_clauses(text) == expected
    assert trigger_clauses(text) == expected
    assert "或" not in normalize_condition_text(text)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("收盘跌破MA20或MA20拐头", ["收盘跌破MA20", "MA20拐头"]),
        ("收盘跌破8元或持有满10个交易日", ["收盘跌破8元", "持有满10个交易日"]),
        (
            "收盘跌破MA20或MA20拐头、出现利空（≥6.5）即取消；收盘跌破8元止损",
            ["收盘跌破MA20", "MA20拐头", "出现利空（≥6.5）即取消", "收盘跌破8元止损"],
        ),
        ("突破68元或未知条件", ["突破68元", "未知条件"]),
        ("现价跌破9元或公告取消", ["现价跌破9元", "公告取消"]),
    ],
)
def test_real_logical_or_and_punctuation_still_split(text, expected):
    assert invalidation_clauses(text) == expected


# ---------------------------------------------------------------------------
# Tier 1 close-executor patterns
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, kind, threshold",
    [
        ("收盘跌破MA20", "ma20_break", 0),
        ("收盘低于MA20", "ma20_break", 0),
        ("收盘价跌破MA20", "ma20_break", 0),
        ("收盘跌破MA10", "ma10_break", 0),
        ("收盘跌破MA60", "ma60_break", 0),
        ("MA20拐头", "ma20_turn", 0),
        ("MA20拐头向下", "ma20_turn", 0),
        ("出现利空（≥6.5）即取消", "negative_news", 6.5),
        ("出现利空（≥6.5分）即取消", "negative_news", 6.5),
        ("出现利空(>=6.5分)即取消", "negative_news", 6.5),
        ("出现利空（>=8）即取消", "negative_news", 8.0),
        ("持有满5个交易日", "holding_days", 5),
        ("持有满5日", "holding_days", 5),
        ("最长持有5个交易日", "holding_days", 5),
        ("持有满10个交易日", "holding_days", 10),
        ("收盘跌破8元", "close_price", 8),
        ("收盘跌破8元止损", "close_price", 8),
        ("收盘跌破10.5元", "close_price", 10.5),
        ("收盘价≤8元", "close_price", 8),
        ("收盘价<=8元", "close_price", 8),
        ("收盘价低于8元", "close_price", 8),
        ("收盘价跌破8元", "close_price", 8),
    ],
)
def test_tier1_close_executor_patterns(text, kind, threshold):
    parsed = close_exit_clause(text)
    assert parsed is not None
    assert parsed[0] == kind
    assert parsed[1] == threshold
    row = classify_clause(text)
    assert row["parseable"] and row["tier"] == 1 and row["executor"] == "close"
    assert generated_condition_issue(text) == ""


@pytest.mark.parametrize(
    "text",
    [
        "出现利空即取消",
        "利空评分≥6.5",
        "持有5日",
        "持有超过5个交易日",
        "MA10拐头",
        "收盘低于MA10拐头",
        "收盘跌破20日均线",
        "收盘低于8元",
        "收盘不能收复8元",
        "次日开盘跌破8元",
        "跌破5日线",
        "业绩恶化",
    ],
)
def test_close_executor_rejects_unsupported_wording(text):
    assert close_exit_clause(text) is None
    assert classify_clause(text)["parseable"] is False


# ---------------------------------------------------------------------------
# Intraday price forms (text widening only)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, direction, number",
    [
        ("跌破9元", "lte", 9),
        ("现价跌破9元", "lte", 9),
        ("现价低于9元", "lte", 9),
        ("现价≤9元", "lte", 9),
        ("现价<=9元", "lte", 9),
        ("price<=9", "lte", 9),
        ("price>=10", "gte", 10),
        ("价格<=9", "lte", 9),
        ("现价高于10元", "gte", 10),
        ("站上10元", "gte", 10),
        ("突破10元", "gte", 10),
        ("现价不低于10元", "gte", 10),
    ],
)
def test_intraday_price_forms(text, direction, number):
    parsed = parse_intraday_price_clause(text)
    assert parsed == (direction, number)
    row = classify_clause(text)
    assert row["parseable"] and row["tier"] == 1


# ---------------------------------------------------------------------------
# F2: generic number is not silently treated as a price
# ---------------------------------------------------------------------------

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
        "T+1开盘跌破8元",
        "从最高点回撤5%",
        "较买入价下跌6%",
    ],
)
def test_f2_non_price_numbers_are_not_price_context(text):
    assert looks_like_non_price_number(text)
    assert close_exit_clause(text) is None
    row = classify_clause(text)
    assert row["parseable"] is False
    assert generated_condition_issue(text)


def test_percent_change_is_not_rejected_as_generic_price():
    # 涨幅/跌幅 are supported intraday kinds, classified separately.
    for text in ("涨幅超过2%", "跌幅超过5%"):
        row = classify_clause(text)
        assert row["parseable"] and row["kind"] in {"pct_up", "pct_down"}


# ---------------------------------------------------------------------------
# Tier 2 listing (canonical parse, no execution)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, kind",
    [
        ("亏损超过6%", "pct_loss"),
        ("较买入价下跌6%", "pct_vs_entry"),
        ("从最高点回撤5%", "pct_drawdown"),
        ("涨停", "limit_up"),
        ("涨停打开", "limit_up"),
        ("跌停", "limit_down"),
        ("跌破前低", "prior_low"),
        ("成交额放大", "turnover_expand"),
        ("放量下跌", "volume_down"),
        ("放量跌破8元", "volume_break"),
        ("连续3日", "consecutive_days"),
        ("5日内", "within_days"),
        ("次日低开", "next_day_open"),
        ("次日开盘跌破8元", "next_day_open"),
        ("收盘不能收复8元", "close_cannot_reclaim"),
        ("跌破5日线", "n_day_line"),
        ("出现利空即取消", "negative_news_no_threshold"),
    ],
)
def test_tier2_is_listed_but_not_executable(text, kind):
    row = classify_clause(text)
    assert row["tier"] == 2
    assert row["kind"] == kind
    assert row["parseable"] is False
    assert row["executor"] == "none"


# ---------------------------------------------------------------------------
# Tier 3: narrative / external, never machine-evaluated
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text",
    [
        "Q1业绩低于预期或净息差继续恶化",
        "公告取消",
        "政策反转",
        "订单取消、政策反转或核心催化证伪",
        "原油跌破85美元",
        "军工板块涨幅低于0时退出",
        "市场再现系统性放量下杀",
    ],
)
def test_tier3_narrative_stays_manual(text):
    # Some of these split on 或; every resulting event/external clause is not executable.
    for clause in invalidation_clauses(text) or [text]:
        row = classify_clause(clause)
        assert row["parseable"] is False
        assert row["tier"] in {0, 3, 2}


# ---------------------------------------------------------------------------
# Builders stay in lock-step with the parser
# ---------------------------------------------------------------------------

def test_builders_match_parser_and_self_check():
    clauses = [
        build_ma_break(20),
        build_ma_turn(20),
        build_negative_news(6.5),
        build_holding_days(5),
        build_close_price(8, stop=True),
    ]
    text = build_invalidate_condition(clauses)
    assert generated_condition_issue(text) == ""
    kinds = [close_exit_clause(part)[0] for part in invalidation_clauses(text)]
    assert kinds == ["ma20_break", "ma20_turn", "negative_news", "holding_days", "close_price"]
    structured = render_invalidate_rules([
        {"type": "ma20_break"},
        {"type": "ma20_turn"},
        {"type": "negative_news", "params": {"score": 6.5}},
        {"type": "holding_days", "params": {"days": 5}},
        {"type": "close_price", "params": {"price": 8, "stop": True}},
    ])
    assert structured == text


def test_builder_rejects_unsupported_ma_turn():
    with pytest.raises(ValueError):
        build_ma_turn(10)


def test_self_check_skips_bad_generated_text_without_raising():
    issue = generated_condition_issue("收盘跌破MA20或业绩恶化")
    assert issue
    assert "业绩" in issue or "事件" in issue or "无法" in issue


def test_prompt_and_hint_come_from_the_same_source():
    hint = supported_grammar_hint()
    block = supported_grammar_prompt_block()
    assert ("收盘跌破MA20" in hint or "收盘跌破/低于/收盘价跌破MA20" in hint) and "MACD死叉" in hint and "thesis_invalidation" in hint
    assert hint in block or "出现利空" in block
    assert "thesis_invalidation" in block


def test_has_explicit_price_context():
    assert has_explicit_price_context("现价低于9元")
    assert has_explicit_price_context("price<=5")
    assert not has_explicit_price_context("持有超过5个交易日")
