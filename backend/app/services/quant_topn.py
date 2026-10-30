"""量化 TopN 准入（admission.mode = "quant_topn"）。

取代旧的“官方原件 / 现金桥 / 20% 安全边际 / 独审”人工准入：
直接使用 StockRecommender.select_candidate_details 的综合排序分（新闻直连 + 行业共振 +
相对强度 + 流动性 + 估值风险降权 + 结构化因子），只保留可交易性/风险排除项，
每日取前 N 只生成结构化回踩触发规则，进入现有待触发池（模拟盘执行）。
缺资金流/财务数据只降权（select_candidate_details 已对因子置信度降权），不阻断。
"""
from __future__ import annotations

from typing import Dict, Iterable, List

DEFAULTS = {
    "top_n": 5,
    "position_pct": 10,      # 单票仓位 %
    "stop_loss_pct": 6.0,    # 硬止损 %
    "target_pct": 10.0,      # 目标涨幅 %
    "entry_low_pct": 3.0,    # 回踩区间下沿 = 参考价 * (1-3%)
    "entry_high_pct": 1.0,   # 回踩区间上沿 = 参考价 * (1+1%)
    "max_chase_pct": 3.0,
    "max_change_pct": 9.0,   # 当日涨幅 >=9% 视为追高/涨停买不进
    "min_score": 0.0,
}


def _num(v, default=0.0) -> float:
    try:
        f = float(v)
        return f if f == f else default
    except (TypeError, ValueError):
        return default


def exclusion_reason(item: Dict, existing: set, max_change_pct: float) -> str:
    info = item.get("info") or {}
    code = item.get("code") or ""
    name = str(info.get("name") or "")
    if item.get("forced") or code in existing:
        return "already_held_or_watched"
    if "ST" in name.upper() or "退" in name:
        return "st"
    if item.get("event_bucket") == "market_factor":
        return "no_news_catalyst"
    if _num(info.get("price")) <= 0:
        return "no_price"
    if _num(info.get("change_pct")) >= max_change_pct:
        return "chasing_or_limit_up"
    return ""


def build_rec(item: Dict, cfg: Dict) -> Dict:
    info = item.get("info") or {}
    price = _num(info.get("price"))
    low = round(price * (1 - cfg["entry_low_pct"] / 100), 2)
    high = round(price * (1 + cfg["entry_high_pct"] / 100), 2)
    guard = round(low * 0.99, 2)
    reasons = "、".join(item.get("reasons") or [])
    return {
        "code": item["code"],
        "name": info.get("name", ""),
        "sector": item.get("sector") or info.get("industry") or "",
        "reason": f"量化TopN：综合分{round(_num(item.get('score')), 2)}（{reasons}）",
        "catalyst": "新闻直连" if item.get("event_bucket") == "company_event" else "行业新闻共振",
        "position_size": f"轻仓{int(cfg['position_pct'])}%",
        "position_pct": cfg["position_pct"],
        "holding_type": "短线1-2周",
        "target_price": round(price * (1 + cfg["target_pct"] / 100), 2),
        "stop_loss": round(price * (1 - cfg["stop_loss_pct"] / 100), 2),
        "trigger_condition": f"现价位于{low:.2f}-{high:.2f}元",
        "trigger_rule": {
            "trigger_type": "pullback",
            "price_min": low,
            "price_max": high,
            "confirm_required": True,
            "confirm_condition": f"连续15分钟不破{guard:.2f}元",
            "max_chase_pct": cfg["max_chase_pct"],
            "version": 1,
            "source": "quant_topn",
        },
        "invalidate_condition": f"收盘跌破{round(price * (1 - cfg['stop_loss_pct'] / 100), 2)}元",  # 10日时间退出由持仓规则处理（Phase 3）
        "quant_score": round(_num(item.get("score")), 3),
        "event_bucket": item.get("event_bucket"),
        "admission_source": "quant_topn",
    }


def quant_topn(details: Iterable[Dict], *, existing_codes: Iterable[str] = (), config: Dict | None = None) -> Dict:
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (config or {}).items() if v is not None})
    existing = {str(c) for c in existing_codes if c}
    excluded: Dict[str, int] = {}
    picks: List[Dict] = []
    for item in sorted(details, key=lambda x: _num(x.get("score")), reverse=True):
        why = exclusion_reason(item, existing, float(cfg["max_change_pct"]))
        if not why and _num(item.get("score")) < float(cfg["min_score"]):
            why = "below_min_score"
        if why:
            excluded[why] = excluded.get(why, 0) + 1
            continue
        if len(picks) < int(cfg["top_n"]):
            picks.append(build_rec(item, cfg))
    return {
        "buy_recommendations": picks,
        "market_view": "量化TopN模式：按新闻+行情综合分排序，模拟盘执行",
        "sector_focus": sorted({p["sector"] for p in picks if p.get("sector")}),
        "risk_warning": "规则化选股，非投资建议；实盘自动执行保持暂停",
        "admission_mode": "quant_topn",
        "admission_stats": {"considered": sum(excluded.values()) + len(picks), "picked": len(picks), "excluded": excluded},
    }
