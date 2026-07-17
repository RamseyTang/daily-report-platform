"""
复盘上下文构造（学习闭环的关键模块）

把 DailyRetrospect 表里最近 N 条复盘的 verdict / lessons / tomorrow_focus
整理成一段格式化文本，供下游 AI 调用注入：
  - 持仓追踪 review_positions
  - 买入推荐 recommend_buys
  - 实盘建议 generate_live_advice

设计原则：
- 单一函数 build_retrospect_context() 输出统一文本，避免每个调用方各自实现
- 控制 token 消耗：默认最近 3-5 天，每条只取 lessons + tomorrow_focus 摘要
- 失败容错：DB 查不到 / 表不存在都返回空串，不影响下游主流程
- 输出明确标注"反思"和"关注事件"，让 AI 知道这是"过去判断的错误"和"未来应该看的"
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import desc
from app.utils.time_utils import local_today

logger = logging.getLogger(__name__)


def _safe_loads(s, default):
    try:
        return json.loads(s) if s else default
    except Exception:
        return default


def _section_lines(label: str, section: dict, max_lessons: int, max_focus: int) -> list[str]:
    if not isinstance(section, dict):
        return []
    lines = []
    verdict = (section.get("verdict") or "").strip()
    lessons = (section.get("lessons") or [])[:max_lessons]
    focus = (section.get("tomorrow_focus") or [])[:max_focus]
    if not (verdict or lessons or focus):
        return []
    lines.append(f"    【{label}】{verdict}")
    if lessons:
        lines.append("      ⚠ 反思：")
        for x in lessons:
            lines.append(f"        - {str(x)[:80]}")
    if focus:
        lines.append("      🔍 关注：")
        for x in focus:
            lines.append(f"        - {str(x)[:80]}")
    return lines


def build_retrospect_context(
    db: Session,
    days: int = 5,
    max_records: int = 3,
    max_lessons_per_day: int = 3,
    max_focus_per_day: int = 3,
    as_of_date: Optional[date] = None,
) -> str:
    """构造一段复盘上下文文本，可直接注入到 AI prompt。

    Args:
        db: 数据库 session
        days: 只取最近 N 天的复盘（默认 5 天，覆盖一周）
        max_records: 最多取 N 条（避免拉爆 token）
        max_lessons_per_day: 每天最多取几条反思
        max_focus_per_day:   每天最多取几条关注事件

    Returns:
        - 有数据：多行 markdown 风格文本
        - 无数据：空串（调用方应自行处理空串场景，prompt 中跳过该段）
    """
    try:
        from app.models.daily_retrospect import DailyRetrospect
        anchor = as_of_date or local_today()
        cutoff = anchor - timedelta(days=days)
        rows = (
            db.query(DailyRetrospect)
              .filter(DailyRetrospect.date >= cutoff)
              .filter(DailyRetrospect.date < anchor)
              .order_by(desc(DailyRetrospect.date))
              .limit(max_records)
              .all()
        )
    except Exception as e:
        # 表不存在 / 查询异常都不阻塞主流程
        logger.debug(f"[retrospect_ctx] 查询失败: {type(e).__name__} {e}")
        return ""

    if not rows:
        return ""

    lines = []
    for r in rows:
        verdict        = (r.verdict or "").strip()
        lessons        = _safe_loads(r.lessons, [])[:max_lessons_per_day]
        tomorrow_focus = _safe_loads(r.tomorrow_focus, [])[:max_focus_per_day]
        metrics = _safe_loads(getattr(r, "metrics_json", None), {})
        sections = metrics.get("retrospect_sections") if isinstance(metrics, dict) else {}
        if not (verdict or lessons or tomorrow_focus or sections):
            continue
        lines.append(f"  📅 {r.date}：{verdict}")
        if sections:
            lines.extend(_section_lines(
                "持仓追踪复盘",
                sections.get("tracking_review") or {},
                max_lessons_per_day,
                max_focus_per_day,
            ))
            lines.extend(_section_lines(
                "实盘运营复盘",
                sections.get("live_review") or {},
                max_lessons_per_day,
                max_focus_per_day,
            ))
            thoughts = (sections.get("integration_thoughts") or [])[:2]
            if thoughts:
                lines.append("    【联动思考】")
                for x in thoughts:
                    lines.append(f"      - {str(x)[:80]}")
            continue
        if lessons:
            lines.append(f"    ⚠ 反思：")
            for x in lessons:
                lines.append(f"      - {str(x)[:80]}")
        if tomorrow_focus:
            lines.append(f"    🔍 关注：")
            for x in tomorrow_focus:
                lines.append(f"      - {str(x)[:80]}")

    if not lines:
        return ""
    return "\n".join(lines)


def has_retrospect(db: Session, days: int = 5, as_of_date: Optional[date] = None) -> bool:
    """快速判断最近 N 天是否有任何复盘记录"""
    try:
        from app.models.daily_retrospect import DailyRetrospect
        anchor = as_of_date or local_today()
        cutoff = anchor - timedelta(days=days)
        return (
            db.query(DailyRetrospect)
              .filter(DailyRetrospect.date >= cutoff)
              .filter(DailyRetrospect.date < anchor)
              .first()
            is not None
        )
    except Exception:
        return False
