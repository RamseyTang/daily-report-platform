"""新闻情绪标签的唯一规范（打分提交、回测、模拟盘否决共用）。

规范值（CANONICAL）：利好 / 利空 / 中性 / 风险
- 利空、风险 都可触发否决/离场（VETO）；利好 只用于排序；中性 不参与。
- normalize(): 已知别名映射到规范值；空值返回 None；未知值返回 None（strict=True 时抛 ValueError）。
历史数据保留原值（analyzed_news.sentiment），规范值写入 analyzed_news.sentiment_norm。
"""
from __future__ import annotations

from typing import Optional

POSITIVE = "利好"
NEGATIVE = "利空"
NEUTRAL = "中性"
RISK = "风险"
CANONICAL = (POSITIVE, NEGATIVE, NEUTRAL, RISK)
VETO = frozenset({NEGATIVE, RISK})

ALIASES = {
    "利好": POSITIVE, "positive": POSITIVE, "bullish": POSITIVE, "正面": POSITIVE, "偏多": POSITIVE,
    "看多": POSITIVE, "pos": POSITIVE,
    "利空": NEGATIVE, "negative": NEGATIVE, "bearish": NEGATIVE, "负面": NEGATIVE, "偏空": NEGATIVE,
    "偏空待核": NEGATIVE, "看空": NEGATIVE, "neg": NEGATIVE,
    "风险": RISK, "风险待核": RISK, "risk": RISK, "中性偏空": RISK, "中性偏谨慎": RISK, "谨慎": RISK,
    "中性": NEUTRAL, "neutral": NEUTRAL, "中性偏好": NEUTRAL, "偏多待核": NEUTRAL, "待核": NEUTRAL,
    "unknown": NEUTRAL, "未知": NEUTRAL, "mixed": NEUTRAL,
    "中性偏多": NEUTRAL, "中性偏利好": NEUTRAL, "中性偏好多": NEUTRAL, "偏好": NEUTRAL, "边际利好": POSITIVE,
    "中性偏利空": RISK, "中性偏空能源": RISK,
}


def normalize(value, *, strict: bool = False) -> Optional[str]:
    s = str(value or "").strip()
    if not s:
        if strict:
            raise ValueError("情绪为空（必须是 利好/利空/中性/风险）")
        return None
    out = ALIASES.get(s) or ALIASES.get(s.lower())
    if out is None and strict:
        raise ValueError(f"未知情绪标签 {s!r}（必须是 利好/利空/中性/风险 或其已知别名）")
    return out


def is_veto(value) -> bool:
    return normalize(value) in VETO


def is_positive(value) -> bool:
    return normalize(value) == POSITIVE


def sql_case(col: str = "sentiment") -> str:
    """SQLite CASE 表达式：把 col 映射为规范值（未知/空 -> NULL）。用于触发器与回填。"""
    parts = []
    for k, v in ALIASES.items():
        parts.append(f"WHEN lower(trim({col}))='{k.lower()}' THEN '{v}'")
    return "CASE " + " ".join(parts) + " ELSE NULL END"