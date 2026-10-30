"""LLM 打分前的规则预筛：去重 / 噪声过滤 / 按关键词、个股、来源加权取前 N 条。

未进入前 N 的新闻不会丢失：以 score=2.0、rule="prefilter:<原因>" 的低分记录入库，
保证 analyzed_news 可追溯，同时不占用 LLM token。
配置：system_config `news.prefilter_max_items`（默认 300；<=0 表示关闭预筛）。
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

POSITIVE_KW = (
    "中标", "签订", "订单", "合同", "回购", "增持", "预增", "扭亏", "超预期", "获批", "批文", "量产",
    "涨价", "提价", "并购", "重组", "注资", "分红", "突破", "首发", "独家", "战略合作", "政策支持",
    "补贴", "国常会", "发改委", "工信部", "证监会", "央行", "降准", "降息",
)
NEGATIVE_KW = (
    "减持", "立案", "处罚", "问询", "预亏", "下修", "退市", "违约", "爆雷", "平仓", "诉讼", "停产", "召回",
)
NOISE_KW = (
    "盘前必读", "早盘", "午评", "收评", "龙虎榜", "融资融券余额", "今日涨停", "快讯合集", "直播", "抽奖",
)
SOURCE_WEIGHT = (
    ("cninfo", 1.0), ("巨潮", 1.0), ("research", 0.9), ("研报", 0.9), ("eastmoney", 0.8), ("东方财富", 0.8),
    ("ths", 0.7), ("同花顺", 0.7), ("sina", 0.6), ("新浪", 0.6), ("wallstreetcn", 0.6), ("华尔街", 0.6),
    ("tradingeasy", 0.5), ("finnhub", 0.3),
)
CODE_RE = re.compile(r"(?<![0-9])([036][0-9]{5})(?![0-9])")
_NORM_RE = re.compile(r"[\s\W_0-9]+", re.UNICODE)


def _norm(title: str) -> str:
    return _NORM_RE.sub("", title or "").lower()


def _source_weight(source: str) -> float:
    s = (source or "").lower()
    weights = [w for key, w in SOURCE_WEIGHT if key.lower() in s]
    return max(weights) if weights else 0.5


def priority(news: Dict) -> float:
    title = str(news.get("title") or "")
    text = title + " " + str(news.get("content") or "")[:300]
    pos = sum(1 for k in POSITIVE_KW if k in text)
    neg = sum(1 for k in NEGATIVE_KW if k in text)
    has_code = bool(CODE_RE.search(text))
    return round(2.0 * min(pos, 3) + 1.5 * min(neg, 2) + (2.0 if has_code else 0.0)
                 + 2.0 * _source_weight(str(news.get("source") or "")), 3)


def prefilter(raw_news: List[Dict], max_items: int = 300) -> Tuple[List[Dict], List[Tuple[Dict, str]]]:
    """返回 (送 LLM 的新闻, [(未送新闻, 原因)])。保持送审新闻的原始相对顺序。"""
    if max_items is None or max_items <= 0 or len(raw_news) <= max_items:
        return list(raw_news), []
    seen_exact, seen_prefix = set(), set()
    kept: List[Tuple[int, float, Dict]] = []
    dropped: List[Tuple[Dict, str]] = []
    for idx, news in enumerate(raw_news):
        title = str(news.get("title") or "")
        norm = _norm(title)
        if not norm:
            dropped.append((news, "empty_title"))
            continue
        if norm in seen_exact:
            dropped.append((news, "dup"))
            continue
        prefix = norm[:18]
        if len(norm) >= 18 and prefix in seen_prefix:
            dropped.append((news, "near_dup"))
            continue
        if any(k in title for k in NOISE_KW):
            dropped.append((news, "noise"))
            continue
        seen_exact.add(norm)
        seen_prefix.add(prefix)
        kept.append((idx, priority(news), news))
    ranked = sorted(kept, key=lambda x: (-x[1], x[0]))
    top = ranked[:max_items]
    dropped.extend((n, "low_priority") for _, _, n in ranked[max_items:])
    top.sort(key=lambda x: x[0])
    return [n for _, _, n in top], dropped


def dropped_as_scored(dropped: List[Tuple[Dict, str]]) -> List[Dict]:
    out = []
    for news, why in dropped:
        item = dict(news)
        item.update({
            "score": 2.0,
            "sector": item.get("sector") or "其他",
            "sentiment": item.get("sentiment") or "中性",
            "brief": str(item.get("title") or "")[:40],
            "market_direction": "",
            "rule": f"prefilter:{why}",
        })
        out.append(item)
    return out
