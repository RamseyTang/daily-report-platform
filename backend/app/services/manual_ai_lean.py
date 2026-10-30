"""精简的手动 AI 打分通道（manual_ai.lean_scoring = "on"，默认开）。

- 只把预筛后的新闻放入 pipeline_scoring 任务（基础上限 news.prefilter_max_items=300；重大事件超出时
  自动放宽到 news.prefilter_hard_cap=500，见 news_prefilter）；
  被预筛掉的新闻以 2 分规则低分写入阶段缓存 prefilter_dropped，应用结果时一并入库。
- 输入只含紧凑字段：i(序号) t(标题) c(正文前 200 字) s(来源) p(时间) k(预筛命中的事件类别)。
- 输出可用紧凑格式，只列出值得关注的新闻，其余用 default_score 统一兜底：
    {"default_score": 3, "items": [{"i": 0, "s": 8.5, "sec": "半导体", "snt": "利好", "b": "一句话"}]}
  也兼容旧格式（完整 items，含 index/score/...）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

COMPACT_KEYS = {
    "i": "index", "s": "score", "sec": "sector", "snt": "sentiment", "b": "brief",
    "op": "operation", "r": "risk", "md": "market_direction", "cl": "core_logic",
    "ch": "supply_chain", "up": "supply_chain_codes",
}
CONTENT_CHARS = 200

LEAN_SCHEMA = {
    "format": {"default_score": "0-10，未列出的新闻统一使用该分（建议 2-4）",
               "items": [{"i": "新闻序号(int)", "s": "分数 0-10", "sec": "板块(可选)", "snt": "利好/利空/中性(可选)",
                          "b": "一句话摘要(可选)", "op": "操作建议(可选)", "r": "风险(可选)",
                          "ch": "供应链节点 chain/node，如 ai_compute/hbm (可选)", "up": "受益卡点股票代码列表，如 [\"688347\"] (可选)"}]},
    "rules": [
        "只需列出值得关注（建议 ≥6 分）或明显利空的新闻；其余由 default_score 覆盖",
        "每个 i 最多出现一次，范围 0..count-1",
        "分数含义：≥8 高价值（直接影响个股/板块且可交易），6.5-8 中价值，<6.5 低价值",
        "最好在 b/sec 中写出受益公司名或板块，便于候选股匹配",
        "ch/up 可选：判断新闻冲击的产业链节点和真正的瓶颈（卡点）供应商；不填则按 data/supply_chain/chains.yaml 自动传导",
    ],
    "example": {"default_score": 3, "items": [
        {"i": 0, "s": 8.5, "sec": "半导体", "snt": "利好", "b": "某公司获大额订单，受益标的XX"},
        {"i": 7, "s": 6.8, "sec": "银行", "snt": "利好", "b": "降准预期升温"},
    ]},
}


def lean_enabled(db) -> bool:
    try:
        from app.services.config_service import get_config
        value = get_config(db, "manual_ai.lean_scoring")
    except Exception:
        value = None
    return str(value if value is not None else "on").strip().lower() not in ("off", "false", "0")


def build_lean_scoring_input(run_id: int, news: List[Dict], *, scoring_config: Optional[dict] = None,
                             prefilter_stats: Optional[dict] = None) -> dict:
    rows = []
    for idx, item in enumerate(news or []):
        rows.append({
            "i": idx,
            "t": str(item.get("title") or "")[:120],
            "c": str(item.get("content") or item.get("brief") or "")[:CONTENT_CHARS],
            "s": str(item.get("source") or "")[:20],
            "p": str(item.get("pub_time") or "")[:16],
            "k": ",".join((item.get("_prefilter") or {}).get("hits") or [])[:40],
        })
    return {
        "run_id": run_id,
        "task_type": "pipeline_scoring",
        "lean": True,
        "count": len(rows),
        "prefilter": prefilter_stats or {},
        "scoring_config": scoring_config or {},
        "output_schema": LEAN_SCHEMA,
        "news": rows,
    }


def prepare_manual_scoring(db, run_id: int, raw_news: List[Dict], stage_cache) -> Tuple[List[Dict], Optional[dict]]:
    """返回 (送人工打分的新闻, 精简输入)。lean 关闭时返回 (raw_news, None) 走旧逻辑。"""
    if not lean_enabled(db):
        return raw_news, None
    from app.services.news_prefilter import (prefilter_with_stats, dropped_as_scored, load_company_names,
                                             prefilter_limits)
    load_company_names(db)
    max_items, hard_cap = prefilter_limits(db)
    kept, dropped, pstats = prefilter_with_stats(raw_news, max_items=max_items, hard_cap=hard_cap)
    reasons: Dict[str, int] = {}
    for _, why in dropped:
        reasons[why] = reasons.get(why, 0) + 1
    stats = {"raw": len(raw_news), "kept": len(kept), "dropped": len(dropped), "reasons": reasons, **pstats}
    if pstats.get("raised"):
        import logging
        logging.getLogger(__name__).warning(f"[prefilter] {pstats.get('reason')}")
    stage_cache.set("raw_news_before_prefilter_count", len(raw_news))
    stage_cache.set("raw_news", kept)
    stage_cache.set("prefilter_dropped", dropped_as_scored(dropped))
    stage_cache.set("prefilter_stats", stats)
    try:
        from app.services.config_service import get_scoring_config_dict
        scoring = get_scoring_config_dict(db)
        scoring_config = {k: scoring.get(k) for k in ("high_value_threshold", "mid_value_threshold") if k in scoring}
    except Exception:
        scoring_config = {}
    return kept, build_lean_scoring_input(run_id, kept, scoring_config=scoring_config, prefilter_stats=stats)


def expand_lean_output(output: Any, sources: List[Dict]) -> Any:
    """把紧凑输出展开为完整覆盖的 items；旧格式原样返回。不合法时抛 ValueError。"""
    if isinstance(output, str):
        output = json.loads(output)
    if not isinstance(output, dict):
        return output
    items = output.get("items")
    default = output.get("default_score")
    if not isinstance(items, list):
        raise ValueError("输出必须包含 items 数组")
    if default is None and not any(isinstance(r, dict) and "i" in r for r in items):
        return output  # 旧完整格式：交给原有校验
    expanded, seen = [], set()
    for row in items:
        if not isinstance(row, dict):
            raise ValueError("items 中每项必须是对象")
        full = {COMPACT_KEYS.get(k, k): v for k, v in row.items()}
        idx = full.get("index")
        if type(idx) is not int or not 0 <= idx < len(sources):
            raise ValueError(f"非法序号 i={idx!r}（范围 0..{len(sources) - 1}）")
        if idx in seen:
            raise ValueError(f"序号重复 i={idx}")
        score = full.get("score")
        if "scoring_status" not in full and (type(score) not in (int, float) or not 0 <= score <= 10):
            raise ValueError(f"i={idx} 的分数必须是 0..10 的数字")
        if "supply_chain" in full and not isinstance(full["supply_chain"], str):
            raise ValueError(f"i={idx} 的 ch 必须是字符串 chain/node")
        if "supply_chain_codes" in full:
            up = full["supply_chain_codes"]
            if isinstance(up, str):
                up = [up]
            if not isinstance(up, list) or not all(isinstance(c, str) and re.fullmatch(r"\d{6}", c) for c in up):
                raise ValueError(f"i={idx} 的 up 必须是 6 位股票代码列表")
            full["supply_chain_codes"] = up
        seen.add(idx)
        expanded.append(full)
    if default is not None:
        if type(default) not in (int, float) or not 0 <= default <= 10:
            raise ValueError("default_score 必须是 0..10 的数字")
        for idx, src in enumerate(sources):
            if idx not in seen:
                expanded.append({"index": idx, "score": float(default),
                                 "brief": str(src.get("title") or "")[:40], "rule": "manual_default_score"})
    elif len(seen) != len(sources):
        raise ValueError(f"未提供 default_score 时必须覆盖全部 {len(sources)} 条，目前 {len(seen)} 条")
    out = {k: v for k, v in output.items() if k not in ("items", "default_score")}
    out["items"] = sorted(expanded, key=lambda r: r["index"])
    return out
