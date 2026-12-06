"""Machine-readable trading-condition grammar.

Pure functions only: no I/O, no database, no imports of application modules
that have import-time side effects. Parsers, close-exit evaluation, and
generators must import patterns, normalization, splitting, and builders from
this module so they cannot drift.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

# ---------------------------------------------------------------------------
# Comparison-synonym normalization (must happen BEFORE logical OR splitting)
# ---------------------------------------------------------------------------

# A "或" flanked by two comparison verbs that share a single number is a
# synonym, not a logical OR. Longer phrases are listed first.
_EQUIVALENT_COMPARISON_PHRASES: tuple[tuple[str, str], ...] = (
    ("达到或者高于", "高于"),
    ("达到或高于", "高于"),
    ("高于或者达到", "高于"),
    ("高于或达到", "高于"),
    ("达到或者超过", "超过"),
    ("达到或超过", "超过"),
    ("高于或者等于", "高于"),
    ("高于或等于", "高于"),
    ("低于或者等于", "低于"),
    ("低于或等于", "低于"),
    ("低于或者跌破", "跌破"),
    ("低于或跌破", "跌破"),
    ("低于或者失守", "失守"),
    ("低于或失守", "失守"),
    ("高于或者站上", "站上"),
    ("高于或站上", "站上"),
    ("站上或者高于", "站上"),
    ("站上或高于", "站上"),
)

# Verbs that may appear as "A或B" immediately before a shared number.
_COMPARISON_VERBS = (
    "不低于", "不高于", "不超过", "不小于", "不大于",
    "低于", "跌破", "失守", "高于", "达到", "等于",
    "站上", "超过", "突破", "升破", "上穿",
)
_COMPARISON_VERB_ALT = "|".join(sorted(_COMPARISON_VERBS, key=len, reverse=True))
_SYNONYM_OR_RE = re.compile(
    rf"({_COMPARISON_VERB_ALT})(?:或者|或)({_COMPARISON_VERB_ALT})(?=\s*\d)"
)

# Preferred canonical verb when collapsing a synonym pair (second verb, with
# a few overrides so "低于或跌破" becomes "跌破", "高于或达到" becomes "高于").
_SYNONYM_PREFERRED = {
    ("低于", "跌破"): "跌破",
    ("低于", "失守"): "失守",
    ("跌破", "低于"): "跌破",
    ("高于", "达到"): "高于",
    ("达到", "高于"): "高于",
    ("高于", "等于"): "高于",
    ("低于", "等于"): "低于",
    ("高于", "站上"): "站上",
    ("站上", "高于"): "站上",
    ("达到", "超过"): "超过",
    ("高于", "超过"): "超过",
}

_CLAUSE_OR_RE = re.compile(r"\s*(?:或者|或)\s*")
_INVALIDATE_SPLIT_RE = re.compile(r"\s*(?:或者|或|、|；|;)\s*")

_NUM_RE = re.compile(r"(-?\d+(?:\.\d+)?)")
_PCT_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*%")

# Close-executor (evaluated only at close by short_strategy.apply_exit_rules)
_CLOSE_MA_BREAK_RE = re.compile(
    r"^\s*收盘(?:价)?(?:跌破|低于)\s*MA\s*(10|20|60)\s*$",
    re.IGNORECASE,
)
_CLOSE_MA20_TURN_RE = re.compile(
    r"^\s*MA\s*20\s*拐头(?:向下)?\s*$",
    re.IGNORECASE,
)
_CLOSE_MA10_TURN_RE = re.compile(
    r"^\s*MA\s*10\s*拐头(?:向下)?\s*$",
    re.IGNORECASE,
)
_NEGATIVE_NEWS_RE = re.compile(
    r"^\s*出现利空\s*[（(]\s*(?:≥|>=)\s*(\d+(?:\.\d+)?)\s*分?\s*[）)]\s*即取消\s*$",
)
_HOLDING_DAYS_RE = re.compile(
    r"^\s*(?:最长持有|持有满)\s*([1-9]\d*)\s*(?:个交易日|日)\s*$",
)
_CLOSE_PRICE_RE = re.compile(
    r"^\s*(?:收盘跌破\s*(\d+(?:\.\d+)?)\s*元(?:止损)?|"
    r"收盘价\s*(?:跌破|低于|≤|<=)\s*(\d+(?:\.\d+)?)\s*元(?:止损)?)\s*$",
)

# "收盘跌破N元" / "收盘价低于N元" must not be confused with "收盘跌破MA20".
# The close-price regex is only applied when no MA token is present.

# Intraday price forms (widen TEXT only; evaluation stays in trigger_monitor).
_INTRADAY_LTE_RE = re.compile(
    r"^\s*(?:现价|当前价|股价|价格|price)\s*(?:跌破|低于|失守|不及|破位|≤|<=)\s*"
    r"(\d+(?:\.\d+)?)\s*(?:元)?\s*$",
    re.IGNORECASE,
)
_INTRADAY_BARE_BREAK_RE = re.compile(
    r"^\s*(?:跌破|失守)\s*(\d+(?:\.\d+)?)\s*元\s*$",
)
_INTRADAY_GTE_RE = re.compile(
    r"^\s*(?:现价|当前价|股价|价格|price)\s*(?:高于|不低于|大于|超过|≥|>=)\s*"
    r"(\d+(?:\.\d+)?)\s*(?:元)?\s*$",
    re.IGNORECASE,
)
_INTRADAY_STAND_RE = re.compile(
    r"^\s*(?:现价|当前价|股价|价格)?\s*(?:站上|突破|升破|上穿)\s*(\d+(?:\.\d+)?)\s*(?:元)?\s*$",
)
_INTRADAY_PRICE_OP_RE = re.compile(
    r"^\s*(?:现价|当前价|股价|价格|price)\s*(<=|≥|>=|≤|<|>)\s*(\d+(?:\.\d+)?)\s*(?:元)?\s*$",
    re.IGNORECASE,
)

# Tokens that mean "this number is not a stock price" unless a Tier-1 pattern
# already matched. "%" is handled separately so 涨幅/跌幅 branches can keep
# working in the evaluator.
_NON_PRICE_HINTS = ("换手", "亏损", "回撤", "持有", "次日", "T+1", "t+1", "日线")
_N_DAY_RE = re.compile(r"\d+\s*日")
_MA_TOKEN_RE = re.compile(r"(?i)MA\s*\d+|\d+\s*日均线")

# Tier-2 (canonical listing only; never executed by this module)
_TIER2_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pct_loss", re.compile(r"亏损超过\s*\d+(?:\.\d+)?\s*%")),
    ("pct_vs_entry", re.compile(r"较买入价(?:下跌|跌)\s*\d+(?:\.\d+)?\s*%")),
    ("pct_drawdown", re.compile(r"(?:从最高点)?回撤(?:超过)?\s*\d+(?:\.\d+)?\s*%")),
    ("limit_up", re.compile(r"涨停(?:打开)?")),
    ("limit_down", re.compile(r"跌停")),
    ("prior_low", re.compile(r"跌破前低")),
    ("turnover_expand", re.compile(r"成交额放大")),
    ("volume_down", re.compile(r"放量下跌")),
    ("volume_break", re.compile(r"放量跌破")),
    ("consecutive_days", re.compile(r"连续\s*\d+\s*日")),
    ("within_days", re.compile(r"\d+\s*日内")),
    ("next_day_open", re.compile(r"次日(?:低开|开盘)")),
    ("close_cannot_reclaim", re.compile(r"收盘不能收复")),
    ("n_day_line", re.compile(r"跌破\s*\d+\s*日线")),
    ("negative_news_no_threshold", re.compile(r"出现利空即取消")),
)

# Event / fundamental narrative — stay manual by design (Tier 3).
NON_MACHINE_EVENT_HINTS: tuple[str, ...] = (
    "公告", "政策", "订单", "业绩", "催化", "证伪", "取消", "监管",
    "消息", "基本面", "财务", "事件", "立案", "调查", "处罚", "问询",
    "诉讼", "仲裁", "退市", "停牌", "违约", "重组", "并购", "减持",
    "增持", "回购", "分红", "财报",
)
EXTERNAL_MARKET_HINTS: tuple[str, ...] = (
    "原油", "油价", "WTI", "布伦特", "美油", "国际油", "油期货",
    "美元", "美债", "利率", "LPR", "汇率", "人民币", "离岸人民币",
    "期货", "商品", "化工品", "铜价", "铝价", "金价", "银价",
    "黄金价格", "白银价格", "煤价", "碳酸锂", "铁矿", "螺纹钢",
)

# Feature keys that already exist in short_strategy.compute_features / price_features.
EXISTING_MA_FEATURES = frozenset({"ma10", "ma20", "ma60", "ma20_prev5"})

# Close-executor kinds that apply_exit_rules knows how to evaluate.
CLOSE_KINDS = frozenset({
    "ma20_break", "ma10_break", "ma60_break",
    "ma20_turn",
    "negative_news", "holding_days", "close_price",
})

# Canonical display examples used in prompts and admission hints.
SUPPORTED_GRAMMAR_EXAMPLES: tuple[str, ...] = (
    "收盘跌破MA20",
    "收盘低于MA20",
    "收盘价跌破MA20",
    "收盘跌破MA10",
    "收盘跌破MA60",
    "MA20拐头",
    "MA20拐头向下",
    "出现利空（≥6.5）即取消",
    "出现利空（≥6.5分）即取消",
    "持有满5个交易日",
    "持有满5日",
    "最长持有5个交易日",
    "收盘跌破8元",
    "收盘跌破8元止损",
    "收盘价≤8元",
    "收盘价<=8元",
    "收盘价低于8元",
    "跌破9元",
    "现价跌破9元",
    "现价低于9元",
    "现价≤9元",
    "现价<=9元",
    "price<=9",
    "price>=10",
    "价格<=9",
    "现价高于10元",
    "站上10元",
    "突破10元",
    "涨幅超过2%",
    "跌幅超过5%",
    "量比低于1.2",
    "量比高于1.5",
    "MACD金叉",
    "MACD转强",
    "MACD翻红",
    "MACD死叉",
    "KDJ金叉",
    "KDJ死叉",
    "RSI超买",
    "RSI超卖",
    "RSI健康区间",
    "RSI高于50",
    "RSI低于30",
    "连续15分钟不破10.50元",
    "连续15分钟站稳10.50元",
)


def _stringify(text: Any) -> str:
    return str(text or "").strip()


def normalize_condition_text(text: Any) -> str:
    """Replace comparison synonyms so a later logical-OR split cannot tear them."""
    normalized = _stringify(text)
    if not normalized:
        return ""
    for phrase, replacement in _EQUIVALENT_COMPARISON_PHRASES:
        normalized = normalized.replace(phrase, replacement)

    def _collapse(match: re.Match[str]) -> str:
        left, right = match.group(1), match.group(2)
        return _SYNONYM_PREFERRED.get((left, right), right)

    # Repeat in case a clause contains more than one synonym pair.
    previous = None
    while previous != normalized:
        previous = normalized
        normalized = _SYNONYM_OR_RE.sub(_collapse, normalized)
    return normalized


def invalidation_clauses(text: Any) -> list[str]:
    """Split an invalidate_condition into leaf clauses.

    Comparison synonyms are normalized first. Real logical OR between two
    complete clauses still splits, as do "、" "；" ";" (invalidate mode).
    """
    normalized = normalize_condition_text(text)
    return [part.strip() for part in _INVALIDATE_SPLIT_RE.split(normalized) if part.strip()]


def trigger_clauses(text: Any) -> list[str]:
    """Split a trigger/confirm condition. Only explicit 或/或者 is OR."""
    normalized = normalize_condition_text(text)
    return [part.strip() for part in _CLAUSE_OR_RE.split(normalized) if part.strip()]


def close_exit_clause(text: Any) -> Optional[tuple[str, float]]:
    """Strict vocabulary shared with the close executor; unknown text is None.

    MA10拐头 is intentionally unrecognized: price_features has no ma10_prev
    equivalent, so the clause stays fail-closed.
    """
    raw = _stringify(text)
    if not raw:
        return None
    compact = raw.replace(" ", "")

    match = _CLOSE_MA_BREAK_RE.fullmatch(compact)
    if match:
        period = match.group(1)
        kind = {"10": "ma10_break", "20": "ma20_break", "60": "ma60_break"}[period]
        return kind, 0.0

    if _CLOSE_MA20_TURN_RE.fullmatch(compact):
        return "ma20_turn", 0.0

    # Recognized wording, but no ma10_prev feature exists — fail closed.
    if _CLOSE_MA10_TURN_RE.fullmatch(compact):
        return None

    match = _NEGATIVE_NEWS_RE.fullmatch(compact)
    if match:
        return "negative_news", float(match.group(1))

    match = _HOLDING_DAYS_RE.fullmatch(compact)
    if match:
        return "holding_days", float(match.group(1))

    if not re.search(r"(?i)MA\s*\d+", compact):
        match = _CLOSE_PRICE_RE.fullmatch(compact)
        if match:
            number = match.group(1) or match.group(2)
            return "close_price", float(number)
    return None


def parse_intraday_price_clause(text: Any) -> Optional[tuple[str, float]]:
    """Return ('lte'|'gte', number) for an explicit supported intraday price form."""
    compact = _stringify(text).replace(" ", "")
    if not compact:
        return None
    match = _INTRADAY_PRICE_OP_RE.fullmatch(compact)
    if match:
        op, number = match.group(1), float(match.group(2))
        if op in {"<=", "≤", "<"}:
            return "lte", number
        return "gte", number
    match = _INTRADAY_LTE_RE.fullmatch(compact) or _INTRADAY_BARE_BREAK_RE.fullmatch(compact)
    if match:
        return "lte", float(match.group(1))
    match = _INTRADAY_GTE_RE.fullmatch(compact) or _INTRADAY_STAND_RE.fullmatch(compact)
    if match:
        return "gte", float(match.group(1))
    return None


def looks_like_non_price_number(text: Any) -> bool:
    """True when a generic price-number parse would be a silent mis-parse (F2)."""
    cond = _stringify(text)
    if not cond:
        return False
    if any(hint in cond for hint in _NON_PRICE_HINTS):
        return True
    if "%" in cond or "％" in cond:
        return True
    # "N日" as a period (5日线 / 5个交易日), not as MA/均线 (handled elsewhere)
    # and not as part of a close-executor holding_days clause (already matched).
    if _N_DAY_RE.search(cond) and not _MA_TOKEN_RE.search(cond):
        return True
    return False


def has_explicit_price_context(text: Any) -> bool:
    cond = _stringify(text)
    markers = (
        "现价", "当前价", "股价", "价格", "price", "Price", "PRICE",
        "跌破", "失守", "低于", "高于", "站上", "突破", "升破", "上穿",
        "不低于", "不高于", "不超过", "回踩", "回调", "跌至", "低吸",
        "不及", "破位",
    )
    if any(marker in cond for marker in markers):
        return True
    if re.search(r"(?i)price\s*(?:<=|>=|<|>|≤|≥)", cond):
        return True
    return False


# ---------------------------------------------------------------------------
# Builders — generators must use these so text cannot drift from the parser
# ---------------------------------------------------------------------------

def build_ma_break(period: int = 20) -> str:
    if int(period) not in (10, 20, 60):
        raise ValueError(f"unsupported MA period for builder: {period}")
    return f"收盘跌破MA{int(period)}"


def build_ma_turn(period: int = 20) -> str:
    if int(period) != 20:
        raise ValueError("MA拐头 builder only supports MA20 (no prev-value feature for others)")
    return "MA20拐头"


def build_negative_news(score: float) -> str:
    value = float(score)
    rendered = f"{value:g}"
    return f"出现利空（≥{rendered}）即取消"


def build_holding_days(days: int) -> str:
    n = int(days)
    if n <= 0:
        raise ValueError("holding days must be a positive integer")
    return f"持有满{n}个交易日"


def build_close_price(price: float, *, stop: bool = False) -> str:
    value = float(price)
    if value <= 0:
        raise ValueError("close price threshold must be positive")
    rendered = f"{value:g}"
    suffix = "元止损" if stop else "元"
    return f"收盘跌破{rendered}{suffix}"


def build_invalidate_condition(clauses: Iterable[str]) -> str:
    parts = [_stringify(part) for part in clauses if _stringify(part)]
    return "或".join(parts)


def render_invalidate_rules(rules: Iterable[dict[str, Any]]) -> str:
    """Render structured {type, params} rules to display text. No migration."""
    clauses: list[str] = []
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        kind = str(rule.get("type") or rule.get("kind") or "").strip()
        params = rule.get("params") if isinstance(rule.get("params"), dict) else rule
        if kind == "ma20_break" or (kind == "ma_break" and int(params.get("period") or 20) == 20):
            clauses.append(build_ma_break(20))
        elif kind == "ma10_break" or (kind == "ma_break" and int(params.get("period") or 0) == 10):
            clauses.append(build_ma_break(10))
        elif kind == "ma60_break" or (kind == "ma_break" and int(params.get("period") or 0) == 60):
            clauses.append(build_ma_break(60))
        elif kind == "ma20_turn" or kind == "ma_turn":
            clauses.append(build_ma_turn(20))
        elif kind == "negative_news":
            clauses.append(build_negative_news(params.get("score") or params.get("threshold") or 0))
        elif kind == "holding_days":
            clauses.append(build_holding_days(int(params.get("days") or params.get("n") or 0)))
        elif kind == "close_price":
            clauses.append(
                build_close_price(
                    params.get("price") or params.get("threshold") or 0,
                    stop=bool(params.get("stop")),
                )
            )
        else:
            raise ValueError(f"unsupported invalidate rule type: {kind}")
    return build_invalidate_condition(clauses)


def supported_grammar_hint() -> str:
    """Text attached to admission failures and LLM prompts. Generated here only."""
    close_forms = (
        "收盘执行（仅收盘判定）："
        "收盘跌破/低于/收盘价跌破MA20；收盘跌破MA10；收盘跌破MA60；"
        "MA20拐头/MA20拐头向下；"
        "出现利空（≥N）即取消（可用 ≥ 或 >=，括号可全角/半角，N 后可加“分”；无数字的“出现利空即取消”不受理）；"
        "持有满N个交易日/持有满N日/最长持有N个交易日；"
        "收盘跌破N元/收盘跌破N元止损/收盘价≤N元/收盘价<=N元/收盘价低于N元。"
    )
    intra_forms = (
        "盘中执行：跌破N元、现价跌破/低于/≤/<=N元、price<=N、price>=N、价格<=N、"
        "现价高于N元、站上N元、突破N元、涨幅超过N%、跌幅超过N%、量比低于/高于N、"
        "MACD金叉/转强/翻红、MACD死叉、KDJ金叉、KDJ死叉、RSI超买/超卖/健康区间/高于N/低于N、"
        "连续N分钟不破/站稳N元。"
    )
    manual = (
        "公告/政策/订单/板块/大盘/指数/商品及任何叙事性证伪必须写入 thesis_invalidation，"
        "不得混入 invalidate_condition。复合条件请用“或”连接完整子句；"
        "“低于或跌破N元”“高于或达到N元”等比较同义语不是逻辑或。"
    )
    return close_forms + intra_forms + manual


def supported_grammar_prompt_block() -> str:
    examples = "、".join(SUPPORTED_GRAMMAR_EXAMPLES[:18])
    return (
        "invalidate_condition 只能写系统可机器判定的条件，必须符合下列语法："
        + supported_grammar_hint()
        + f" 示例：{examples}。"
        + "政策反转、公告取消、订单/业绩证伪等文字条件只能写入 thesis_invalidation，"
        "不能混入 invalidate_condition。"
    )


def generated_condition_issue(text: Any, *, mode: str = "invalidate") -> str:
    """Syntactic self-check for generated text. Empty string means OK.

    Does not evaluate market data. A clause is accepted if it is a known
    close-executor form or a recognized supported leaf (intraday price,
    percent change wording, volume-ratio wording, MACD/KDJ/RSI wording,
    or minute-confirm wording). Anything else fails closed.
    """
    condition = _stringify(text)
    if not condition:
        return "缺少可机器判定的失效条件"
    clauses = invalidation_clauses(condition) if mode == "invalidate" else trigger_clauses(condition)
    for clause in clauses:
        if close_exit_clause(clause) is not None:
            continue
        issue = unsupported_leaf_reason(clause)
        if issue:
            return issue
    return ""


_MINUTE_CONFIRM_RE = re.compile(
    r"^\s*(?:连续)?\d+(?:\s*/\s*\d+)?\s*分钟\s*"
    r"(?:不破|企稳|站稳)(?:\s*\d+(?:\.\d+)?\s*(?:元)?)?"
    r"(?:\s*并\s*(?:重新站上|重新收复|站回|收复)\s*\d+(?:\.\d+)?\s*(?:元)?)?\s*$"
)
_PCT_MOVE_RE = re.compile(r"(?:涨幅|跌幅).{0,12}\d")
_VOLUME_RATIO_RE = re.compile(r"(?:量比|放量|量能|成交量).{0,16}\d|(?:量比|放量)")
_TECH_RE = re.compile(
    r"(?i)(?:MACD|KDJ|RSI).{0,16}(?:金叉|死叉|转强|翻红|超买|超卖|健康区间|高于|低于)|"
    r"(?:金叉|死叉)"
)


def unsupported_leaf_reason(clause: Any) -> str:
    """Return a reason if this leaf is not a supported executable form."""
    text = _stringify(clause)
    if not text:
        return "缺少明确条件"
    if close_exit_clause(text) is not None:
        return ""
    if parse_intraday_price_clause(text) is not None:
        return ""
    if _MINUTE_CONFIRM_RE.fullmatch(text):
        return ""
    if _PCT_MOVE_RE.search(text) and _PCT_RE.search(text):
        return ""
    if _VOLUME_RATIO_RE.search(text):
        return ""
    if _TECH_RE.search(text):
        return ""
    # Existing supported forms that are slightly broader than the tight
    # intraday regex (e.g. "现价不低于10元", "跌破 9 元" already covered,
    # "涨幅超过2%", leftover spaces already stripped in compact regexes).
    if looks_like_non_price_number(text):
        return f"条件不含受支持的显式模式，且含非价格数字语义，不能当作现价比较：{text[:60]}"
    if _MA_TOKEN_RE.search(text):
        return f"均线条件不受支持或缺少对应特征，不能执行：{text[:60]}"
    # Tier 2 listing — still unparseable for execution
    for kind, pattern in _TIER2_PATTERNS:
        if pattern.search(text):
            return f"条件属于尚未开放执行的类别（{kind}），保持人工审核：{text[:60]}"
    if any(hint in text for hint in NON_MACHINE_EVENT_HINTS):
        return f"条件包含事件/基本面语义，不能作为自动成交条件：{text[:60]}"
    if any(hint in text for hint in EXTERNAL_MARKET_HINTS) or any(
        marker in text for marker in ("市场", "大盘", "板块", "行业", "指数")
    ):
        return f"条件依赖市场/板块/外部数据，暂不能按个股行情自动判定：{text[:60]}"
    if not has_explicit_price_context(text):
        return f"条件缺少明确价格上下文，不能当作现价比较：{text[:60]}"
    return f"条件暂无法机器判定：{text[:60]}"


def classify_clause(text: Any) -> dict[str, Any]:
    """Canonical classification for dry-run / reporting. Never executes."""
    raw = _stringify(text)
    parsed = close_exit_clause(raw)
    if parsed is not None:
        kind, threshold = parsed
        return {
            "clause": raw,
            "tier": 1,
            "kind": kind,
            "threshold": threshold,
            "parseable": True,
            "reason": "",
            "executor": "close",
        }
    intra = parse_intraday_price_clause(raw)
    if intra is not None:
        direction, threshold = intra
        return {
            "clause": raw,
            "tier": 1,
            "kind": f"intraday_price_{direction}",
            "threshold": threshold,
            "parseable": True,
            "reason": "",
            "executor": "intraday",
        }
    if _MINUTE_CONFIRM_RE.fullmatch(raw):
        return {
            "clause": raw,
            "tier": 1,
            "kind": "minute_confirm",
            "threshold": 0.0,
            "parseable": True,
            "reason": "",
            "executor": "intraday",
        }
    if _PCT_MOVE_RE.search(raw) and _PCT_RE.search(raw):
        kind = "pct_up" if "涨幅" in raw else "pct_down"
        return {
            "clause": raw,
            "tier": 1,
            "kind": kind,
            "threshold": float(_PCT_RE.search(raw).group(1)),
            "parseable": True,
            "reason": "",
            "executor": "intraday",
        }
    if re.search(r"(?i)MACD.*死叉|死叉.*MACD", raw) or raw.replace(" ", "").upper() == "MACD死叉":
        return {
            "clause": raw, "tier": 1, "kind": "macd_death_cross",
            "threshold": 0.0, "parseable": True, "reason": "", "executor": "intraday",
        }
    if re.search(r"(?i)MACD.*(?:金叉|转强|翻红)", raw):
        return {
            "clause": raw, "tier": 1, "kind": "macd_golden_cross",
            "threshold": 0.0, "parseable": True, "reason": "", "executor": "intraday",
        }
    if re.search(r"(?i)KDJ.*死叉|死叉.*KDJ", raw) or raw.replace(" ", "").upper() == "KDJ死叉":
        return {
            "clause": raw, "tier": 1, "kind": "kdj_death_cross",
            "threshold": 0.0, "parseable": True, "reason": "", "executor": "intraday",
        }
    if re.search(r"(?i)KDJ.*金叉", raw):
        return {
            "clause": raw, "tier": 1, "kind": "kdj_golden_cross",
            "threshold": 0.0, "parseable": True, "reason": "", "executor": "intraday",
        }
    if "RSI" in raw.upper():
        return {
            "clause": raw, "tier": 1, "kind": "rsi",
            "threshold": 0.0, "parseable": True, "reason": "", "executor": "intraday",
        }
    for kind, pattern in _TIER2_PATTERNS:
        if pattern.search(raw):
            return {
                "clause": raw,
                "tier": 2,
                "kind": kind,
                "threshold": 0.0,
                "parseable": False,
                "reason": f"条件属于尚未开放执行的类别（{kind}），保持人工审核",
                "executor": "none",
            }
    if any(hint in raw for hint in NON_MACHINE_EVENT_HINTS) or any(
        hint in raw for hint in EXTERNAL_MARKET_HINTS
    ) or any(marker in raw for marker in ("市场", "大盘", "板块", "行业", "指数")):
        return {
            "clause": raw,
            "tier": 3,
            "kind": "manual_narrative",
            "threshold": 0.0,
            "parseable": False,
            "reason": "事件/基本面/外部市场条件，仅供人工审核",
            "executor": "none",
        }
    if _VOLUME_RATIO_RE.search(raw) and not any(k in raw for k in ("放量下跌", "放量跌破", "成交额放大")):
        return {
            "clause": raw, "tier": 1, "kind": "volume_ratio",
            "threshold": 0.0, "parseable": True, "reason": "", "executor": "intraday",
        }
    reason = unsupported_leaf_reason(raw) or f"条件暂无法机器判定：{raw[:60]}"
    return {
        "clause": raw,
        "tier": 0,
        "kind": "unparseable",
        "threshold": 0.0,
        "parseable": False,
        "reason": reason,
        "executor": "none",
    }


# Backwards-compatible aliases used by existing call sites after the move.
_EQUIVALENT_COMPARISON_PHRASES_PUBLIC = _EQUIVALENT_COMPARISON_PHRASES
