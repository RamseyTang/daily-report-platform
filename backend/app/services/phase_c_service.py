"""
Phase C：收盘后自动复盘服务

每个交易日 15:30 后由用户手动触发或 cron 调用：
  Step 1：触发 outcome 回填（pnl_1d 现在能算了）
  Step 2：用 SQL 算"客观指标"：板块兑现度 / 持仓盈亏 / 推荐价格漂移
  Step 3：分区 AI 调用生成 tracking_review / live_review / integration_thoughts
  Step 4：upsert 到 DailyRetrospect 表（同日重跑覆盖）
  Step 5：可选钉钉推送

设计原则：
- 完全基于已落库数据（不调外部接口、不重跑评分）
- 分区 AI 调用：持仓追踪 / 实盘运营 / 联动思考互相隔离，避免串区
- date 唯一约束：同日重复触发自动 upsert，无副作用
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Optional, Dict, List

from sqlalchemy.orm import Session
from sqlalchemy import func, desc, or_

from app.database import SessionLocal
from app.models.daily_retrospect import DailyRetrospect
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.post_exit_outcome import PostExitOutcome
from app.models.stock_analysis import Recommendation
from app.models.snapshot import StockSnapshot, DailyIndex
from app.models.analysis import AnalyzedNews, AnalysisRun
from app.models.position import Position
from app.models.live_trading import LiveAccount, LiveAdvice, LiveTrade
from app.utils.legacy_bridge import init_legacy_path
from app.utils.time_utils import local_now, local_today
from app.utils.trading_dates import market_snapshot_date_for_run
from app.services.daily_kline_sync import get_daily_kline_sync_status_for_date
from app.services.operational_health import load_operational_health

logger = logging.getLogger(__name__)


def positions_as_of(db: Session, target_date: date) -> list[Position]:
    """Return tracker positions that existed on *target_date*.

    Current `positions.status` is useful for the live board, but Phase C reviews
    historical trading days. A position opened after target_date or closed before
    target_date must not affect that day's retrospective.
    """
    rows = (
        db.query(Position)
          .filter(Position.entry_date.isnot(None))
          .filter(Position.entry_date <= target_date)
          .filter((Position.exit_date.is_(None)) | (Position.exit_date >= target_date))
          .all()
    )
    return rows


def find_review_run(db: Session, review_date: date) -> Optional[AnalysisRun]:
    """Pick the latest completed run whose market data belongs to *review_date*.

    ponytail: keep one selector here so phase_c/manual paths stop re-implementing
    weekend/holiday lookup differently.
    """
    return (
        db.query(AnalysisRun)
          .filter(AnalysisRun.status == "completed")
          .filter(or_(
              AnalysisRun.market_snapshot_date == review_date,
              AnalysisRun.run_date == review_date,
          ))
          .order_by(desc(AnalysisRun.id))
          .first()
    )


def _position_review_items(db: Session, target_date: date) -> list[dict]:
    snap_today = {
        s.code: (
            float(s.price) if s.price is not None else None,
            float(s.change_pct) if s.change_pct is not None else None,
        )
        for s in db.query(StockSnapshot).filter(StockSnapshot.date == target_date).all()
    }
    items = []
    for p in positions_as_of(db, target_date):
        price, chg = snap_today.get(p.code, (None, None))
        pnl = None
        if price is not None and p.entry_price:
            try:
                pnl = round((float(price) - float(p.entry_price)) / float(p.entry_price) * 100.0, 2)
            except (TypeError, ValueError, ZeroDivisionError):
                pnl = None
        items.append({
            "code": p.code,
            "name": p.name,
            "price": price,
            "today_chg": chg,
            "unrealized_pnl": pnl,
            "sector": p.sector or "",
            "entry_date": str(p.entry_date) if p.entry_date else "",
            "exit_date": str(p.exit_date) if p.exit_date else "",
            "entry_price": p.entry_price,
            "position_size": p.position_size,
            "status_on_review_date": "closed_on_review_date" if p.exit_date == target_date else "open_on_review_date",
            "snapshot_missing": chg is None,
        })
    return items

# ──────────────────────────────────────────────────────────
# Prompt 模板（拆分为 SYSTEM 静态 + USER 动态，命中 prompt cache）
# ──────────────────────────────────────────────────────────
SYSTEM_RETROSPECT = """你是 A 股投资复盘专家。根据用户给出的"复盘日期"和客观数据，
评估当时的判断对错并展望下一交易日，输出一份结构化复盘。

【日期语义重要】用户会在 USER 中给出三类时间信号：
- review_date: 实际复盘的"交易日"——这一天有真实收盘数据，所有指标都基于这天
- run_date:    用户触发本次复盘的当前日期（可能 = review_date，也可能不是）
- mode:
    "trading_day"     → run_date 本身就是交易日（最常见，正常日内复盘）
    "weekend_or_holiday" → run_date 是周末/假日；review_date 是上一个交易日（消化周末新闻 + 节后开盘准备）

【根据 mode 切换语气】
- trading_day:        verdict 第一句固定 "判断方向：✓正确 / ✗错误 / ⚠部分"
- weekend_or_holiday: verdict 第一句固定 "回顾 {review_date} 表现 + 节假后展望"，不要写"今天判断对错"

【复盘分区 - 重要】
你必须把复盘拆成 3 个互相独立但能互相引用的部分：
- tracking_review：复盘「持仓追踪 / 每日推荐」是否判断正确，依据是 USER 里的持仓追踪推荐、买入推荐、当前持仓表现；
- live_review：复盘「实盘运营 LiveAdvice」是否执行合理，依据是 USER 里的实盘建议动作、仓位约束、收盘后验证；
- integration_thoughts：思考「持仓追踪推荐对实盘运营是否被采纳、为何采纳/未采纳、下一次如何提高参考度」。

【强制约束】
1. 所有指标都基于 review_date 当日的客观数据，不要编造；
2. tracking_review.lessons 与 live_review.lessons 各至少 1 条——即使整体判断对了，也要找出可以做得更好的细节；
3. tracking_review.tomorrow_focus 与 live_review.tomorrow_focus 不要写"大盘怎么样"的空话，要具体到事件/数据/板块；
   对 weekend_or_holiday，"明日"指的是节后第一个交易日；
4. 板块兑现度有两个视角：
   - 「全市场」= 该板块在全市场所有股票的涨跌均值（客观市场判断对错）
   - 「持仓」= 我们持仓里该板块标的的均值（受配置影响，可能样本极少甚至 0）
   评估"判断对错"时**优先看全市场**；持仓视角是观察"我的钱有没有踩准节奏"。
   全市场涨而持仓跌 → 选股或时机问题，不是判断错；
   全市场也跌 → AI 判断方向错。

【链式自学习 - 重要】
USER 中可能含『前一次复盘要点』段：
- 如果**有**前一次复盘，tracking_review.highlights 第 1-2 条**必须**评估"前次 tomorrow_focus 的兑现度"，
  例如："4/30 关注的'宁德 Q1 季报'已披露，营收符合预期但毛利率低于一致预期 → 半验证"。
  允许的兑现度词：✓兑现 / ⚠半验证 / ✗未兑现 / ⏳未到期。
- tracking_review.lessons 至少 1 条**必须**挂钩"前次反思是否已修正"，例如：
  "4/30 反思'追高新能源车'，今日仍未规避 → 同样错误重复了"
  或者 "4/30 反思'空仓过度保守'，今日已加仓 0.5 仓 → 已修正"。
- 如果**没有**前一次复盘（首次或长间隔），各分区正常写就行，不要硬凑。

请严格按以下 JSON 格式返回，不要任何额外文字：
{
  "verdict": "总判断（≤80字，第一句按 mode 规则）",
  "tracking_review": {
    "verdict": "持仓追踪/每日推荐复盘结论（≤80字）",
    "highlights": [
      "持仓追踪亮点 1（如有前次复盘，第 1 条以『前次关注X：✓兑现/...』开头）",
      "持仓追踪亮点 2"
    ],
    "lessons": [
      "持仓追踪反思 1（如有前次复盘，至少 1 条挂钩『前次反思 X 是否已修正』）"
    ],
    "tomorrow_focus": [
      "下一交易日持仓追踪关注 1（≤40字）",
      "下一交易日持仓追踪关注 2"
    ]
  },
  "live_review": {
    "verdict": "实盘运营复盘结论（≤80字）",
    "highlights": [
      "实盘运营亮点 1",
      "实盘运营亮点 2"
    ],
    "lessons": [
      "实盘运营反思 1"
    ],
    "tomorrow_focus": [
      "下一交易日实盘运营关注 1（≤40字）",
      "下一交易日实盘运营关注 2"
    ]
  },
  "integration_thoughts": [
    "持仓追踪推荐被实盘采纳/未采纳的原因与下一步改进（1-3条）"
  ]
}

每个 review 的 highlights 2-4 条，lessons 1-3 条，tomorrow_focus 2-3 条；integration_thoughts 1-3 条。
"""

USER_RETROSPECT = """【时间信号】
- run_date: {run_date}（用户触发本次复盘的当前日期）
- review_date: {review_date}（实际有收盘数据的交易日，所有指标都基于这天）
- mode: {mode}
{mode_explain}

【前一次复盘要点（链式自学习参考）】
{previous_retrospect}

【{review_date} 大盘】
{indices_text}

【{review_date} 高价值新闻评分】（≥{high_th} 分）
{news_text}

【板块兑现度】（双视角；判断对错以"全市场"为准，"持仓"反映个人配置）
{sector_text}

【{review_date} 持仓追踪 / 每日推荐复盘材料】（tracker 的 hold/reduce/sell/buy 结论与收盘验证）
{rec_text}

【{review_date} 实盘运营复盘材料】（早盘 LiveAdvice.actions vs 当日实际市场表现）
{advice_text}

【当前持仓在 {review_date} 的表现】
{position_text}
"""

SYSTEM_RETROSPECT_TRACKING = """你是 A 股持仓追踪复盘专家。只复盘「持仓追踪 / 每日推荐」模块。

【数据边界】
- 允许使用：大盘、高价值新闻、板块兑现度、持仓追踪推荐材料、当前持仓表现、前一次持仓追踪复盘。
- 禁止使用：实盘运营 LiveAdvice 的动作、账户现金、实盘策略思路。
- 不要评价实盘是否采纳，也不要写“实盘运营”相关结论；那属于 integration_thoughts。

请严格按 JSON 返回，不要额外文字：
{
  "verdict": "持仓追踪复盘结论（≤80字）",
  "highlights": ["亮点 1", "亮点 2"],
  "lessons": ["反思 1"],
  "tomorrow_focus": ["下一交易日持仓追踪关注 1", "下一交易日持仓追踪关注 2"],
  "feedback_evaluation": [
    {"source_type": "tomorrow_focus", "source_index": 1, "status": "fulfilled", "evidence": "本日可核验事实"},
    {"source_type": "lesson", "source_index": 1, "status": "corrected", "evidence": "本日行为或结果证据"}
  ]
}

highlights 2-4 条，lessons 1-3 条，tomorrow_focus 2-3 条。
如果前一次复盘提供了 [F1..] / [L1..] 编号，feedback_evaluation 必须逐条返回：
- tomorrow_focus 状态只能是 fulfilled / partial / missed / pending / not_observable；
- lesson 状态只能是 corrected / partial / repeated / pending / not_observable；
- evidence 只能引用本轮输入中的客观事实。没有前次项目时返回空数组。
"""

USER_RETROSPECT_TRACKING = """【时间信号】
- run_date: {run_date}
- review_date: {review_date}
- mode: {mode}
{mode_explain}

【本轮数据源健康摘要】
{source_health_text}
数据源异常、缺失或低信任仅代表证据不足，不得补成中性结论；复盘中应明确其对判断的限制。

【前一次持仓追踪复盘要点】
{previous_retrospect}

【{review_date} 大盘】
{indices_text}

【{review_date} 高价值新闻评分】（≥{high_th} 分）
{news_text}

【板块兑现度】（双视角；判断对错以"全市场"为准，"持仓"反映个人配置）
{sector_text}

【{review_date} 持仓追踪 / 每日推荐复盘材料】（tracker 的 hold/reduce/sell/buy 结论与收盘验证）
{rec_text}

【{review_date} 卖后复盘材料】（仅 tracker closed；用于复核止损线/卖点，不代表实盘账户）
{post_exit_text}

【当前持仓在 {review_date} 的表现】
{position_text}
"""

SYSTEM_RETROSPECT_LIVE = """你是 A 股实盘运营复盘专家。只复盘「实盘运营 LiveAdvice」模块。

【数据边界】
- 允许使用：大盘、高价值新闻、实盘运营策略/建议/实际成交材料、前一次实盘运营复盘。
- 禁止使用：持仓追踪推荐材料、当前持仓表现、tracker 的 hold/reduce/sell/buy 分桶。
- 禁止评价非实盘持仓标的；如果某股票不在实盘持仓或 LiveAdvice.actions 中，不要写入 live_review。
- 如果实盘材料里没有某个动作或标的，不要从 tracker/持仓里补；只能写“实盘建议未覆盖/未执行”。
- 不要评价 tracker 推荐是否正确；只评价 LiveAdvice 自身的动作、连续性、风险控制与执行约束。
- 如果输入含账户“strategy_profile”，必须区分长线底仓与 T 仓：只把扣除可见费用/滑点后完成闭环的价差计为有效 T；单纯补仓不能写成已经降低成本，卖出也不能因短期盈利而忽略底仓下限。

请严格按 JSON 返回，不要额外文字：
{
  "verdict": "实盘运营复盘结论（≤80字）",
  "highlights": ["亮点 1", "亮点 2"],
  "lessons": ["反思 1"],
  "tomorrow_focus": ["下一交易日实盘运营关注 1", "下一交易日实盘运营关注 2"],
  "feedback_evaluation": [
    {"source_type": "tomorrow_focus", "source_index": 1, "status": "fulfilled", "evidence": "本日可核验事实"},
    {"source_type": "lesson", "source_index": 1, "status": "corrected", "evidence": "本日行为或结果证据"}
  ]
}

highlights 2-4 条，lessons 1-3 条，tomorrow_focus 2-3 条。
如果前一次复盘提供了 [F1..] / [L1..] 编号，feedback_evaluation 必须逐条返回：
- tomorrow_focus 状态只能是 fulfilled / partial / missed / pending / not_observable；
- lesson 状态只能是 corrected / partial / repeated / pending / not_observable；
- evidence 只能引用本轮输入中的客观事实。没有前次项目时返回空数组。
"""

USER_RETROSPECT_LIVE = """【时间信号】
- run_date: {run_date}
- review_date: {review_date}
- mode: {mode}
{mode_explain}

【本轮数据源健康摘要】
{source_health_text}
数据源异常、缺失或低信任仅代表证据不足，不得补成中性结论；复盘中应明确其对判断的限制。

【前一次实盘运营复盘要点】
{previous_retrospect}

【{review_date} 大盘】
{indices_text}

【{review_date} 实盘运营复盘材料】（账户策略 / LiveAdvice / 当日实际成交）
{advice_text}

【{review_date} 卖后复盘材料】（仅 live_trade；用于复核实盘卖出时点）
{post_exit_text}
"""

SYSTEM_RETROSPECT_INTEGRATION = """你是 A 股复盘协调员。只输出「持仓追踪 → 实盘运营」的联动思考。

【数据边界】
- 这里才允许同时比较 tracking_review 与 live_review。
- 重点回答：实盘运营是否参考了持仓追踪推荐？未参考的原因是现金、仓位、风险、时点变化，还是执行遗漏？
- 不要把联动结论写回 tracking_review 或 live_review。

请严格按 JSON 返回，不要额外文字：
{
  "integration_thoughts": [
    "联动思考 1（≤80字）",
    "联动思考 2"
  ]
}

integration_thoughts 1-3 条。
"""

USER_RETROSPECT_INTEGRATION = """【时间信号】
- run_date: {run_date}
- review_date: {review_date}
- mode: {mode}

【持仓追踪复盘结果】
{tracking_review}

【实盘运营复盘结果】
{live_review}

【持仓追踪原始摘要】
{rec_text}

【实盘运营原始摘要】
{advice_text}
"""


def _as_text_list(value, limit: int = 0) -> list[str]:
    """把 AI 可能返回的 str/list/None 统一成干净的 list[str]。"""
    if isinstance(value, list):
        items = [str(x).strip() for x in value if str(x or "").strip()]
    elif isinstance(value, str) and value.strip():
        items = [value.strip()]
    else:
        items = []
    return items[:limit] if limit and len(items) > limit else items


def _normalize_feedback_evaluation(value, previous_summary: Optional[dict] = None) -> list[dict]:
    """Normalize model feedback and bind it to server-owned previous-review text."""
    raw_items = value if isinstance(value, list) else []
    normalized = {}
    source_aliases = {
        "focus": "tomorrow_focus",
        "tomorrow_focus": "tomorrow_focus",
        "lesson": "lesson",
        "lessons": "lesson",
    }
    allowed = {
        "tomorrow_focus": {"fulfilled", "partial", "missed", "pending", "not_observable"},
        "lesson": {"corrected", "partial", "repeated", "pending", "not_observable"},
    }
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        source_type = source_aliases.get(str(item.get("source_type") or "").strip().lower())
        try:
            source_index = int(item.get("source_index") or 0)
        except (TypeError, ValueError):
            source_index = 0
        status = str(item.get("status") or "").strip().lower()
        if not source_type or source_index < 1 or status not in allowed[source_type]:
            continue
        normalized[(source_type, source_index)] = {
            "source_type": source_type,
            "source_index": source_index,
            "status": status,
            "evidence": str(item.get("evidence") or "").strip()[:300],
        }

    # Without server context this is an intermediate parse. Binding happens
    # after the exact previous-review summary is known.
    if previous_summary is None:
        return list(normalized.values())

    previous_summary = previous_summary if isinstance(previous_summary, dict) else {}
    if previous_summary.get("missing_section"):
        return []
    source_date = str(previous_summary.get("date") or "")
    sources = (
        ("tomorrow_focus", _as_text_list(previous_summary.get("tomorrow_focus"))),
        ("lesson", _as_text_list(previous_summary.get("lessons"))),
    )
    bound = []
    for source_type, texts in sources:
        for source_index, source_text in enumerate(texts[:3], 1):
            item = normalized.get((source_type, source_index)) or {
                "source_type": source_type,
                "source_index": source_index,
                "status": "not_observable",
                "evidence": "本轮未提供结构化评估",
            }
            bound.append({
                **item,
                "source_date": source_date,
                "source_text": source_text[:300],
            })
    return bound


def _normalize_review_section(value, previous_summary: Optional[dict] = None) -> dict:
    """兼容 AI 偶发缺字段，统一成前端可直接消费的分区复盘结构。"""
    if not isinstance(value, dict):
        value = {}
    return {
        "verdict": str(value.get("verdict") or "").strip(),
        "highlights": _as_text_list(value.get("highlights"), 4),
        "lessons": _as_text_list(value.get("lessons"), 3),
        "tomorrow_focus": _as_text_list(value.get("tomorrow_focus"), 3),
        "feedback_evaluation": _normalize_feedback_evaluation(
            value.get("feedback_evaluation"), previous_summary,
        ),
    }


def _extract_retrospect_sections(parsed: dict) -> dict:
    """从新 schema 中提取「持仓追踪 / 实盘运营 / 联动思考」分区。"""
    tracking = _normalize_review_section(parsed.get("tracking_review"))
    live = _normalize_review_section(parsed.get("live_review"))
    integration = _as_text_list(
        parsed.get("integration_thoughts")
        or parsed.get("integration")
        or parsed.get("bridge_thoughts"),
        3,
    )
    sections = {
        "tracking_review": tracking,
        "live_review": live,
        "integration_thoughts": integration,
    }
    has_split = any(tracking.values()) or any(live.values()) or bool(integration)
    return sections if has_split else {}


def _prefixed(items: list[str], prefix: str) -> list[str]:
    return [f"{prefix}：{x}" for x in items if str(x or "").strip()]


def _derive_legacy_fields(parsed: dict, sections: dict) -> tuple[str, list[str], list[str], list[str]]:
    """保持 DailyRetrospect 旧四段字段可用，同时让新分区信息不丢失。"""
    verdict = str(parsed.get("verdict") or "").strip()
    highlights = _as_text_list(parsed.get("highlights"), 5)
    lessons = _as_text_list(parsed.get("lessons"), 5)
    tomorrow_focus = _as_text_list(parsed.get("tomorrow_focus"), 5)

    tracking = sections.get("tracking_review") or {}
    live = sections.get("live_review") or {}
    integration = sections.get("integration_thoughts") or []

    if not verdict:
        t_v = tracking.get("verdict") or ""
        l_v = live.get("verdict") or ""
        verdict = "；".join([x for x in (t_v, l_v) if x])[:160]
    if not highlights:
        highlights = (
            _prefixed(tracking.get("highlights") or [], "持仓追踪")
            + _prefixed(live.get("highlights") or [], "实盘运营")
        )[:5]
    if not lessons:
        lessons = (
            _prefixed(tracking.get("lessons") or [], "持仓追踪")
            + _prefixed(live.get("lessons") or [], "实盘运营")
            + _prefixed(integration, "联动思考")
        )[:5]
    if not tomorrow_focus:
        tomorrow_focus = (
            _prefixed(tracking.get("tomorrow_focus") or [], "持仓追踪")
            + _prefixed(live.get("tomorrow_focus") or [], "实盘运营")
        )[:5]
    return verdict, highlights, lessons, tomorrow_focus


def _parse_review_section(raw: str, *, label: str) -> dict:
    init_legacy_path()
    from utils.json_parser import safe_json
    parsed = safe_json(raw or "", {}, prefer="object")
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{label} AI 响应不是 dict: {type(parsed).__name__}")
    section = _normalize_review_section(parsed)
    if not section["verdict"] or not section["lessons"] or not section["tomorrow_focus"]:
        logger.warning(
            f"[phase-c] {label} 输出字段不完整: "
            f"verdict={bool(section['verdict'])} lessons={len(section['lessons'])} "
            f"tomorrow_focus={len(section['tomorrow_focus'])}"
        )
    return section


def _missing_review_section_fields(section: dict) -> list[str]:
    missing = []
    if not section.get("verdict"):
        missing.append("verdict")
    if not section.get("lessons"):
        missing.append("lessons")
    if not section.get("tomorrow_focus"):
        missing.append("tomorrow_focus")
    return missing


def _repair_review_section_if_missing(
    section: dict,
    *,
    label: str,
    original_prompt: str,
    system: str,
    stage: str,
) -> dict:
    """缺核心字段时做一次短修复，避免截断后静默保存半截复盘。"""
    missing = _missing_review_section_fields(section)
    if not missing:
        return section

    repair_prompt = (
        f"上一次「{label}」JSON 输出缺少字段：{', '.join(missing)}。\n"
        "请基于同一份输入重新返回一份完整、精简的 JSON，只返回 JSON，不要额外解释。\n"
        "要求：verdict ≤80字；highlights 2条；lessons 1-2条；tomorrow_focus 2条。\n\n"
        "【已有不完整 JSON】\n"
        f"{json.dumps(section, ensure_ascii=False)}\n\n"
        "【原始输入节选】\n"
        f"{str(original_prompt or '')[:6000]}"
    )
    try:
        raw_repair, _ = _call_retrospect_ai(
            repair_prompt,
            system=system,
            max_tokens=900,
            stage=f"{stage}_repair",
        )
        repaired = _parse_review_section(raw_repair, label=f"{label}修复")
        if not _missing_review_section_fields(repaired):
            logger.info(f"[phase-c] {label} 缺字段已通过 compact repair 修复")
            return repaired
        logger.warning(
            f"[phase-c] {label} compact repair 后仍缺字段: "
            f"{_missing_review_section_fields(repaired)}"
        )
        return repaired
    except Exception as e:
        logger.warning(f"[phase-c] {label} compact repair 失败: {e}")
        return section


def _parse_integration_thoughts(raw: str) -> list[str]:
    init_legacy_path()
    from utils.json_parser import safe_json
    parsed = safe_json(raw or "", {}, prefer="object")
    if isinstance(parsed, dict):
        return _as_text_list(
            parsed.get("integration_thoughts")
            or parsed.get("thoughts")
            or parsed.get("items"),
            3,
        )
    if isinstance(parsed, list):
        return _as_text_list(parsed, 3)
    return []


def _filter_live_strategy_notes(notes: str) -> str:
    """实盘复盘只保留实盘自身思路，去掉 tracker/候选池引用句。

    LiveAdvice 为了生成动作会参考 tracker，所以 strategy_notes 里可能写
    “追踪候选不采纳”等内容。Phase C 的 live_review 不能再把这些当成
    实盘运营本体复盘，否则会重新串区；联动思考会单独处理两者关系。
    """
    text = str(notes or "").strip()
    if not text:
        return ""
    blocked = (
        "tracker", "Tracker", "持仓追踪", "追踪候选", "今日追踪",
        "推荐候选", "买入候选", "buy候选", "buy 候选",
        "tracker参考度", "参考度", "采纳", "不采纳", "未采纳",
    )
    parts: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in "。；;\n":
            part = buf.strip(" \n；;")
            if part and not any(k in part for k in blocked):
                parts.append(part.rstrip("。") + "。")
            buf = ""
    tail = buf.strip(" \n；;")
    if tail and not any(k in tail for k in blocked):
        parts.append(tail)
    return "".join(parts)[:240]


def _compose_overall_verdict(
    tracking_review: dict,
    live_review: dict,
    *,
    mode: str,
    run_date: date,
    review_date: date,
) -> str:
    if mode == "weekend_or_holiday" and run_date != review_date:
        prefix = f"回顾 {review_date} 表现 + 节假后展望"
    else:
        prefix = "判断方向：⚠部分"
    tracking_v = (tracking_review.get("verdict") or "持仓追踪无明确结论").strip()
    live_v = (live_review.get("verdict") or "实盘运营无明确结论").strip()
    return f"{prefix}。持仓追踪：{tracking_v}；实盘运营：{live_v}"[:220]


_REVIEW_HEALTH_SECTIONS = (
    "news_sources",
    "market_data",
    "macro",
    "candidate_factors",
)


def _source_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        source = str(row.get("source") or "unknown")
        counts[source] = counts.get(source, 0) + 1
    return counts


def _valid_health_rows(
    rows: Any,
    *,
    label: str,
    required_fields: tuple[str, ...] = (),
    require_one_of: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Reject malformed persisted source-health rows instead of trusting a non-empty list."""
    if not isinstance(rows, list):
        return None, f"{label}缺少有效列表，未将其解释为正常"
    if not rows:
        return [], f"{label}为空，未将其解释为正常"
    invalid_count = 0
    for row in rows:
        if not isinstance(row, dict):
            invalid_count += 1
            continue
        if any(not str(row.get(field) or "").strip() for field in required_fields):
            invalid_count += 1
            continue
        if require_one_of and not any(str(row.get(field) or "").strip() for field in require_one_of):
            invalid_count += 1
    if invalid_count:
        return None, f"{label}存在 {invalid_count} 条格式异常记录，未将其解释为正常"
    return rows, None


def _valid_macro_value(value: Any, key: str) -> bool:
    if not isinstance(value, dict) or not value.get("date"):
        return False
    if key in {"cpi", "ppi"}:
        return value.get("value") is not None
    if key == "pmi":
        return value.get("manufacturing") is not None or value.get("services") is not None
    return value.get("1y_lpr") is not None or value.get("5y_lpr") is not None


def _health_record_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _review_source_health(
    db: Session, review_date: date, run_id: Optional[int],
) -> tuple[dict[str, Any], list[str]]:
    """Summarize only health evidence recorded by the reviewed pipeline run."""
    persisted = load_operational_health()
    warnings: list[str] = []
    values: dict[str, dict[str, Any] | None] = {}
    record_run_ids: dict[str, Any] = {}
    recorded_at: dict[str, str] = {}
    stale_sections: list[str] = []
    reviewed_run = db.get(AnalysisRun, run_id) if run_id is not None else None
    run_started_at = reviewed_run.started_at if reviewed_run else None
    run_completed_at = reviewed_run.completed_at if reviewed_run else None
    now = local_now()

    for section in _REVIEW_HEALTH_SECTIONS:
        record = persisted.get(section)
        record = record if isinstance(record, dict) else {}
        recorded_run_id = record.get("run_id")
        record_run_ids[section] = recorded_run_id
        recorded_at[section] = str(record.get("recorded_at") or "")
        if run_id is None or recorded_run_id != run_id:
            stale_sections.append(section)
            values[section] = None
            warnings.append(
                f"{section} 健康记录不属于当前 run_id={run_id}，未作为本次复盘输入"
            )
            continue
        observed_at = _health_record_time(record.get("recorded_at"))
        if (
            observed_at is None
            or run_started_at is None
            or run_completed_at is None
            or observed_at < run_started_at
            or observed_at > run_completed_at
            or observed_at > now
        ):
            stale_sections.append(section)
            values[section] = None
            warnings.append(
                f"{section} 健康记录时间无效或不在当前 run 生命周期内，未作为本次复盘输入"
            )
            continue
        value = record.get("value")
        if not isinstance(value, dict):
            values[section] = None
            warnings.append(f"{section} 健康记录为空，未填充中性值")
            continue
        values[section] = value

    news = values["news_sources"]
    channels, channel_warning = _valid_health_rows(
        news.get("channels") if news else None,
        label="新闻源健康记录 channels",
        required_fields=("status",),
        require_one_of=("name", "source"),
    )
    bad_news_sources = []
    if channels is not None:
        for row in channels:
            if row.get("status") in {"ok", "disabled", "reachable_no_new"}:
                continue
            bad_news_sources.append({
                "name": str(row.get("name") or row.get("source") or "unknown"),
                "status": str(row.get("status") or "unknown"),
                "reason": str(row.get("reason") or row.get("error") or row.get("message") or ""),
            })
        if bad_news_sources:
            warnings.append(f"新闻源存在 {len(bad_news_sources)} 个异常或陈旧来源")
    if channel_warning:
        warnings.append(channel_warning)

    market = values["market_data"]
    sector_rows, sector_warning = _valid_health_rows(
        market.get("sector_flow") if market else None,
        label="行业资金流健康记录 sector_flow",
        required_fields=("name", "source", "trust_level"),
    )
    hot_sector_rows, hot_sector_warning = _valid_health_rows(
        market.get("hot_sectors") if market else None,
        label="热门板块健康记录 hot_sectors",
        required_fields=("name", "source", "trust_level"),
    )
    if sector_warning:
        warnings.append(sector_warning)
    if hot_sector_warning:
        warnings.append(hot_sector_warning)
    sector_trust = sorted({
        str(row.get("trust_level") or "unknown")
        for row in sector_rows or []
    }) if sector_rows is not None else None
    hot_sector_trust = sorted({
        str(row.get("trust_level") or "unknown")
        for row in hot_sector_rows or []
    }) if hot_sector_rows is not None else None
    if sector_trust is not None and any(
        trust != "primary" for trust in sector_trust + (hot_sector_trust or [])
    ):
        warnings.append("行业资金流使用低信任或未知来源，结果已显式标注")

    macro = values["macro"]
    macro_missing = (
        [key for key in ("cpi", "ppi", "pmi", "lpr") if not _valid_macro_value(macro.get(key), key)]
        if macro is not None else None
    )
    if macro_missing:
        warnings.append(f"宏观数据缺失：{', '.join(macro_missing)}")

    factors = values["candidate_factors"]
    money_flow = None
    finance = None
    if factors is not None:
        money_flow = {
            "covered": factors.get("money_flow_complete_count"),
            "missing": factors.get("money_flow_missing_count"),
            "missing_reasons": factors.get("money_flow_missing_reasons"),
        }
        finance = {
            "covered": factors.get("finance_complete_count"),
            "missing": factors.get("finance_missing_count"),
            "missing_reasons": factors.get("finance_missing_reasons"),
        }
        if factors.get("status") in {"partial", "degraded"}:
            warnings.append(f"候选因子覆盖为 {factors.get('status')}，缺失原因保持可见")
        if any(value is None for value in (
            money_flow["covered"], money_flow["missing"],
            finance["covered"], finance["missing"],
        )):
            warnings.append("候选资金流或财务覆盖字段缺失，未填充中性值")

    kline = get_daily_kline_sync_status_for_date(db, review_date)
    kline_target_date = str(kline.get("target_date") or "")[:10]
    kline_matches_review_date = kline_target_date == str(review_date)
    kline_coverage_known = kline.get("coverage_known") is True
    kline_ok = bool(
        kline.get("status") in {"completed", "historical_derived"}
        and kline_matches_review_date
        and kline_coverage_known
        and not kline.get("last_error")
        and not kline.get("stale")
        and not kline.get("missing")
        and int(kline.get('covered') or 0) > 0
        and kline.get('covered') == kline.get('total')
        and kline.get('coverage_audit_status') == 'completed'
    )
    if kline.get("status") not in {"completed", "historical_derived"}:
        warnings.append("日K同步未完成，未将其解释为可用覆盖")
    if not kline_matches_review_date:
        warnings.append(
            f"日K同步 target_date={kline_target_date or '缺失'}，与 review_date={review_date} 不一致"
        )
    if not kline_coverage_known:
        warnings.append("日K同步覆盖范围未知，未将其解释为完整覆盖")
    if kline.get('coverage_audit_status') != 'completed':
        warnings.append('日K覆盖或成功标记未核验：' + str(kline.get('coverage_audit_status') or 'missing'))
    diagnostics = kline.get('coverage_diagnostics')
    if not kline_ok and isinstance(diagnostics, dict):
        warnings.append('日K覆盖诊断：' + str(diagnostics.get('reason') or 'unknown')
                        + '；排除数=' + str(diagnostics.get('excluded_count')))
    if kline.get("last_error"):
        warnings.append("日K同步存在错误，未将缺失 K 线视为中性")
    elif kline.get("stale") or kline.get("missing"):
        warnings.append("日K同步存在覆盖缺口或陈旧数据")

    source_health = {
        "status": "warning" if warnings else "ok",
        "run_id": run_id,
        "record_run_ids": record_run_ids,
        "recorded_at": recorded_at,
        "stale_sections": stale_sections,
        "news": {
            "channels": [
                {
                    "name": str(row.get("name") or row.get("source") or "unknown"),
                    "status": str(row.get("status") or "unknown"),
                    "count": row.get("count"),
                }
                for row in channels if isinstance(row, dict)
            ] if channels is not None else None,
            "abnormal_sources": bad_news_sources if channels is not None else None,
        },
        "industry_fund_flow": {
            "count": len(sector_rows) if sector_rows is not None else None,
            "sources": _source_counts(sector_rows) if sector_rows is not None else None,
            "trust_levels": sector_trust,
            "hot_sector_sources": _source_counts(hot_sector_rows) if hot_sector_rows is not None else None,
            "hot_sector_trust_levels": hot_sector_trust,
        },
        "macro": {"missing": macro_missing},
        "candidate_factors": {
            "status": factors.get("status") if factors is not None else None,
            "money_flow": {
                **money_flow,
                "source_counts": factors.get("money_flow_source_counts"),
            } if money_flow is not None else None,
            "finance": {
                **finance,
                "source_counts": factors.get("finance_source_counts"),
            } if finance is not None else None,
        },
        "daily_kline_sync": {
            "coverage_diagnostics": kline.get("coverage_diagnostics"),
            "coverage_audit_status": kline.get("coverage_audit_status"),
            "covered": kline.get("covered"), "total": kline.get("total"),
            "latest_kline_date": kline.get("latest_kline_date"),
            "last_success_target_date": kline.get("last_success_target_date"),
            "status": kline.get("status"),
            "target_date": kline_target_date or None,
            "target_matches_review_date": kline_matches_review_date,
            "coverage_known": kline.get("coverage_known"),
            "stale": kline.get("stale"),
            "missing": kline.get("missing"),
            "last_error": kline.get("last_error") or None,
            "derived": bool(kline.get("derived")),
            "source": kline.get("source") or None,
            "ok": kline_ok,
        },
    }
    return source_health, warnings


def _source_health_prompt_text(source_health: dict[str, Any]) -> str:
    """Keep source limitations explicit without sending full operational payloads to AI."""
    return json.dumps(source_health, ensure_ascii=False, separators=(",", ":"), default=str)


def check_review_data_quality(db: Session, review_date: date, run_id: Optional[int]) -> dict:
    """检查 Phase C 是否具备可复盘的基础数据。

    缺 completed run 或缺当天个股快照时，复盘会把“未取到行情”误读成真实表现；
    这里把这类情况拦在 AI 调用之前，并给历史坏数据一个可展示的质量标记。
    """
    issues: list[str] = []
    warnings: list[str] = []

    run = None
    if run_id:
        run = (
            db.query(AnalysisRun)
              .filter(AnalysisRun.id == run_id)
              .first()
        )
        if not run:
            issues.append(f"{review_date} 关联的 pipeline run_id={run_id} 不存在")
        elif run.status != "completed":
            issues.append(f"{review_date} 关联的 pipeline run_id={run_id} 状态不是 completed")
        elif market_snapshot_date_for_run(run) != review_date:
            issues.append(f"{review_date} 关联的 pipeline run 日期为 {run.run_date}，与复盘日期不一致")
    else:
        issues.append(f"{review_date} 没有已完成的 pipeline run，无法复盘持仓追踪/实盘运营")

    snapshot_count = (
        db.query(func.count(StockSnapshot.id))
          .filter(StockSnapshot.date == review_date)
          .scalar()
    ) or 0
    if snapshot_count <= 0:
        issues.append(f"{review_date} 没有个股行情快照，持仓当日涨跌会被误判为 0.00%")

    source_health, source_warnings = _review_source_health(db, review_date, run_id)
    warnings.extend(source_warnings)
    from app.services.data_gaps import data_gaps_downweight, review_data_completeness
    _kline_ok = bool((source_health.get("daily_kline_sync") or {}).get("ok"))
    if not _kline_ok and data_gaps_downweight(db):
        warnings.append(
            f"{review_date} 日K同步或因子预热不完整：按数据缺口降权（data_completeness），不阻断复盘"
        )
    elif not _kline_ok:
        issues.append(
            f"{review_date} 日K同步或收盘因子预热尚未形成完整终态，"
            "复盘会使用不完整的技术与执行证据"
        )

    open_codes = [p.code for p in positions_as_of(db, review_date) if p.code]
    covered_positions = 0
    missing_position_codes: list[str] = []
    if snapshot_count > 0 and open_codes:
        covered_codes = {
            code for (code,) in (
                db.query(StockSnapshot.code)
                  .filter(StockSnapshot.date == review_date,
                          StockSnapshot.code.in_(open_codes))
                  .all()
            )
        }
        covered_positions = len(covered_codes)
        missing_position_codes = [c for c in open_codes if c not in covered_codes]
        if missing_position_codes:
            warnings.append(
                f"{review_date} 有 {len(missing_position_codes)}/{len(open_codes)} 只当前持仓缺少当日快照，"
                "这些标的会在复盘中标记为行情缺失"
            )

    return {
        "valid": not issues,
        "issues": issues,
        "warnings": warnings,
        "review_date": str(review_date),
        "run_id": run_id,
        "snapshot_count": snapshot_count,
        "open_position_count": len(open_codes),
        "covered_position_count": covered_positions,
        "missing_position_codes": missing_position_codes[:20],
        "source_health": source_health,
        "data_completeness": review_data_completeness(source_health),
    }


def _assert_review_data_ready(db: Session, review_date: date, run_id: Optional[int]) -> dict:
    quality = check_review_data_quality(db, review_date, run_id)
    if quality["valid"]:
        return quality
    detail = "；".join(quality["issues"])
    raise RuntimeError(
        f"{review_date} 复盘数据不完整，已停止生成，避免把缺失行情误判为 0.00%。"
        f"{detail}。请先跑完当日分析/刷新行情，或选择已有完整数据的交易日。"
    )


# ──────────────────────────────────────────────────────────
# 客观指标聚合（纯 SQL）
# ──────────────────────────────────────────────────────────
def _build_previous_retrospect_text(
    db: Session,
    exclude_date: date,
    *,
    section_key: Optional[str] = None,
) -> tuple[str, dict]:
    """拉**严格早于** exclude_date 的最近一份 DailyRetrospect。

    用途：链式自学习——本次复盘要对照"上一份复盘的 tomorrow_focus"做兑现度评估，
    形成 N→N+1 的连续学习链。

    返回 (formatted_text, prev_metrics_summary)
        formatted_text: 给 AI 看的紧凑文本；无前置复盘时返回空串
        prev_metrics_summary: {"date": ..., "tomorrow_focus": [...]} 用于落入 metrics
    """
    try:
        prev = (
            db.query(DailyRetrospect)
              .filter(DailyRetrospect.date < exclude_date)
              .order_by(desc(DailyRetrospect.date))
              .first()
        )
    except Exception as e:
        logger.debug(f"[phase-c] 拉前置复盘失败: {type(e).__name__} {e}")
        return "", {}

    if not prev:
        return "", {}

    def _safe_loads(s, default):
        try:
            return json.loads(s) if s else default
        except Exception:
            return default

    prev_verdict        = (prev.verdict or "").strip()
    prev_lessons        = _safe_loads(prev.lessons, [])
    prev_tomorrow_focus = _safe_loads(prev.tomorrow_focus, [])
    prev_metrics        = _safe_loads(getattr(prev, "metrics_json", None), {})

    if section_key:
        schema_version = int(prev_metrics.get("retrospect_schema_version") or 0) if isinstance(prev_metrics, dict) else 0
        if schema_version < 2:
            # 旧复盘是单 prompt 混合生成，即使 metrics 里有 section，也可能已被串区污染。
            # 分区回流只信任 v2+ 的硬隔离结果。
            return "", {
                "date": str(prev.date),
                "section": section_key,
                "missing_section": True,
                "reason": "previous_retrospect_schema_not_isolated",
                "schema_version": schema_version,
            }
        sections = prev_metrics.get("retrospect_sections") if isinstance(prev_metrics, dict) else {}
        section = (sections or {}).get(section_key) or {}
        if section:
            prev_verdict = (section.get("verdict") or "").strip()
            prev_lessons = _as_text_list(section.get("lessons"))
            prev_tomorrow_focus = _as_text_list(section.get("tomorrow_focus"))
        else:
            # 老数据没有分区时，不把混合口径塞进实盘/持仓单独 prompt，避免继续串区。
            return "", {"date": str(prev.date), "section": section_key, "missing_section": True}

    section_label = {
        "tracking_review": "持仓追踪",
        "live_review": "实盘运营",
    }.get(section_key or "", "")
    title = f"📅 {prev.date} {section_label}复盘要点：" if section_label else f"📅 {prev.date} 复盘要点："
    lines = [title]
    if prev_verdict:
        lines.append(f"  - 当时结论: {prev_verdict}")
    if prev_lessons:
        lines.append(f"  - ⚠ 当时反思:")
        for index, x in enumerate(prev_lessons[:3], 1):
            lines.append(f"    - [L{index}] {str(x)[:80]}")
    if prev_tomorrow_focus:
        lines.append(f"  - 🔍 当时给下一日的关注事件（**本次必须逐条评估兑现度**）:")
        for index, x in enumerate(prev_tomorrow_focus[:3], 1):
            lines.append(f"    - [F{index}] {str(x)[:80]}")

    summary = {
        "date":            str(prev.date),
        "section":         section_key,
        "tomorrow_focus":  prev_tomorrow_focus,
        "lessons":         prev_lessons,
    }
    return "\n".join(lines), summary


def _build_indices_text(db: Session, today: date) -> str:
    rows = db.query(DailyIndex).filter(DailyIndex.date == today).all()
    if not rows:
        return "（暂无今日指数数据）"
    return "\n".join(
        f"- {r.index_name}: {r.price:.2f} ({r.change_pct:+.2f}%)"
        for r in rows
    )


def _build_news_text(db: Session, today: date, run_id: int, high_threshold: float) -> str:
    """今日发出的高价值新闻（早盘判断的根据）"""
    q = db.query(AnalyzedNews).filter(AnalyzedNews.score >= high_threshold)
    if run_id:
        q = q.filter(AnalyzedNews.run_id == run_id)
    rows = q.order_by(desc(AnalyzedNews.score)).limit(15).all()
    if not rows:
        return "（暂无今日高价值新闻）"
    return "\n".join(
        f"- [{r.score:.1f}|{r.sector or '未分类'}|{r.sentiment or '中性'}] "
        f"{(r.brief or r.title or '')[:60]}"
        for r in rows
    )


# P2-2：全市场板块涨跌缓存（30 分钟），避免每次 phase-c 都跑 6 秒外部接口
_BOARD_MARKET_CACHE: dict = {"ts": 0.0, "data": None}


def _fetch_market_board_change_map_direct() -> dict:
    """东财原生行业板块涨跌幅。

    AKShare 的 stock_board_industry_name_em 也是东财 push2 源；当 AKShare
    被代理/版本/封装细节卡住时，直接拉这条轻量 JSON 接口更稳定。
    """
    init_legacy_path()
    from utils.no_proxy_http import no_proxy_session

    params = (
        "pn=1&pz=500&po=1&np=1"
        "&ut=bd1d9ddb04089700cf9c27f6f7426281"
        "&fltt=2&invt=2&fid=f3"
        "&fs=m:90+t:2+f:!50"
        "&fields=f12,f14,f3,f62"
    )
    hosts = ("17.push2.eastmoney.com", "push2.eastmoney.com")
    last_err = ""
    for host in hosts:
        url = f"https://{host}/api/qt/clist/get?{params}"
        try:
            sess = no_proxy_session()
            resp = sess.get(url, timeout=8)
            resp.raise_for_status()
            payload = resp.json()
            rows = (((payload or {}).get("data") or {}).get("diff") or [])
            out = {}
            for row in rows:
                name = str(row.get("f14") or "").strip()
                chg = row.get("f3")
                if not name or chg in (None, "-", ""):
                    continue
                try:
                    out[name] = float(chg)
                except (TypeError, ValueError):
                    continue
            if out:
                return out
            last_err = f"{host} empty"
        except Exception as e:
            last_err = f"{host} {type(e).__name__}: {e}"
    if last_err:
        logger.debug(f"[phase-c] 东财原生板块拉取失败: {last_err}")
    return {}


def _get_market_board_change_map(ttl_secs: int = 1800) -> dict:
    """返回 {板块名: 当日涨跌幅%} 的全市场视角字典。

    优先用东财原生 JSON，AKShare 作为 fallback。
    30 分钟缓存：phase-c 一天可能跑多次，但板块涨跌每天只算 1 次有意义。
    失败回退到空 dict，调用方降级到"持仓代理"逻辑。
    """
    import time as _time
    now = _time.time()
    cached = _BOARD_MARKET_CACHE
    if cached.get("data") is not None and now - (cached.get("ts") or 0) < ttl_secs:
        return cached["data"]

    direct = _fetch_market_board_change_map_direct()
    if direct:
        _BOARD_MARKET_CACHE["data"] = direct
        _BOARD_MARKET_CACHE["ts"] = now
        return direct

    try:
        init_legacy_path()
        import akshare as ak
        from utils.no_proxy_http import no_proxy_call
        df = no_proxy_call(ak.stock_board_industry_name_em, timeout=8, retries=2)
        if df is None or df.empty:
            return {}
        out = {}
        for _, row in df.iterrows():
            name = str(row.get("板块名称") or "").strip()
            chg  = row.get("涨跌幅")
            if not name or chg is None:
                continue
            try:
                out[name] = float(chg)
            except (TypeError, ValueError):
                continue
        _BOARD_MARKET_CACHE["data"] = out
        _BOARD_MARKET_CACHE["ts"]   = now
        return out
    except Exception as e:
        logger.debug(f"[phase-c] 全市场板块拉取失败（降级用持仓代理）: {type(e).__name__} {e}")
        return {}


def _match_board_market_chg(ai_sector: str, board_map: dict) -> tuple:
    """模糊匹配 AI 给的 sector → 全市场板块涨跌均值。
    AI sector 形如 "AI/科技"、"新能源/光伏"，可能含多个标签或英文。
    用每个 token 在 board name 里做包含匹配，命中的 board 取涨跌均值。
    """
    if not ai_sector or not board_map:
        return None, 0
    # 拆 token：按 / 和空格切分，去掉过短词
    raw_tokens = []
    for piece in ai_sector.replace("、", "/").split("/"):
        for sub in piece.split():
            sub = sub.strip()
            if len(sub) >= 2 and sub.lower() not in ("tech", "其他"):
                raw_tokens.append(sub.lower())
    if not raw_tokens:
        return None, 0
    matched_chgs = []
    for board_name, chg in board_map.items():
        bn_lower = board_name.lower()
        if any(tok in bn_lower for tok in raw_tokens):
            matched_chgs.append(chg)
    if not matched_chgs:
        return None, 0
    avg = sum(matched_chgs) / len(matched_chgs)
    return round(avg, 2), len(matched_chgs)


def _build_sector_text(db: Session, today: date, run_id: int, high_threshold: float) -> tuple[str, dict]:
    """
    板块兑现度：双视角
      A 持仓代理：AI 评分板块对应的"我的持仓"当日涨跌均值（受持仓配置影响）
      B 全市场视角：AI 评分板块模糊匹配到的全市场板块涨跌均值（不受持仓影响）
    AI 同时看到两个数字，"全市场涨但持仓跌"或反之的情况能立即识别。
    """
    sector_news_score: Dict[str, List[float]] = {}
    q = db.query(AnalyzedNews).filter(AnalyzedNews.score >= high_threshold)
    if run_id:
        q = q.filter(AnalyzedNews.run_id == run_id)
    for n in q.all():
        sec = (n.sector or "").strip()
        if sec and sec != "其他":
            sector_news_score.setdefault(sec, []).append(float(n.score or 0))

    # 持仓代理：每只持仓今日涨跌按 sector 聚合
    snap_today = {
        s.code: float(s.change_pct)
        for s in db.query(StockSnapshot).filter(StockSnapshot.date == today).all()
        if s.change_pct is not None
    }
    sector_actual: Dict[str, List[float]] = {}
    for p in positions_as_of(db, today):
        sec = (p.sector or "").strip()
        chg = snap_today.get(p.code)
        if sec and chg is not None:
            sector_actual.setdefault(sec, []).append(chg)

    # 合并：早盘评分高的板块 + 持仓里有的板块
    all_sectors = set(sector_news_score.keys()) | set(sector_actual.keys())
    if not all_sectors:
        return "（暂无板块兑现数据）", {}

    # 拉一次全市场板块涨跌（带 30 分钟缓存）
    board_map = _get_market_board_change_map()

    items = []
    metrics = {}
    for sec in sorted(all_sectors):
        avg_score = (
            sum(sector_news_score[sec]) / len(sector_news_score[sec])
            if sec in sector_news_score else None
        )
        actual_list = sector_actual.get(sec, [])
        portfolio_chg = sum(actual_list) / len(actual_list) if actual_list else None
        market_chg, market_n = _match_board_market_chg(sec, board_map)
        items.append({
            "sector":        sec,
            "news_score":    round(avg_score, 1) if avg_score is not None else None,
            # 持仓代理（向后兼容旧字段名）
            "actual_chg":    round(portfolio_chg, 2) if portfolio_chg is not None else None,
            "portfolio_chg": round(portfolio_chg, 2) if portfolio_chg is not None else None,
            "samples":       len(actual_list),
            # 全市场新视角
            "market_chg":      market_chg,
            "market_samples":  market_n,
        })
        metrics[sec] = items[-1]

    # 排序：按 AI 评分降序
    items.sort(key=lambda x: x["news_score"] or -1, reverse=True)

    lines = []
    for it in items[:12]:
        score_s = f"评分{it['news_score']}" if it["news_score"] is not None else "未评"
        # 持仓视角
        port_s = (
            f"持仓均涨{it['portfolio_chg']:+.2f}%（n={it['samples']}）"
            if it["portfolio_chg"] is not None else "无持仓"
        )
        # 全市场视角（关键修复）
        mkt_s = (
            f"全市场{it['market_chg']:+.2f}%（{it['market_samples']}板块）"
            if it["market_chg"] is not None else "全市场未匹配"
        )
        lines.append(f"- {it['sector']}: {score_s} | {mkt_s} | {port_s}")
    return "\n".join(lines), metrics


def _build_rec_text(db: Session, today: date, run_id: int) -> tuple[str, dict]:
    """今日持仓追踪 / 推荐：hold/reduce/sell/buy 分开给 Phase C 复盘。"""
    if not run_id:
        return "（无关联 pipeline run）", {"buy": [], "hold": [], "reduce": [], "sell": []}

    recs = (
        db.query(Recommendation)
          .filter(Recommendation.run_id == run_id)
          .order_by(Recommendation.id.asc())
          .all()
    )
    if not recs:
        return "（今日无持仓追踪 / 推荐记录）", {"buy": [], "hold": [], "reduce": [], "sell": []}

    snap_today = {
        s.code: float(s.price)
        for s in db.query(StockSnapshot).filter(StockSnapshot.date == today).all()
        if s.price is not None
    }

    items = {"buy": [], "hold": [], "reduce": [], "sell": []}
    lines = []
    for r in recs:
        rec_type = str(r.rec_type or "").strip()
        if rec_type not in items:
            continue
        try:
            payload = json.loads(r.rec_json) if r.rec_json else {}
        except Exception:
            payload = {}
        close = snap_today.get(r.code)
        try:
            ai_price = float(payload.get("entry_price") or payload.get("exit_price") or 0)
        except (TypeError, ValueError):
            ai_price = 0.0
        drift_pct = round((close - ai_price) / ai_price * 100, 2) if ai_price > 0 and close and close > 0 else None
        reason = (
            payload.get("exit_reason")
            or payload.get("reduce_reason")
            or payload.get("suggestion")
            or payload.get("reason")
            or payload.get("logic_reason")
            or payload.get("action")
            or ""
        )
        item = {
            "code":     r.code,
            "name":     r.name,
            "rec_type": rec_type,
            "ai_price": ai_price,
            "close":    close,
            "drift_pct": drift_pct,
            "target":   payload.get("target_price"),
            "stop":     payload.get("stop_loss"),
            "reason":   reason,
            "urgency":  payload.get("urgency"),
        }
        items[rec_type].append(item)

    lines.append(
        f"- tracker run_id={run_id}: buy {len(items['buy'])} / hold {len(items['hold'])} / "
        f"reduce {len(items['reduce'])} / sell {len(items['sell'])}"
    )

    def _append_bucket(title: str, bucket: str, limit: int = 12):
        rows = items[bucket]
        if not rows:
            return
        lines.append(f"  【{title}】")
        for it in rows[:limit]:
            drift_s = f"{it['drift_pct']:+.2f}%" if it["drift_pct"] is not None else "N/A"
            close_s = f"{it['close']:.2f}" if it["close"] is not None else "缺失"
            price_s = f"参考 {it['ai_price']:.2f} → 收盘 {close_s}（漂移 {drift_s}）" if it["ai_price"] else f"收盘 {close_s}"
            reason_s = (it.get("reason") or "")[:56]
            urgency_s = f"，紧迫度 {it['urgency']}" if it.get("urgency") else ""
            lines.append(f"  - {it['name']}({it['code']}): {price_s}{urgency_s}；{reason_s}")
        if len(rows) > limit:
            lines.append(f"  - ... 另有 {len(rows) - limit} 条未展开（metrics 保留全量）")

    _append_bucket("持仓卖出建议", "sell")
    _append_bucket("持仓减仓建议", "reduce")
    _append_bucket("继续持有判断", "hold", limit=16)
    _append_bucket("买入推荐", "buy", limit=10)
    return "\n".join(lines), items


def _build_advice_text(db: Session, today: date, run_id: int) -> tuple[str, dict]:
    """今日实盘建议（最近一条）+ 它的 actions 在收盘后是否还合理"""
    q = db.query(LiveAdvice)
    if run_id:
        q = q.filter(LiveAdvice.run_id == run_id)
    else:
        cutoff = datetime.combine(today, datetime.min.time())
        q = q.filter(LiveAdvice.created_at >= cutoff)
    advice = q.order_by(desc(LiveAdvice.created_at)).first()

    account = None
    if advice:
        account = db.query(LiveAccount).filter(LiveAccount.id == advice.account_id).first()
    if not account:
        traded_account_id = (
            db.query(LiveTrade.account_id)
            .filter(func.date(LiveTrade.traded_at) == today.isoformat())
            .order_by(LiveTrade.traded_at.desc(), LiveTrade.id.desc())
            .scalar()
        )
        if traded_account_id is not None:
            account = db.query(LiveAccount).filter(LiveAccount.id == traded_account_id).first()
    if not account:
        account = db.query(LiveAccount).order_by(LiveAccount.id.asc()).first()

    actual_trades = []
    if account:
        actual_trades = (
            db.query(LiveTrade)
            .filter(
                LiveTrade.account_id == account.id,
                func.date(LiveTrade.traded_at) == today.isoformat(),
            )
            .order_by(LiveTrade.traded_at.asc(), LiveTrade.id.asc())
            .all()
        )

    if not advice and not actual_trades and not (account and account.strategy_profile):
        return "（今日无实盘 AI 建议或实际成交）", {
            "advice_id": None,
            "continuity": None,
            "actions": [],
            "actual_trades": [],
        }

    snap_today = {
        s.code: float(s.price or 0)
        for s in db.query(StockSnapshot).filter(StockSnapshot.date == today).all()
    }

    actions = []
    if advice:
        try:
            actions = json.loads(advice.actions_json) if advice.actions_json else []
        except Exception:
            actions = []

    lines = []
    if advice:
        lines.extend([
            f"建议 id={advice.id} source={advice.source or 'unknown'} run_id={advice.run_id or '—'}",
            f"早盘结论: {advice.summary or ''}",
        ])
    else:
        lines.append("当日无对应 LiveAdvice；仅按账户策略与实际成交复盘。")
    if account and account.strategy_profile:
        lines.append(f"用户持久实盘策略: {account.strategy_profile}")
    if actual_trades:
        lines.append("当日实际成交（与建议动作分开核对）:")
        for trade in actual_trades:
            lines.append(
                f"- {trade.action} {trade.name or ''}({trade.code}) "
                f"@{trade.price:.3f} x{trade.quantity} source={trade.source or 'unknown'}；"
                f"{(trade.reason or '')[:120]}"
            )
    filtered_notes = _filter_live_strategy_notes(advice.strategy_notes or "") if advice else ""
    if filtered_notes:
        lines.append(f"实盘策略思路（已过滤 tracker/候选池引用）: {filtered_notes}")
    if advice and advice.continuity:
        lines.append(f"连续性: {advice.continuity}（{advice.continuity_reason or ''}）")
    if not actions:
        lines.append("- 无具体动作建议" if advice else "- 无建议动作可核对，仅核对实际成交")
        return "\n".join(lines), {
            "advice_id": advice.id if advice else None,
            "continuity": advice.continuity if advice else None,
            "actions": [],
            "actual_trades": [trade.id for trade in actual_trades],
        }

    for act in actions:
        code = act.get("code", "")
        ai_price = float(act.get("price") or 0)
        close = snap_today.get(code, 0)
        drift = (
            f"{(close - ai_price) / ai_price * 100:+.2f}%"
            if ai_price > 0 and close > 0 else "N/A"
        )
        valid = "有效" if act.get("valid") else "无效"
        lines.append(
            f"- {act.get('action','?')} {act.get('name','')}({code}) "
            f"@ {ai_price:.2f} → 收盘 {close:.2f}（漂移 {drift}，{valid}）"
        )

    return "\n".join(lines), {
        "advice_id": advice.id,
        "continuity": advice.continuity,
        "actions": actions,
        "actual_trades": [trade.id for trade in actual_trades],
    }


def _build_post_exit_text(db: Session, today: date, *, source: str, days: int = 30) -> tuple[str, dict]:
    """卖后复盘摘要，按来源隔离，避免 tracker/live 账户口径串区。"""
    cutoff = today - timedelta(days=days)
    source_filter = (
        PostExitOutcome.source.in_(["tracker_closed", "tracker_reduce"])
        if source == "tracker_closed" else PostExitOutcome.source == source
    )
    rows = (
        db.query(PostExitOutcome)
          .filter(source_filter)
          .filter(PostExitOutcome.exit_date >= cutoff)
          .filter(PostExitOutcome.exit_date <= today)
          .order_by(desc(PostExitOutcome.exit_date), desc(PostExitOutcome.id))
          .limit(12)
          .all()
    )
    if not rows:
        label = "持仓追踪" if source == "tracker_closed" else "实盘运营"
        return f"（近 {days} 天暂无{label}卖后复盘记录）", {
            "source": source,
            "total": 0,
            "by_verdict": {},
        }

    by_verdict: dict[str, int] = {}
    lines = [f"- source={source}，近 {days} 天展示最近 {len(rows)} 条卖后复盘"]
    items = []
    for r in rows:
        verdict = r.verdict or "pending_data"
        by_verdict[verdict] = by_verdict.get(verdict, 0) + 1
        gain_s = f"{r.post_exit_max_gain_pct:+.2f}%" if r.post_exit_max_gain_pct is not None else "待回填"
        loss_s = f"{r.post_exit_max_loss_pct:+.2f}%" if r.post_exit_max_loss_pct is not None else "待回填"
        target_s = f"{r.target_price:.2f}" if r.target_price else "—"
        stop_s = f"{r.stop_loss:.2f}" if r.stop_loss else "—"
        lines.append(
            f"  - {r.name}({r.code}) {r.exit_date} {r.exit_type or 'sell'} "
            f"@{r.exit_price:.2f}：卖后最高 {gain_s} / 最低 {loss_s}；"
            f"目标 {target_s} 止损 {stop_s}；结论 {verdict}；{(r.verdict_reason or r.exit_reason or '')[:70]}"
        )
        items.append({
            "code": r.code,
            "name": r.name,
            "exit_date": str(r.exit_date) if r.exit_date else "",
            "exit_price": r.exit_price,
            "exit_type": r.exit_type,
            "target_price": r.target_price,
            "stop_loss": r.stop_loss,
            "max_gain": r.post_exit_max_gain_pct,
            "max_loss": r.post_exit_max_loss_pct,
            "verdict": verdict,
            "verdict_reason": r.verdict_reason or "",
        })
    return "\n".join(lines), {
        "source": source,
        "total": len(rows),
        "by_verdict": by_verdict,
        "items": items,
    }


def _build_position_text(db: Session, today: date) -> tuple[str, list]:
    """当前持仓今日表现"""
    items = _position_review_items(db, today)
    if not items:
        return "（无持仓）", []
    lines = []
    for p in sorted(
        items,
        key=lambda x: x.get("unrealized_pnl") if x.get("unrealized_pnl") is not None else -999999,
        reverse=True,
    ):
        chg = p.get("today_chg")
        pnl = p.get("unrealized_pnl")
        chg_s = f"{chg:+.2f}%" if chg is not None else "行情缺失"
        pnl_s = f"{pnl:+.2f}%" if pnl is not None else "累计浮动缺失"
        lines.append(
            f"- {p['name']}({p['code']}) [{p.get('sector') or '未分类'}]: "
            f"今日 {chg_s} | 累计浮动 {pnl_s}"
        )
    return "\n".join(lines), items


# ──────────────────────────────────────────────────────────
# AI 调用
# ──────────────────────────────────────────────────────────
def _call_retrospect_ai(
    prompt: str,
    *,
    system: str = SYSTEM_RETROSPECT,
    max_tokens: int = 3500,
    stage: str = "phase_c",
) -> tuple[str, str]:
    """复用 ClaudeAnalyzer 的 _call_api，自动带 prompt cache。
    返回 (raw_response, model_name_used)

    max_tokens 调整为 3500：新 schema 会分开输出持仓追踪 / 实盘运营两段复盘；
    原 1500 在 AI 输出冗长时会截断 lessons/tomorrow_focus
    （typical 输出：verdict 80 字 + 5 条 highlights ×60 字 + 5 条 lessons ×60 字
     + 3 条 tomorrow_focus ×60 字 + JSON 包装 ≈ 1200-1800 token，1500 已临界）
    实际看到 2026-05-08 触发了截断：highlights 5 条但 lessons / tomorrow_focus 全空。
    """
    init_legacy_path()
    # 同步 DB 配置到 legacy（沿用其它路径的 patch_legacy_config 模式）
    try:
        from app.services.config_service import get_ai_config_dict
        from app.utils.legacy_bridge import patch_legacy_config
        _db = SessionLocal()
        try:
            patch_legacy_config(ai_config=get_ai_config_dict(_db))
        finally:
            _db.close()
    except Exception:
        pass

    from analyzer.claude_analyzer import ClaudeAnalyzer
    analyzer = ClaudeAnalyzer()
    raw = analyzer._call_api(
        prompt,
        system=system,
        max_tokens=max_tokens,
        stage=stage,
    )
    return raw or "", analyzer.model


# ──────────────────────────────────────────────────────────
# 主入口
# ──────────────────────────────────────────────────────────
def run_for_date(
    target_date: Optional[date] = None,
    push_dingtalk: bool = False,
    db: Optional[Session] = None,
) -> Dict:
    """生成（或重新生成）指定日期的复盘。

    Args:
        target_date: 默认今日；可传昨天补做
        push_dingtalk: 是否推送钉钉
        db: 可选 session
    Returns: {"date": ..., "id": ..., "metrics": ..., "ai": ...}
    """
    own_db = False
    if db is None:
        db = SessionLocal()
        own_db = True

    run_date = target_date or local_today()

    try:
        from app.utils.trading_dates import is_trading_day_safe
        if not is_trading_day_safe(run_date):
            raise ValueError(f"{run_date} 为非交易日，不生成收盘复盘")
        # ── 交易日判断 + 自动回退 ──
        # 非交易日（周末/节假日）跑复盘时，市场没开盘 → 没有当日 StockSnapshot/收盘数据。
        # 此时把 review_date 自动回退到最近一个交易日（日历上往前找，最多 10 天保护）。
        try:
            init_legacy_path()
            from utils.trading_calendar import is_trading_day as _is_td
        except Exception:
            _is_td = None

        review_date = run_date
        mode = "trading_day"
        mode_explain = "今日是交易日，所有指标基于今日（review_date == run_date）。"
        if _is_td is not None and not _is_td(run_date):
            # 往前找最近一个交易日（最多回退 10 天，足够应对春节/国庆 7 天长假 + buffer）
            cand = run_date
            for _ in range(10):
                cand = cand - timedelta(days=1)
                if _is_td(cand):
                    review_date = cand
                    break
            mode = "weekend_or_holiday"
            mode_explain = (
                f"run_date={run_date} 是非交易日（周末/节假日），"
                f"已自动回退到最近一个交易日 {review_date} 做复盘。"
                f"verdict 应聚焦『回顾 {review_date} 表现 + 节后展望』，"
                f"不要写『今天判断对错』，因为今天市场没开盘。"
            )
            logger.info(
                f"[phase-c] {run_date} 非交易日，回退到 {review_date} 做复盘 (mode=weekend_or_holiday)"
            )

        # 找复盘日期对应的 pipeline run（用 review_date，不是 run_date）
        run = find_review_run(db, review_date)
        run_id = run.id if run else None

        # 数据完整性闸门：Phase C 只能复盘已经跑完 pipeline 且有当日行情快照的交易日。
        # 否则持仓涨跌会被默认成 0.00%，生成一份“看起来合理但输入为假”的复盘。
        data_quality = _assert_review_data_ready(db, review_date, run_id)
        source_health_text = _source_health_prompt_text(data_quality["source_health"])

        # This is tracker-only; live simulation has an independent state machine.
        from app.services.trigger_execution_audit import run_trigger_execution_audit
        trigger_execution_audit = run_trigger_execution_audit(
            db, review_date, run_id=run_id,
        )

        # ── Step 1: 触发 outcome 回填（pnl_1d 现在能算了）──
        try:
            from app.services import outcome_backfill
            outcome_backfill.run_for_today(db)
        except Exception as e:
            logger.warning(f"[phase-c] outcome 回填失败（不影响主流程）: {e}")
        try:
            from app.services import post_exit_review
            post_exit_review.run_for_today(db)
        except Exception as e:
            logger.warning(f"[phase-c] 卖后复盘回填失败（不影响主流程）: {e}")
        from app.services.candidate_shadow_experiments import record_candidate_counterfactual_audit
        candidate_counterfactual_audit = record_candidate_counterfactual_audit(
            db, as_of_date=review_date,
        )

        # ── Step 2: 拼装客观指标（全部基于 review_date）──
        from app.services.run_scoring_policy import thresholds_for_run
        high_th, _ = thresholds_for_run(db, run)

        indices_text = _build_indices_text(db, review_date)
        news_text    = _build_news_text(db, review_date, run_id, high_th)
        sector_text, sector_metrics = _build_sector_text(db, review_date, run_id, high_th)
        rec_text,    rec_metrics    = _build_rec_text(db, review_date, run_id)
        advice_text, advice_metrics = _build_advice_text(db, review_date, run_id)
        pos_text,    pos_metrics    = _build_position_text(db, review_date)
        tracking_post_exit_text, tracking_post_exit_metrics = _build_post_exit_text(
            db, review_date, source="tracker_closed"
        )
        live_post_exit_text, live_post_exit_metrics = _build_post_exit_text(
            db, review_date, source="live_trade"
        )

        # 链式自学习：按分区拉前置复盘。tracking/live 不能共享旧混合文本，否则会继续串区。
        _, prev_summary = _build_previous_retrospect_text(db, review_date)
        prev_tracking_text, prev_tracking_summary = _build_previous_retrospect_text(
            db, review_date, section_key="tracking_review"
        )
        prev_live_text, prev_live_summary = _build_previous_retrospect_text(
            db, review_date, section_key="live_review"
        )
        if not prev_tracking_text:
            prev_tracking_text = "（无前一次持仓追踪分区复盘，本次正常输出即可）"
        if not prev_live_text:
            prev_live_text = "（无前一次实盘运营分区复盘，本次正常输出即可）"

        tracking_msg = USER_RETROSPECT_TRACKING.format(
            run_date=run_date,
            review_date=review_date,
            mode=mode,
            mode_explain=mode_explain,
            source_health_text=source_health_text,
            high_th=high_th,
            previous_retrospect=prev_tracking_text,
            indices_text=indices_text,
            news_text=news_text,
            sector_text=sector_text,
            rec_text=rec_text,
            post_exit_text=tracking_post_exit_text,
            position_text=pos_text,
        )
        live_msg = USER_RETROSPECT_LIVE.format(
            run_date=run_date,
            review_date=review_date,
            mode=mode,
            mode_explain=mode_explain,
            source_health_text=source_health_text,
            high_th=high_th,
            previous_retrospect=prev_live_text,
            indices_text=indices_text,
            advice_text=advice_text,
            post_exit_text=live_post_exit_text,
        )

        # ── Step 3: AI 调用 ──
        logger.info(
            f"[phase-c] 触发分区复盘 run_date={run_date} review_date={review_date} "
            f"mode={mode} run_id={run_id} "
            f"tracking_prompt_len={len(tracking_msg)} live_prompt_len={len(live_msg)} "
            f"prev_retrospect={prev_summary.get('date') if prev_summary else 'None'}"
        )
        raw_tracking, model_name = _call_retrospect_ai(
            tracking_msg,
            system=SYSTEM_RETROSPECT_TRACKING,
            max_tokens=2200,
            stage="phase_c_tracking",
        )
        if not raw_tracking or not raw_tracking.strip():
            raise RuntimeError("持仓追踪复盘 AI 返回空响应（已重试，仍失败）")
        tracking_review = _parse_review_section(raw_tracking, label="持仓追踪复盘")
        tracking_review = _repair_review_section_if_missing(
            tracking_review,
            label="持仓追踪复盘",
            original_prompt=tracking_msg,
            system=SYSTEM_RETROSPECT_TRACKING,
            stage="phase_c_tracking",
        )

        raw_live, live_model_name = _call_retrospect_ai(
            live_msg,
            system=SYSTEM_RETROSPECT_LIVE,
            max_tokens=1800,
            stage="phase_c_live",
        )
        if not raw_live or not raw_live.strip():
            raise RuntimeError("实盘运营复盘 AI 返回空响应（已重试，仍失败）")
        live_review = _parse_review_section(raw_live, label="实盘运营复盘")
        live_review = _repair_review_section_if_missing(
            live_review,
            label="实盘运营复盘",
            original_prompt=live_msg,
            system=SYSTEM_RETROSPECT_LIVE,
            stage="phase_c_live",
        )
        tracking_review["feedback_evaluation"] = _normalize_feedback_evaluation(
            tracking_review.get("feedback_evaluation"), prev_tracking_summary,
        )
        live_review["feedback_evaluation"] = _normalize_feedback_evaluation(
            live_review.get("feedback_evaluation"), prev_live_summary,
        )

        integration_msg = USER_RETROSPECT_INTEGRATION.format(
            run_date=run_date,
            review_date=review_date,
            mode=mode,
            tracking_review=json.dumps(tracking_review, ensure_ascii=False),
            live_review=json.dumps(live_review, ensure_ascii=False),
            rec_text=rec_text,
            advice_text=advice_text,
        )
        raw_integration, integration_model_name = _call_retrospect_ai(
            integration_msg,
            system=SYSTEM_RETROSPECT_INTEGRATION,
            max_tokens=900,
            stage="phase_c_integration",
        )
        integration_thoughts = _parse_integration_thoughts(raw_integration)

        retrospect_sections = {
            "tracking_review": tracking_review,
            "live_review": live_review,
            "integration_thoughts": integration_thoughts,
        }
        parsed = {
            "verdict": _compose_overall_verdict(
                tracking_review, live_review,
                mode=mode, run_date=run_date, review_date=review_date,
            )
        }
        verdict, highlights, lessons, tomorrow_focus = _derive_legacy_fields(parsed, retrospect_sections)

        # ── 字段完整性诊断（防止再出现"lessons/tomorrow_focus 静默为空"）──
        # 触顶 max_tokens 时，AI 通常会先生成 verdict 和 highlights，最后才写
        # lessons / tomorrow_focus → 截断时这两段就是空。
        # 如果 raw 长度逼近 max_tokens × 2.5（中文环境换算）就可能是被截断了。
        missing = []
        if not lessons:        missing.append("lessons")
        if not tomorrow_focus: missing.append("tomorrow_focus")
        if missing:
            # 估算 max_tokens 触顶概率（中文 1 token ≈ 1.5-2.5 字符）
            raw_len = len(raw_tracking or "") + len(raw_live or "") + len(raw_integration or "")
            ratio = raw_len / (2200 + 1800 + 900)
            hint = " [疑似 max_tokens 触顶]" if ratio > 0.85 else ""
            logger.warning(
                f"[phase-c] AI 输出缺失字段: {missing}，raw_total {raw_len} 字符"
                f"（max_tokens_total=4900，ratio={ratio:.2f}）{hint}"
            )

        # ── Step 4: upsert（按 review_date 唯一）──
        # 周日 / 周一上午跑都会复盘"上周五"，应该共用同一行 → 用 review_date
        # 而不是 run_date 作为唯一键
        existing = (
            db.query(DailyRetrospect)
              .filter(DailyRetrospect.date == review_date)
              .first()
        )
        metrics = {
            "mode":         mode,
            "run_date":     str(run_date),
            "review_date":  str(review_date),
            "sector":       sector_metrics,
            # "rec" 保持旧口径（buy 列表）；"tracker" 保存 hold/reduce/sell/buy 全量分桶。
            "rec":          rec_metrics.get("buy", []) if isinstance(rec_metrics, dict) else rec_metrics,
            "tracker":      rec_metrics,
            "advice":       advice_metrics,
            "position":     pos_metrics,
            "post_exit": {
                "tracking": tracking_post_exit_metrics,
                "live": live_post_exit_metrics,
            },
            "retrospect_sections": retrospect_sections,
            "data_quality": data_quality,
            "trigger_execution_audit": trigger_execution_audit,
            "candidate_counterfactual_audit": candidate_counterfactual_audit,
            "retrospect_schema_version": 3,
            "ai_input_sizes": {
                "tracking": len(tracking_msg),
                "live": len(live_msg),
                "integration": len(integration_msg),
            },
            "ai_models": {
                "tracking": model_name,
                "live": live_model_name,
                "integration": integration_model_name,
            },
            # 链式自学习：本次复盘是基于哪一份前置复盘做的对照
            "previous_retrospect": prev_summary,
            "previous_retrospect_sections": {
                "tracking_review": prev_tracking_summary,
                "live_review": prev_live_summary,
            },
        }
        from app.services.tracker_nav import nav_payload, record_tracker_daily_nav
        from app.services.daily_exit_policy import catch_up_official_open_exits
        opening_result = catch_up_official_open_exits(db, sync_positions=True)
        logger.info('official_open_catch_up: %s', opening_result)
        if opening_result['status'] == 'failed':
            raise ValueError('开盘补记无法核验，拒绝发布完整 NAV')
        nav_rows = record_tracker_daily_nav(db, review_date, run_id=run_id,
            pending_exit_ids=[q['position_id'] for q in opening_result.get('pending_orders', [])
                if q.get('target_fill_day', str(review_date)) <= str(review_date)])
        metrics["tracker_nav"] = [nav_payload(row) for row in nav_rows]
        if existing:
            existing.run_id         = run_id
            existing.verdict        = verdict
            existing.highlights     = json.dumps(highlights, ensure_ascii=False)
            existing.lessons        = json.dumps(lessons, ensure_ascii=False)
            existing.tomorrow_focus = json.dumps(tomorrow_focus, ensure_ascii=False)
            existing.metrics_json   = json.dumps(metrics, ensure_ascii=False)
            existing.ai_model_name  = model_name
            existing.ai_input_size  = len(tracking_msg) + len(live_msg) + len(integration_msg)
            obj = existing
        else:
            obj = DailyRetrospect(
                date=review_date, run_id=run_id,
                verdict=verdict,
                highlights=json.dumps(highlights, ensure_ascii=False),
                lessons=json.dumps(lessons, ensure_ascii=False),
                tomorrow_focus=json.dumps(tomorrow_focus, ensure_ascii=False),
                metrics_json=json.dumps(metrics, ensure_ascii=False),
                ai_model_name=model_name,
                ai_input_size=len(tracking_msg) + len(live_msg) + len(integration_msg),
            )
            db.add(obj)
        db.commit()
        db.refresh(obj)

        # ── Step 5: 钉钉推送 ──
        if push_dingtalk:
            try:
                _push_to_dingtalk(review_date, verdict, highlights, lessons, tomorrow_focus,
                                  mode=mode, run_date=run_date,
                                  sections=retrospect_sections,
                                  trigger_execution_audit=trigger_execution_audit)
            except Exception as e:
                logger.warning(f"[phase-c] 钉钉推送失败（不影响主流程）: {e}")

        logger.info(f"[phase-c] 完成: review_date={review_date} mode={mode} id={obj.id}")
        return {
            "id": obj.id,
            "date": str(review_date),
            "run_date": str(run_date),
            "review_date": str(review_date),
            "mode": mode,
            "run_id": run_id,
            "verdict": verdict,
            "highlights": highlights,
            "lessons": lessons,
            "tomorrow_focus": tomorrow_focus,
            "metrics": metrics,
            "retrospect_sections": retrospect_sections,
        }
    finally:
        if own_db:
            db.close()


def _push_to_dingtalk(
    review_date: date,
    verdict: str,
    highlights: list,
    lessons: list,
    tomorrow_focus: list,
    *,
    mode: str = "trading_day",
    run_date: Optional[date] = None,
    sections: Optional[dict] = None,
    trigger_execution_audit: Optional[dict] = None,
):
    """钉钉推送：标题区分交易日 / 节假日复盘语义"""
    init_legacy_path()
    from notifier.dingtalk import DingTalkNotifier
    try:
        from app.services.config_service import get_notification_config_dict
        from app.utils.legacy_bridge import patch_legacy_config
        _db = SessionLocal()
        try:
            patch_legacy_config(notification_config=get_notification_config_dict(_db))
        finally:
            _db.close()
    except Exception:
        pass
    notifier = DingTalkNotifier()
    if not notifier.has_targets:
        logger.info("[phase-c] DINGTALK_WEBHOOK 未配置，跳过推送")
        return {"delivered": 0, "expected": 0, "failed": 0}

    if mode == "weekend_or_holiday" and run_date and run_date != review_date:
        title  = f"📒 节假日复盘（{run_date} 触发，回顾 {review_date}）"
        verdict_label = f"**回顾 {review_date}**"
    else:
        title  = f"📒 收盘复盘 {review_date}"
        verdict_label = "**今日判断**"

    md = [f"## {title}\n", f"{verdict_label}：{verdict}\n"]
    sections = sections or {}

    def _render_section(label: str, data: dict):
        if not data:
            return
        md.append(f"\n**{label}**：")
        if data.get("verdict"):
            md.append(f"> {data.get('verdict')}")
        for sub_label, key, icon in (
            ("亮点", "highlights", "✓"),
            ("反思", "lessons", "⚠️"),
            ("下一交易日关注", "tomorrow_focus", "🔍"),
        ):
            items = data.get(key) or []
            if items:
                md.append(f"{sub_label}：")
                for x in items:
                    md.append(f"- {icon} {x}")

    if sections:
        _render_section("持仓追踪复盘", sections.get("tracking_review") or {})
        _render_section("实盘运营复盘", sections.get("live_review") or {})
        thoughts = sections.get("integration_thoughts") or []
        if thoughts:
            md.append("\n**联动思考**：")
            for x in thoughts:
                md.append(f"- {x}")
    elif highlights:
        md.append("**亮点**：")
        for x in highlights:
            md.append(f"- {x}")
    if not sections and lessons:
        md.append("\n**反思**：")
        for x in lessons:
            md.append(f"- ⚠️ {x}")
    if not sections and tomorrow_focus:
        md.append("\n**下一交易日关注**：")
        for x in tomorrow_focus:
            md.append(f"- 🔍 {x}")

    if (trigger_execution_audit or {}).get("status") == "error":
        scopes = (trigger_execution_audit or {}).get("scopes") or {
            "tracker_buy": trigger_execution_audit or {},
        }
        missed_by_scope = {
            scope: report.get("counts", {}).get("triggered_but_not_executed", 0)
            for scope, report in scopes.items()
        }
        invalid_window_by_scope = {
            scope: report.get("counts", {}).get("executed_outside_eligible_window", 0)
            for scope, report in scopes.items()
        }
        unconfirmed_by_scope = {
            scope: report.get("counts", {}).get("executed_without_confirmed_trigger", 0)
            for scope, report in scopes.items()
        }
        labels = {"tracker_buy": "待买", "tracker_sell": "待卖"}
        missed_summary = "、".join(
            f"{labels.get(scope, scope)} {count} 个"
            for scope, count in missed_by_scope.items() if count
        )
        invalid_summary = "、".join(
            f"{labels.get(scope, scope)} {count} 个"
            for scope, count in invalid_window_by_scope.items() if count
        )
        unconfirmed_summary = "、".join(
            f"{labels.get(scope, scope)} {count} 个"
            for scope, count in unconfirmed_by_scope.items() if count
        )
        if missed_summary:
            md.append(
                f"\n**触发执行审计告警**：发现 tracker {missed_summary}条件已满足但未执行；"
                "已保留分钟证据，需排查修复。"
            )
        if invalid_summary:
            md.append(
                f"\n**非交易窗口成交告警**：发现 tracker {invalid_summary}候选在当日尚不具备资格时成交；"
                "需核对执行链路并修正账户记录。"
            )
        if unconfirmed_summary:
            md.append(
                f"\n**未确认即成交告警**：发现 tracker {unconfirmed_summary}候选未能复现完整触发条件却已成交；"
                "需按执行违规复盘，不能归因成正常策略亏损。"
            )
        for scope, report in scopes.items():
            for item in (
                row for row in report.get("items", [])
                if row.get("state") == "triggered_but_not_executed"
            ):
                trigger = item.get("trigger") or {}
                md.append(
                    f"- [{labels.get(scope, scope)}] "
                    f"{item.get('name') or item.get('code')}({item.get('code')}) "
                    f"{trigger.get('time') or '时间缺失'} @ "
                    f"{float(trigger.get('price') or 0):.2f}；"
                    f"{trigger.get('reason') or item.get('reason') or '执行链路未落仓'}"
                )
            for item in (
                row for row in report.get("items", [])
                if row.get("state") == "executed_without_confirmed_trigger"
            ):
                evidence = item.get("execution_evidence") or {}
                md.append(
                    f"- [{labels.get(scope, scope)}] "
                    f"{item.get('name') or item.get('code')}({item.get('code')}) "
                    f"{evidence.get('time') or '成交时间缺失'}；{item.get('reason') or '未确认即成交'}"
                )
            for item in (
                row for row in report.get("items", [])
                if row.get("state") == "executed_outside_eligible_window"
            ):
                evidence = item.get("execution_evidence") or {}
                md.append(
                    f"- [{labels.get(scope, scope)}] "
                    f"{item.get('name') or item.get('code')}({item.get('code')}) "
                    f"{evidence.get('time') or '成交时间缺失'}；{item.get('reason') or '非交易窗口成交'}"
                )

    content = "\n".join(md)
    expected = len(notifier.targets) * (
        len(notifier._split_content(content)) if len(content) > notifier.MAX_MSG_LEN else 1
    )
    delivered = notifier._send_markdown(title, content)
    return {
        "delivered": delivered,
        "expected": expected,
        "failed": max(0, expected - delivered),
    }
