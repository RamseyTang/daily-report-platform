"""量化 TopN 准入（admission.mode = "quant_topn"）。

取代旧的“官方原件 / 现金桥 / 20% 安全边际 / 独审”人工准入：
直接使用 StockRecommender.select_candidate_details 的综合排序分（新闻直连 + 行业共振 +
相对强度 + 流动性 + 估值风险降权 + 结构化因子），只保留可交易性/风险排除项，
每日取前 N 只生成结构化回踩触发规则，进入现有待触发池（模拟盘执行）。

数据缺口（资金流/财务/技术因子/日K）只降权：每只候选输出 data_completeness（0-1），
调整分 = 原分 - gap_penalty × (1 - data_completeness)，不会因缺数据被排除。
"""
from __future__ import annotations

import json
from typing import Dict, Iterable, List
from app.services.condition_grammar import build_close_price, generated_condition_issue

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
    "gap_penalty": 4.0,      # 数据完全缺失时最多扣的分
    "sector_cap": 2,         # 同一行业每日最多入选数
    "max_hold_days": 5,
    "entry_k_pct": 2.0,      # 限价买入价 = 信号日收盘 × (1-2%)
    "entry_valid_days": 3,
    "max_run5_pct": 15.0,
    "max_atr_pct": 10.0,
    "signal_date": None,     # 信号日（行情日），用于计算 valid_until
    # 顺势回撤（默认关闭 = 旧行为；由 strategy.* 配置开启，见 short_strategy）
    "entry_mode": "limit_k",
    "pullback_ma": 10,
    "pullback_buffer_pct": 1.0,
    "require_trend": False,
    "require_macd_nonneg": False,
    "max_run10_pct": 0.0,
    "max_dist_ma20_pct": 0.0,
    "near_high_pct": 0.0,
    "negative_news_min_score": 6.5,
}


def _num(v, default=0.0) -> float:
    try:
        f = float(v)
        return f if f == f else default
    except (TypeError, ValueError):
        return default


def is_quant_mode(db) -> bool:
    try:
        from app.models.config import SystemConfig
        row = db.query(SystemConfig).filter_by(key="admission.mode").first()
        return bool(row and row.value and str(json.loads(row.value)).strip().lower() == "quant_topn")
    except Exception:
        return False


def data_completeness(factor: Dict | None) -> Dict:
    """候选数据完整度：技术/资金流/财务三项是否可用 + 因子置信度。"""
    f = factor or {}
    parts = {
        "technical": f.get("technical_score") is not None,
        "money_flow": f.get("money_flow_score") is not None,
        "finance": f.get("quality_score") is not None,
    }
    ratio = sum(parts.values()) / len(parts)
    conf = f.get("data_confidence")
    if conf is not None:
        ratio = (ratio + max(0.0, min(1.0, _num(conf) / 100.0))) / 2
    if not f:
        ratio = 0.0
    return {"score": round(ratio, 3), "missing": [k for k, ok in parts.items() if not ok] if f else ["factors"]}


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
    pf = item.get("_pf") or {}
    if cfg.get("entry_mode") == "pullback_ma" and pf.get("ma10"):
        return build_pullback_rec(item, cfg, pf)
    # 限价入场：买入价 P = 信号日收盘 × (1-k%)；只在价格回落到 P 及以下时成交，不立即买入
    buy = round(price * (1 - float(cfg["entry_k_pct"]) / 100), 2)
    low = round(buy * 0.97, 2)        # 跌穿 P 超过 3% 不再接（防急跌）
    high = buy
    guard = round(buy * 0.98, 2)
    stop = round(buy * (1 - cfg["stop_loss_pct"] / 100), 2)   # 止损按买入价计算
    valid_days = int(cfg.get("entry_valid_days") or 3)
    valid_until = ""
    try:
        from datetime import date as _date
        from app.services.short_strategy import add_trading_days
        sd = cfg.get("signal_date")
        sd = _date.fromisoformat(str(sd)[:10]) if sd else None
        if sd:
            valid_until = add_trading_days(sd, valid_days).isoformat()
    except Exception:
        valid_until = ""
    reasons = "、".join(item.get("reasons") or [])
    completeness = item.get("_completeness") or {"score": None, "missing": []}
    return {
        "code": item["code"],
        "name": info.get("name", ""),
        "sector": item.get("sector") or info.get("industry") or "",
        "reason": f"量化TopN：综合分{round(_num(item.get('_adj_score', item.get('score'))), 2)}（{reasons}）",
        "catalyst": "新闻直连" if item.get("event_bucket") == "company_event" else "供应链传导" if item.get("event_bucket") == "supply_chain" else "行业新闻共振",
        "position_size": f"轻仓{int(cfg['position_pct'])}%",
        "position_pct": cfg["position_pct"],
        "holding_type": "短线1-2周",
        "target_price": round(buy * (1 + cfg["target_pct"] / 100), 2),
        "stop_loss": stop,
        "buy_price": buy,
        "valid_until": valid_until,
        "entry_valid_days": valid_days,
        "candidate_valid_days": valid_days + 1,
        "max_active_days": valid_days + 1,
        "entry_mode": "limit_experimental",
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
        "invalidate_condition": build_close_price(stop),
        "invalidate_rules": [{"type": "close_price", "params": {"price": stop}}],
        "exit_plan": (f"【实验性】限价{buy:.2f}元买入（有效至{valid_until or str(valid_days) + '个交易日'}，不追高）；"
                      f"硬止损收盘-{cfg['stop_loss_pct']:g}%（{stop}元）；涨超8%后自高点回撤4%止盈；"
                      f"最长持有{int(cfg.get('max_hold_days', 5))}个交易日；利空新闻离场"),
        "quant_score": round(_num(item.get("_adj_score", item.get("score"))), 3),
        "raw_score": round(_num(item.get("score")), 3),
        "data_completeness": completeness.get("score"),
        "data_missing": completeness.get("missing"),
        "event_bucket": item.get("event_bucket"),
        "admission_source": "quant_topn",
        # 量化通道证据口径：个股直连新闻=S2（有公司级事实，但未经人工论点复核），行业共振=S3。
        # 不给 S1，避免冒充人工深度研究；缺省会让触发池以"证据等级未知"整体阻断。
        "evidence_level": "S2" if item.get("event_bucket") == "company_event" else "S3",
    }


def build_pullback_rec(item: Dict, cfg: Dict, pf: Dict) -> Dict:
    """顺势回撤：买入价 = MA10×1.01 限价，有效 5 个交易日；新闻只做否决与排序。"""
    from app.services.short_strategy import pullback_plan
    info = item.get("info") or {}
    plan = pullback_plan(pf, cfg, cfg.get("signal_date"), target_pct=float(cfg["target_pct"]))
    reasons = "、".join(item.get("reasons") or [])
    completeness = item.get("_completeness") or {"score": None, "missing": []}
    tech = (f"收盘{pf['close']:.2f}>MA20 {pf['ma20']:.2f}>MA60 {pf['ma60']:.2f}，MA20上行，"
            f"MACD柱{pf.get('macd_hist') or 0:+.3f}，5日{pf['run5']:+.1f}%")
    return {
        "code": item["code"],
        "name": info.get("name", ""),
        "sector": item.get("sector") or info.get("industry") or "",
        "reason": f"顺势回撤：{tech}；新闻排序分{round(_num(item.get('_adj_score', item.get('score'))), 2)}（{reasons}）",
        "catalyst": "新闻直连" if item.get("event_bucket") == "company_event" else "供应链传导" if item.get("event_bucket") == "supply_chain" else "行业新闻共振",
        "position_size": f"轻仓{int(cfg['position_pct'])}%",
        "position_pct": cfg["position_pct"],
        "holding_type": "短线≤5个交易日",
        "target_price": plan["target_price"],
        "stop_loss": plan["stop_loss"],
        "hard_stop_loss": plan["hard_stop_loss"],
        "intraday_hard_stop_pct": plan.get("intraday_hard_stop_pct", 0),
        "buy_price": plan["buy_price"],
        "valid_until": plan["valid_until"],
        "entry_valid_days": plan["entry_valid_days"],
        "candidate_valid_days": plan["candidate_valid_days"],
        "max_active_days": plan["max_active_days"],
        "entry_mode": "pullback_ma",
        "trigger_condition": plan["trigger_condition"],
        "trigger_rule": {**plan["trigger_rule"], "source": "quant_topn"},
        "invalidate_condition": plan["invalidate_condition"],
        "invalidate_rules": plan.get("invalidate_rules") or [],
        "exit_plan": plan["exit_plan"],
        "quant_score": round(_num(item.get("_adj_score", item.get("score"))), 3),
        "raw_score": round(_num(item.get("score")), 3),
        "data_completeness": completeness.get("score"),
        "data_missing": completeness.get("missing"),
        "event_bucket": item.get("event_bucket"),
        "admission_source": "quant_topn",
        "evidence_level": "S2" if item.get("event_bucket") == "company_event" else "S3",
    }


def quant_topn(details: Iterable[Dict], *, existing_codes: Iterable[str] = (), config: Dict | None = None,
               factor_map: Dict[str, Dict] | None = None, price_features: Dict[str, Dict] | None = None,
               negative_codes: Iterable[str] = ()) -> Dict:
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (config or {}).items() if v is not None})
    existing = {str(c) for c in existing_codes if c}
    neg_codes = {str(c) for c in negative_codes or ()}
    excluded: Dict[str, int] = {}
    picks: List[Dict] = []
    eligible: List[Dict] = []
    scored = []
    for item in details:
        item = dict(item)
        if factor_map is not None:
            comp = data_completeness(factor_map.get(item.get("code")))
            item["_completeness"] = comp
            item["_adj_score"] = _num(item.get("score")) - float(cfg["gap_penalty"]) * (1 - comp["score"])
        else:
            item["_adj_score"] = _num(item.get("score"))
        scored.append(item)
    for item in sorted(scored, key=lambda x: x["_adj_score"], reverse=True):
        why = exclusion_reason(item, existing, float(cfg["max_change_pct"]))
        if not why and item["_adj_score"] < float(cfg["min_score"]):
            why = "below_min_score"
        pf = (price_features or {}).get(item.get("code")) or {}
        if not why and str(item.get("code")) in neg_codes:
            why = "negative_news"
        if not why:
            from app.services.short_strategy import entry_filter_reason
            why = entry_filter_reason(pf or None, cfg) if (pf or cfg.get("require_trend")) else ""
        item["_pf"] = pf
        if why:
            excluded[why] = excluded.get(why, 0) + 1
            continue
        eligible.append(item)
    from app.services.short_strategy import apply_sector_cap
    chosen, capped = apply_sector_cap(eligible, int(cfg["top_n"]), int(cfg.get("sector_cap") or 0))
    picks = []
    for item in chosen:
        rec = build_rec(item, cfg)
        issue = generated_condition_issue(rec.get("invalidate_condition"))
        if issue:
            import logging
            logging.getLogger(__name__).warning(
                "[quant_topn] skip candidate %s: generated invalidate_condition failed self-check: %s | %s",
                rec.get("code"), issue, rec.get("invalidate_condition"),
            )
            excluded["invalidate_grammar"] = excluded.get("invalidate_grammar", 0) + 1
            continue
        if rec.get("invalidate_rules") is None and rec.get("entry_mode") != "pullback_ma":
            rec["invalidate_rules"] = [{"type": "close_price", "params": {"price": rec.get("stop_loss")}}]
        elif rec.get("entry_mode") == "pullback_ma":
            # pullback_plan already attached invalidate_rules when the self-check passed
            pass
        picks.append(rec)
    if capped:
        excluded["sector_cap"] = len(capped)
    return {
        "buy_recommendations": picks,
        "market_view": ("顺势回撤模式：趋势+防追高+MACD过滤，新闻只做否决与排序，MA10×1.01 限价、有效5日，模拟盘执行"
                        if cfg.get("entry_mode") == "pullback_ma" else
                        "量化TopN模式：按新闻+行情综合分排序（数据缺口降权），模拟盘执行"),
        "sector_focus": sorted({p["sector"] for p in picks if p.get("sector")}),
        "risk_warning": "规则化选股，非投资建议；实盘自动执行保持暂停",
        "admission_mode": "quant_topn",
        "admission_stats": {"considered": sum(excluded.values()) + len(picks), "picked": len(picks), "excluded": excluded},
    }


def rule_report(analyzed_news: List[Dict]):
    """量化模式下的综合报告（不调用 LLM）：summary/risks/operations。"""
    def _score(n):
        s = n.get("score")
        return s if isinstance(s, (int, float)) else -1
    top = sorted([n for n in analyzed_news or [] if isinstance(n, dict)], key=_score, reverse=True)[:5]
    lines = "；".join(f"{str(n.get('title') or '')[:30]}({_score(n)})" for n in top)
    summary = [{"title": "今日高分资讯", "content": lines or "无"}]
    risks = [{"level": "中", "risk": "规则化报告未经 LLM 综合研判", "suggestion": "以模拟盘结果为准，非投资建议"}]
    return summary, risks, []

