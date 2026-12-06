"""组合级影子对照（portfolio-shadow-v1）：只记录，不下单、不推送、不影响 live。

- 输入（冻结）：每个信号日的候选池 shadow_candidate_pools（优先 live pipeline 钩子落盘的
  legacy/data/shadow_pools/*.json；缺失时用 DB 快照 + 当日 run 新闻 + 本地因子离线重建，与盘前推荐同口径）。
- 规则：与 live 同一 quant_topn / short_strategy 代码与 strategy.* 配置（只读）；各变体只改一处。
- 撮合（日线近似）：次日起 最低价<=限价 即成交（价=min(开盘, 限价)）；盘中 -8% 保险止损
  （价=min(开盘, 止损价)）；收盘 -6% / 破MA20或MA20拐头 / 利空 / 持有到期 按收盘价离场；T+1。
- 费用同 paper_mirror：佣金 0.025% 最低 5 元、卖出印花税 0.05%、过户费 0.001%；每变体名义本金 20 万。
- 派生结果（events/daily）每次从冻结输入 + 日K 重算（幂等）；候选池一旦写入不再改写。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date
from math import floor
from pathlib import Path
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

ENGINE_VERSION = "portfolio-shadow-v1"
HOLDOUT_START = "2026-11-02"
NOTIONAL = 200000.0
LOT = 100
POOL_DIR = Path(__file__).resolve().parents[2] / "legacy" / "data" / "shadow_pools"
HIGH_NEWS_SCORE = 8.0  # analysis_runs.high_value_threshold（高价值档）
EXPIRY_ENGINE = 'portfolio-shadow-v1-s5'
EXPIRY_VARIANTS = {'S5_expiry_review': {'label': 'S5 到期评估', 'expiry_review': True, 'max_hold_days_hard': 15}}

VARIANTS: Dict[str, Dict] = {
    "baseline": {"label": "基线（复刻live规则）"},
    "S1a_news7": {"label": "S1a 高确信：关联新闻>=7+技术入场+环境有利", "high_conviction": 7.0},
    "S1b_news8": {"label": "S1b 高确信：关联新闻>=8（原S1）+技术入场+环境有利", "high_conviction": 8.0},
    "S2_regime_off": {"label": "S2 环境不利空仓（不利时0槽）", "slots_unfavorable": 0},
    "S3_trailing": {"label": "S3 移动止损：去掉5日到期，收盘较持仓后最高价-8%离场", "trailing_pct": 8.0},
}
NOT_IMPLEMENTED = {
    "S4_fundamentals": "库内无业绩预告/超预期/分析师评级结构化数据（stock_factors 只有已披露同比、研报采集器无入库）；不接付费API，跳过",
}


def fees(amount: float, side: str) -> float:
    from app.services.paper_mirror import fees as _fees
    return _fees(amount, side)


# ───────────────────────── 候选池 ─────────────────────────

def _f(v, d=None):
    try:
        x = float(v)
        return x if x == x else d
    except (TypeError, ValueError):
        return d


def linked_news_scores(analyzed_news, items) -> Dict[str, float]:
    """候选 -> 点名该股（代码或名称）且情绪非利空的新闻最高分。"""
    from app.services.sentiment import is_veto
    pairs = [(str(i.get("code") or ""), str(((i.get("info") or {}).get("name")) or i.get("name") or "")) for i in items]
    out: Dict[str, float] = {}
    for n in analyzed_news or []:
        if not isinstance(n, dict):
            continue
        s = _f(n.get("score"))
        if s is None or is_veto(n.get("sentiment") or ""):
            continue
        text_ = f"{n.get('title') or ''} {n.get('brief') or ''}"
        for code, name in pairs:
            if code and (code in text_ or (len(name) >= 2 and name in text_)):
                out[code] = max(out.get(code, 0.0), s)
    return out


def build_pool_payload(*, market_date, run_id, details, factor_map, price_feats, negative_codes, regime,
                       analyzed_news, source, recs=None) -> Dict:
    keep_f = ("technical_score", "money_flow_score", "quality_score", "data_confidence")
    comp = []
    for d in details or []:
        info = d.get("info") or {}
        comp.append({
            "code": d.get("code"), "score": d.get("score"), "event_bucket": d.get("event_bucket"),
            "sector": d.get("sector") or "", "forced": bool(d.get("forced")), "reasons": list(d.get("reasons") or []),
            "info": {k: info.get(k) for k in ("name", "price", "change_pct", "industry")},
        })
    codes = [c["code"] for c in comp]
    fm = None if factor_map is None else {c: {k: (factor_map.get(c) or {}).get(k) for k in keep_f}
                                          for c in codes if factor_map.get(c)}
    from app.services.shadow_conditions import slim_stored_rec
    rec_map = {}
    recs_out = []
    for rec in recs or []:
        if not isinstance(rec, dict) or not rec.get("code"):
            continue
        slim = slim_stored_rec(rec)
        recs_out.append(slim)
        rec_map[str(rec["code"])] = slim
    payload = {
        "engine_version": ENGINE_VERSION, "market_date": str(market_date)[:10], "run_id": run_id, "source": source,
        "details": comp, "factor_map": fm,
        "price_features": {c: v for c, v in (price_feats or {}).items() if c in set(codes)},
        "negative_codes": sorted({str(c) for c in negative_codes or ()}),
        "regime": {k: (regime or {}).get(k) for k in ("as_of", "favorable", "index", "index_ma", "breadth", "reason")},
        "news_scores": linked_news_scores(analyzed_news, comp),
    }
    if recs_out:
        payload["buy_recommendations"] = recs_out
        payload["conditions"] = rec_map
    return payload


def capture_live_pool(*, market_date, run_id, details, factor_map, price_feats, negative_codes, regime,
                      analyzed_news, strategy_config=None, top_n=5, recs=None) -> Optional[str]:
    """live pipeline 钩子：把 quant_topn 的输入原样落 JSON（不碰 DB、不影响 live）。失败只记日志。"""
    try:
        payload = build_pool_payload(market_date=market_date, run_id=run_id, details=details, factor_map=factor_map,
                                     price_feats=price_feats, negative_codes=negative_codes, regime=regime,
                                     analyzed_news=analyzed_news, source="live_hook", recs=recs)
        from app.utils.time_utils import local_now
        payload["captured_at"] = local_now().isoformat()
        payload["strategy_config"] = strategy_config
        payload["top_n"] = top_n
        POOL_DIR.mkdir(parents=True, exist_ok=True)
        path = POOL_DIR / f"pool_{payload['market_date']}_run{run_id}.json"
        if path.exists():
            return str(path)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
        os.replace(tmp, path)
        return str(path)
    except Exception as e:  # pragma: no cover - 防御
        logger.warning(f"[影子组合] 候选池落盘失败（不影响流程）: {e}")
        return None


def _run_for_market_date(db, market_date: str):
    from sqlalchemy import text
    row = db.execute(text(
        "select id from analysis_runs where status='completed' and coalesce(trigger,'') not like '%preopen%' "
        "and coalesce(market_snapshot_date, run_date)=:d order by id desc limit 1"), {"d": market_date}).fetchone()
    return row[0] if row else None


def reconstruct_pool(db, market_date: str) -> Optional[Dict]:
    """离线重建（与 manual_ai_preopen 同口径：DB 收盘快照 + 本地因子 + 当日 run 新闻；不联网）。"""
    from datetime import date as _d
    from app.services.pipeline_service import _snapshot_from_db, _analysis_from_db
    from app.services.manual_ai_preopen import _load_local_factor_map
    from app.services.short_strategy import load_strategy, price_features, negative_codes_from_news, recent_negative_codes
    from app.services.market_regime import compute_regime
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.stock_recommender import StockRecommender

    run_id = _run_for_market_date(db, market_date)
    if not run_id:
        return None
    analyzed, _, _, _ = _analysis_from_db(db, run_id)
    snap = _snapshot_from_db(db, _d.fromisoformat(market_date))
    if not analyzed or len(snap) < 1000:
        return None
    st = load_strategy(db)
    rec = StockRecommender()
    cc = rec.select_candidate_codes(snap, analyzed, forced_codes=[])
    fm = _load_local_factor_map(db, market_date, cc)
    if fm:
        cc = rec.select_candidate_codes({c: snap[c] for c in cc if c in snap}, analyzed, factor_map=fm, forced_codes=[])
    det = rec.select_candidate_details({c: snap[c] for c in cc if c in snap} or snap, analyzed, factor_map=fm)
    pf = price_features(db, [d.get("code") for d in det], market_date, snap)
    pairs = [(d.get("code"), (d.get("info") or {}).get("name", "")) for d in det]
    neg = negative_codes_from_news(analyzed, [{"code": c, "name": n} for c, n in pairs], st["negative_news_min_score"])
    if int(st.get("negative_news_veto_days") or 0) > 0:
        neg |= recent_negative_codes(db, pairs, market_date, int(st["negative_news_veto_days"]), st["negative_news_min_score"])
    regime = compute_regime(db, market_date, int(st["regime_index_ma"]), float(st["regime_breadth_min"]))
    return build_pool_payload(market_date=market_date, run_id=run_id, details=det, factor_map=fm, price_feats=pf,
                              negative_codes=neg, regime=regime, analyzed_news=analyzed, source="reconstructed")


def ensure_pool(db, market_date: str, *, reconstruct: Callable = reconstruct_pool) -> Optional[Dict]:
    from app.models.shadow_portfolio import ShadowCandidatePool
    from app.services.shadow_conditions import merge_pool_conditions, pool_json_files
    row = db.query(ShadowCandidatePool).filter_by(market_date=market_date).first()
    if row:
        return merge_pool_conditions(json.loads(row.payload_json), pool_dir=POOL_DIR)
    payload = None
    files = pool_json_files(market_date, POOL_DIR)
    if files:
        payload = json.loads(files[-1].read_text(encoding="utf-8"))
    if payload is None:
        payload = reconstruct(db, market_date)
    if payload is None:
        return None
    db.add(ShadowCandidatePool(market_date=market_date, run_id=payload.get("run_id"), source=payload.get("source", ""),
                               payload_json=json.dumps(payload, ensure_ascii=False, default=str)))
    db.flush()
    return merge_pool_conditions(payload, pool_dir=POOL_DIR)


# ───────────────────────── 行情 ─────────────────────────

class DbMarket:
    def __init__(self, db):
        self.db = db
        self._bars: Dict = {}
        self._feat: Dict = {}
        self._neg: Dict = {}

    def trading_days(self, start: str, end: str) -> List[str]:
        from sqlalchemy import text
        from app.services.market_regime import MIN_DATE_STOCKS
        return [r[0] for r in self.db.execute(text(
            "select date from stock_klines where date>=:a and date<=:b and is_active=1 group by date "
            "having count(*)>:m order by date"), {"a": start, "b": end, "m": MIN_DATE_STOCKS}).fetchall()]

    def bar(self, code: str, day: str):
        k = (code, day)
        if k not in self._bars:
            from sqlalchemy import text
            rows = self.db.execute(text(
                "select open, high, low, close, adjustment_basis from stock_klines where code=:c and date=:d and is_active=1"),
                {"c": code, "d": day}).fetchall()
            pri = {"unadjusted": 0, "legacy_unknown": 1, "qfq": 2}
            rows = sorted([r for r in rows if r[3]], key=lambda r: pri.get(r[4], 9))
            self._bars[k] = tuple(float(x or rows[0][3]) for x in rows[0][:4]) if rows else None
        return self._bars[k]

    def features(self, code: str, day: str):
        k = (code, day)
        if k not in self._feat:
            from app.services.short_strategy import price_features
            self._feat[k] = price_features(self.db, [code], day).get(code)
        return self._feat[k]

    def negative(self, pairs, day: str, min_score: float) -> set:
        key = (tuple(sorted(pairs)), day)
        if key not in self._neg:
            from app.services.short_strategy import recent_negative_codes
            self._neg[key] = recent_negative_codes(self.db, list(pairs), day, 1, min_score) if pairs else set()
        return self._neg[key]


# ───────────────────────── 模拟 ─────────────────────────

def _signals(pool: Dict, variant: Dict, st: Dict, top_n_cfg: int, existing: set) -> tuple[List[Dict], int, bool]:
    from app.services.quant_topn import quant_topn
    favorable = bool((pool.get("regime") or {}).get("favorable"))
    fav = int(st.get("regime_slots_favorable") or 5)
    unf = int(variant.get("slots_unfavorable", st.get("regime_slots_unfavorable") or 2))
    regime_on = str(st.get("regime_filter") or "off").strip().lower() == "slots"
    slots = (fav if favorable else unf) if regime_on else int(st.get("max_positions") or 5)
    avail = max(0, slots - len(existing))
    details = pool.get("details") or []
    if variant.get("high_conviction"):
        if not favorable:
            return [], slots, favorable
        ns = pool.get("news_scores") or {}
        thr = float(variant["high_conviction"]) if variant["high_conviction"] is not True else HIGH_NEWS_SCORE
        details = [d for d in details if (ns.get(d.get("code")) or 0) >= thr]
    if avail <= 0 or not details:
        return [], slots, favorable
    cfg = {**st, "top_n": min(int(top_n_cfg), avail), "signal_date": pool.get("market_date")}
    res = quant_topn(details, existing_codes=existing, config=cfg, factor_map=pool.get("factor_map"),
                     price_features=pool.get("price_features") or {}, negative_codes=pool.get("negative_codes") or [])
    from app.services.shadow_conditions import admit_shadow_rec
    admitted = []
    for rec in res.get("buy_recommendations") or []:
        kept = admit_shadow_rec(pool, rec)
        if kept:
            if variant.get('expiry_review'):
                source = (pool.get('conditions') or {}).get(kept['code']) or next(
                    (r for r in pool.get('buy_recommendations', []) if r.get('code') == kept['code']), {})
                if 'planned_max_trading_days' in source:
                    kept['planned_max_trading_days'] = source['planned_max_trading_days']
            admitted.append(kept)
    return admitted, slots, favorable


def simulate_variant(key: str, variant: Dict, days: List[str], pools: Dict[str, Dict], market, st: Dict,
                     top_n_cfg: int = 5) -> Dict:
    from app.services.short_strategy import pullback_buy_price
    cash = NOTIONAL
    pos: List[Dict] = []
    pending: List[Dict] = []
    events: List[Dict] = []
    daily: List[Dict] = []
    closed = wins = 0
    realized = fee_total = 0.0
    sl = float(st.get("stop_loss_pct") or 6.0)
    ih = float(st.get("intraday_hard_stop_pct") or 0.0)
    max_hold = int(st.get("max_hold_days") or 5)
    trail = variant.get("trailing_pct")
    neg_min = float(st.get("negative_news_min_score") or 6.5)
    prev_equity = NOTIONAL

    def ev(day, action, code, name, **kw):
        events.append({"variant": key, "trade_date": day, "action": action, "code": code, "name": name, **kw})

    def sell(day, p, price, reason):
        nonlocal cash, closed, wins, realized, fee_total
        amt = price * p["qty"]
        fee = fees(amt, "sell")
        pnl = amt - fee - p["cost"]
        cash += amt - fee
        closed += 1
        wins += pnl > 0
        realized += pnl
        fee_total += fee
        ev(day, "exit", p["code"], p["name"], price=round(price, 3), quantity=p["qty"], amount=round(amt, 2),
           fees=fee, pnl=round(pnl, 2), pnl_pct=round(pnl / p["cost"] * 100, 3), reason=reason)

    for i, day in enumerate(days):
        # 1) 盘中：保险止损（T+1）
        keep = []
        for p in pos:
            b = market.bar(p["code"], day)
            if b and p["entry_date"] < day and ih > 0 and b[2] <= p["entry_price"] * (1 - ih / 100):
                sell(day, p, min(b[0], p["entry_price"] * (1 - ih / 100)), f"盘中-{ih:g}%保险止损")
            else:
                keep.append(p)
        pos = keep
        # 2) 盘中：限价单成交
        still = []
        for o in pending:
            b = market.bar(o["code"], day)
            if b and o["signal_date"] < day <= o["valid_until"] and b[2] <= o["buy_price"]:
                price = min(b[0], o["buy_price"])
                equity_ref = prev_equity
                budget = min(cash, equity_ref * float(st.get("position_pct") or 10.0) / 100)
                qty = int(floor(budget / (price * 1.0004) / LOT) * LOT)
                if qty <= 0:
                    ev(day, "cancel", o["code"], o["name"], price=price, reason="资金不足一手")
                    continue
                amt = price * qty
                fee = fees(amt, "buy")
                cash -= amt + fee
                fee_total += fee
                from app.services.shadow_conditions import attach_condition_state
                opened = {"code": o["code"], "name": o["name"], "qty": qty, "entry_price": price, "entry_date": day,
                          "cost": amt + fee, "held": 0, "peak": b[1]}
                if variant.get('expiry_review') and 'planned_max_trading_days' in o:
                    opened['planned_max_trading_days'] = o['planned_max_trading_days']
                pos.append(attach_condition_state(opened, o))
                ev(day, "fill", o["code"], o["name"], price=round(price, 3), quantity=qty, amount=round(amt, 2), fees=fee,
                   reason=f"限价{o['buy_price']}成交")
            else:
                still.append(o)
        pending = still
        # 3) 收盘离场
        neg = market.negative([(p["code"], p["name"]) for p in pos], day, neg_min) if pos else set()
        keep = []
        for p in pos:
            b = market.bar(p["code"], day)
            if p["entry_date"] < day:
                p["held"] += 1
            if b:
                p["peak"] = max(p["peak"], b[1])
                p["last"] = b[3]
            if not b or p["entry_date"] >= day:
                keep.append(p)
                continue
            c = b[3]
            f = market.features(p["code"], day) or {}
            reason = ""
            if variant.get("expiry_review"):
                from app.services.expiry_review import expiry_review_decision
                decision = expiry_review_decision(p, close=c, days_held=p["held"], features=f, cfg=st,
                    negative_news=p["code"] in neg, max_hold_days_hard=variant.get("max_hold_days_hard", 15),
                    negative_lookup=lambda thr: market.negative([(p["code"], p["name"])], day, thr))
                if decision:
                    reason = decision["category"] + ": " + decision["reason"]
                elif p["held"] >= max_hold:
                    ev(day, "review", p["code"], p["name"], price=c, reason="到期评估后继续持有")
            else:
                from app.services.short_strategy import evaluate_stored_invalidate_clauses
                stored = evaluate_stored_invalidate_clauses(
                    p, close=c, days_held=int(p.get("held") or 0), features=f, cfg=st,
                    audit_source="shadow_exit", include_structured_rules=True, honor_stored_news=True,
                    negative_lookup=lambda thr, _code=p["code"], _name=p["name"]: market.negative([(_code, _name)], day, thr),
                )
                if stored:
                    reason = stored["reason"]
                elif c <= p["entry_price"] * (1 - sl / 100):
                    reason = f"收盘-{sl:g}%止损"
                elif st.get("exit_on_ma20_break") and f.get("ma20") and (
                        c < f["ma20"] or (f.get("ma20_prev5") and f["ma20"] < f["ma20_prev5"])):
                    reason = "破MA20/MA20拐头"
                elif st.get("exit_on_negative_news") and p["code"] in neg:
                    reason = "利空新闻"
                elif trail and c <= p["peak"] * (1 - float(trail) / 100):
                    reason = f"自持仓高点回撤{trail:g}%"
                elif not trail and p["held"] >= max_hold:
                    reason = f"持有{max_hold}日到期"
            if reason:
                sell(day, p, c, reason)
            else:
                keep.append(p)
        pos = keep
        # 4) 待买单复核：过期 / 趋势破坏 / 利空 -> 取消；否则按最新 MA10 重算
        pneg = market.negative([(o["code"], o["name"]) for o in pending], day, neg_min) if pending else set()
        still = []
        for o in pending:
            if day >= o["valid_until"]:
                ev(day, "expire", o["code"], o["name"], price=o["buy_price"], reason=f"有效期至{o['valid_until']}未成交")
                continue
            f = market.features(o["code"], day) or {}
            from app.services.short_strategy import evaluate_stored_invalidate_clauses
            close_px = f.get("close")
            if close_px is None and market.bar(o["code"], day):
                close_px = market.bar(o["code"], day)[3]
            stored = evaluate_stored_invalidate_clauses(
                o, close=close_px if close_px is not None else 0.0,
                days_held=0, features=f, cfg=st,
                audit_source="shadow_pending", include_structured_rules=True, honor_stored_news=True,
                negative_lookup=lambda thr, _code=o["code"], _name=o["name"]: market.negative([(_code, _name)], day, thr),
            ) if close_px is not None else None
            if stored:
                ev(day, "cancel", o["code"], o["name"], price=o["buy_price"], reason=stored["reason"])
                continue
            if f.get("ma10"):
                o["buy_price"] = pullback_buy_price(f, st)
            still.append(o)
        pending = still
        # 5) 收盘后新信号
        pool = pools.get(day)
        slots, favorable = None, None
        if pool:
            existing = {p["code"] for p in pos} | {o["code"] for o in pending}
            recs, slots, favorable = _signals(pool, variant, st, top_n_cfg, existing)
            from app.services.shadow_conditions import attach_condition_state
            for r in recs:
                order = {"code": r["code"], "name": r.get("name", ""), "buy_price": float(r["buy_price"]),
                         "valid_until": r.get("valid_until") or day, "signal_date": day}
                if variant.get('expiry_review') and 'planned_max_trading_days' in r:
                    order['planned_max_trading_days'] = r['planned_max_trading_days']
                pending.append(attach_condition_state(order, r))
                ev(day, "signal", r["code"], r.get("name", ""), price=float(r["buy_price"]),
                   reason=f"限价MA10×1.01 有效至{r.get('valid_until')}；分{r.get('quant_score')}")
        mv = sum((p.get("last") or p["entry_price"]) * p["qty"] for p in pos)
        equity = cash + mv
        prev_equity = equity
        daily.append({"variant": key, "trade_date": day, "cash": round(cash, 2), "market_value": round(mv, 2),
                      "equity": round(equity, 2), "return_pct": round((equity / NOTIONAL - 1) * 100, 4),
                      "open_count": len(pos), "pending_count": len(pending), "closed_trades": closed, "wins": wins,
                      "realized_pnl": round(realized, 2), "fees_total": round(fee_total, 2),
                      "regime_favorable": None if favorable is None else int(favorable), "slots": slots,
                      "pool_source": (pool or {}).get("source", "missing")})
    return {"events": events, "daily": daily,
            "open_positions": [{k: p.get(k) for k in ("code", "name", "qty", "entry_price", "entry_date", "held", "last")} for p in pos],
            "pending": pending}


def run_shadow(db, as_of: Optional[str] = None, *, market=None, reconstruct: Callable = reconstruct_pool) -> Dict:
    """幂等：补齐候选池（冻结）-> 全变体自 HOLDOUT_START 重放 -> 覆盖写派生表。只写 shadow_* 表。"""
    from app.models.shadow_portfolio import ShadowPortfolioDaily, ShadowPortfolioEvent
    from app.services.short_strategy import load_strategy
    from app.services.config_service import get_config
    from app.utils.time_utils import local_today
    as_of = str(as_of or local_today())[:10]
    # Historical variant migration is never part of automatic advancement.
    market = market or DbMarket(db)
    days = market.trading_days(HOLDOUT_START, as_of)
    pools = {}
    for d in days:
        p = ensure_pool(db, d, reconstruct=reconstruct)
        if p:
            pools[d] = p
    # Freeze replay configuration in the first pool; never silently retune history.
    anchor = next(iter(pools.values()), None)
    frozen = (anchor or {}).get("replay_config")
    st = (frozen or {}).get("strategy") or load_strategy(db)
    try:
        top_n = int(get_config(db, "admission.top_n") or 5)
    except (TypeError, ValueError):
        top_n = 5
    if frozen:
        top_n = frozen["top_n"]
    elif anchor is not None:
        from app.models.shadow_portfolio import ShadowCandidatePool
        anchor["replay_config"] = {"strategy": st, "top_n": top_n, "origin": "first_replay"}
        row = db.query(ShadowCandidatePool).filter_by(market_date=anchor["market_date"]).one()
        row.payload_json = json.dumps(anchor, ensure_ascii=False, default=str)
    results = {k: simulate_variant(k, v, days, pools, market, st, top_n) for k, v in VARIANTS.items()}
    signals = signal_outcomes(days, pools, market, st)
    # Strict cohort: only contemporaneously captured inputs with explicit config.
    live_pools = {d: p for d, p in pools.items() if p.get("source") == "live_hook"
                  and p.get("strategy_config") and str(p.get("captured_at", ""))[:10] == d}
    forward = {}
    if live_pools:
        first = next(iter(live_pools.values()))
        config = first["strategy_config"]
        eligible = {d: p for d, p in live_pools.items() if p["strategy_config"] == config
                    and p.get("top_n", 5) == first.get("top_n", 5)}
        forward = {k: simulate_variant(k, v, [d for d in days if d >= first["market_date"]],
                                      eligible, market, config, first.get("top_n", 5)) for k, v in VARIANTS.items()}
    forward_engine = ENGINE_VERSION + "-forward"
    from app.services.immutable_audit import append_shadow_rows
    append_shadow_rows(db, ShadowPortfolioEvent, forward_engine, [e for r in forward.values() for e in r["events"]])
    append_shadow_rows(db, ShadowPortfolioDaily, forward_engine, [d for r in forward.values() for d in r["daily"]])
    append_shadow_rows(db, ShadowPortfolioEvent, ENGINE_VERSION, [e for r in results.values() for e in r["events"]])
    append_shadow_rows(db, ShadowPortfolioDaily, ENGINE_VERSION, [d for r in results.values() for d in r["daily"]])
    from app.models.shadow_portfolio import ShadowSignalOutcome
    # Signal outcomes mature over time; immutable historical rows are retained.
    existing_signals = {(r.market_date, r.code) for r in db.query(ShadowSignalOutcome).filter_by(engine_version=ENGINE_VERSION).all()}
    latest_signal = max((d for d, _ in existing_signals), default='')
    for row in signals:
        if row['market_date'] > latest_signal:
            db.add(ShadowSignalOutcome(engine_version=ENGINE_VERSION, **row))
    db.commit()
    return {"as_of": as_of, "days": days, "pool_days": sorted(pools),
            "missing_pool_days": [d for d in days if d not in pools], "results": results, "signals": signals}


# ───────────────────────── 报告 ─────────────────────────

def run_expiry_shadow(db, as_of, *, market=None):
    """S5-only replay. Read existing frozen pools; never reconstruct or mutate them."""
    from app.models.shadow_portfolio import ShadowCandidatePool, ShadowPortfolioDaily, ShadowPortfolioEvent
    market = market or DbMarket(db)
    days = market.trading_days(HOLDOUT_START, str(as_of))
    rows = db.query(ShadowCandidatePool).all()
    pools = {r.market_date: json.loads(r.payload_json) for r in rows if r.market_date in days}
    anchor = next((pools[d] for d in days if d in pools), {})
    frozen = anchor.get('replay_config')
    if not frozen or not frozen.get('strategy'):
        raise ValueError('S5 缺少冻结配置，拒绝使用当前 live 配置回填')
    result = simulate_variant('S5_expiry_review', EXPIRY_VARIANTS['S5_expiry_review'],
                              days, pools, market, frozen['strategy'], frozen['top_n'])
    from app.services.immutable_audit import append_shadow_rows
    append_shadow_rows(db, ShadowPortfolioDaily, EXPIRY_ENGINE, result['daily'])
    append_shadow_rows(db, ShadowPortfolioEvent, EXPIRY_ENGINE, result['events'])
    db.commit()
    return result


def report(db, *, engine_version=ENGINE_VERSION) -> Dict:
    from app.models.shadow_portfolio import ShadowPortfolioDaily, ShadowPortfolioEvent, ShadowCandidatePool
    rows = db.query(ShadowPortfolioDaily).filter_by(engine_version=engine_version).order_by(
        ShadowPortfolioDaily.trade_date.asc()).all()
    evs = db.query(ShadowPortfolioEvent).filter_by(engine_version=engine_version).order_by(
        ShadowPortfolioEvent.trade_date.asc(), ShadowPortfolioEvent.id.asc()).all()
    if engine_version == ENGINE_VERSION:
        rows += db.query(ShadowPortfolioDaily).filter_by(engine_version=EXPIRY_ENGINE, variant='S5_expiry_review').all()
        evs += db.query(ShadowPortfolioEvent).filter_by(engine_version=EXPIRY_ENGINE, variant='S5_expiry_review').all()
    cols = ("trade_date", "cash", "market_value", "equity", "return_pct", "open_count", "pending_count",
            "closed_trades", "wins", "realized_pnl", "fees_total", "regime_favorable", "slots", "pool_source")
    variants = []
    for k, v in {**VARIANTS, **(EXPIRY_VARIANTS if engine_version == ENGINE_VERSION else {})}.items():
        series = [{c: getattr(r, c) for c in cols} for r in rows if r.variant == k]
        last = series[-1] if series else {}
        exits = [e for e in evs if e.variant == k and e.action == "exit"]
        variants.append({
            "variant": k, "label": v["label"], "series": series, "latest": last,
            "trades": len(exits), "win_rate": round(sum(e.pnl > 0 for e in exits) / len(exits) * 100, 1) if exits else None,
            "avg_pnl_pct": round(sum(e.pnl_pct for e in exits) / len(exits), 3) if exits else None,
            "readiness": "含重建样本，仅探索" if any(x.get("pool_source") == "reconstructed" for x in series) else ("样本不足（<30笔，仅观察）" if len(exits) < 30 else "待核验基线一致性"),
        })
    pools = db.query(ShadowCandidatePool).order_by(ShadowCandidatePool.market_date.asc()).all()
    return {
        "forward": report(db, engine_version=ENGINE_VERSION + "-forward") if engine_version == ENGINE_VERSION else None,
        "signal_level": signal_report(db) if engine_version == ENGINE_VERSION else None,
        "engine_version": ENGINE_VERSION, "holdout_start": HOLDOUT_START, "notional": NOTIONAL,
        "mode": "record_only（不下单、不推送、不影响 live）", "variants": variants,
        "sync_status": shadow_sync_receipt(),
        "not_implemented": NOT_IMPLEMENTED,
        "pools": [{"market_date": p.market_date, "run_id": p.run_id, "source": p.source} for p in pools],
        "events": [{c: getattr(e, c) for c in ("variant", "trade_date", "action", "code", "name", "price", "quantity",
                                               "amount", "fees", "pnl", "pnl_pct", "reason")} for e in evs[-300:]],
    }


def summary_line(db) -> str:
    rep = report(db)
    parts = []
    day = ""
    for v in rep["variants"]:
        last = v["latest"] or {}
        day = last.get("trade_date") or day
        parts.append(f"{v['variant'].split('_')[0]} {last.get('return_pct', 0):+.2f}% 持{last.get('open_count', 0)}"
                     f"/待{last.get('pending_count', 0)}/平{v['trades']}")
    n = len(rep["variants"][0]["series"]) if rep["variants"] else 0
    sl = rep["signal_level"]
    t = sl["total"]
    sig = (f"｜信号级：{t['count']}条(成交{t['filled']}/未成{t['unfilled']}/待{t['pending']})"
           f" 5日均{_fmt(t['ret5_limit']['mean'])}/10日均{_fmt(t['ret10_limit']['mean'])}"
           f" 高分≥8:{sl['by_news']['>=8']['count']}条5日{_fmt(sl['by_news']['>=8']['ret5_limit']['mean'])}")
    return (f"影子对照（{ENGINE_VERSION}，自{HOLDOUT_START}第{n}日，截至{day or '-'}，仅记录）：" + "；".join(parts)
            + "；S4 不可实现" + sig)


# ───────────────────────── 自动触发（K线同步完成后） ─────────────────────────

STATE_FILE = Path(__file__).resolve().parents[2] / "legacy" / "data" / "shadow_portfolio_state.json"


def shadow_sync_receipt():
    try:
        value = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('invalid shadow state')
        return {**value, 'source': 'shadow_portfolio_state',
                'known_tracker_divergence_since': '2026-11-04',
                'comparable_to_tracker': False}
    except (OSError, ValueError):
        return {'status':'unknown', 'source':'shadow_portfolio_state', 'comparable_to_tracker':False}


def maybe_run_after_kline_sync(target) -> Optional[Dict]:
    """日K同步完成后调用：同一 (目标日, 最新已完成收盘 run) 只跑一次。独立会话；失败只记日志。
    只写 shadow_* 表与本状态文件；不下单、不推送。"""
    from sqlalchemy import text
    from app.database import SessionLocal
    target = str(target or "")[:10]
    if not target or target < HOLDOUT_START:
        return None
    db = SessionLocal()
    try:
        row = db.execute(text("select max(id) from analysis_runs where status='completed' "
                              "and coalesce(trigger,'') not like '%preopen%'")).fetchone()
        key = f"{target}|{row[0] if row else ''}"
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            state = {}
        if state.get("key") == key and state.get("status", "completed") == "completed":
            return {"status": "unchanged", "as_of": state.get("as_of"), "source": "persisted_shadow_state"}
        res = run_shadow(db, target)
        try:
            run_expiry_shadow(db, target)
        except Exception:
            db.rollback()
            raise RuntimeError('S5 独立重放失败，保留已有结果')
        line = summary_line(db)
        from app.utils.time_utils import local_now
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps({"status": "completed", "key": key, "as_of": target, "ran_at": local_now().isoformat(timespec="seconds"),
                                          "missing_pool_days": res["missing_pool_days"], "summary": line},
                                         ensure_ascii=False), encoding="utf-8")
        logger.info(f"[影子组合] {line}")
        return {"status": "completed", "as_of": target, "summary": line, "missing_pool_days": res["missing_pool_days"]}
    except Exception as e:
        db.rollback()
        logger.warning(f"[影子组合] 自动重放失败（不影响主流程）: {e}")
        try:
            previous = json.loads(STATE_FILE.read_text(encoding='utf-8')) if STATE_FILE.exists() else {}
            previous.update(status='failed', target_date=target, error_type=type(e).__name__, reason=str(e))
            temporary = STATE_FILE.with_suffix('.tmp')
            temporary.write_text(json.dumps(previous, ensure_ascii=False), encoding='utf-8')
            temporary.replace(STATE_FILE)
        except Exception:
            logger.exception('影子失败状态无法持久化')
        return {"status": "failed", "target_date": target, "error_type": type(e).__name__, "reason": str(e)}
    finally:
        db.close()


# ───────────────────────── 信号级前向收益 ─────────────────────────

SIGNAL_NOTIONAL = 20000.0  # 单信号名义金额（10% × 20万），用于按 paper_mirror 费率扣费
NEWS_BUCKETS = ("none", "<7", "7-8", ">=8")


def news_bucket(score) -> str:
    if score is None:
        return "none"
    return ">=8" if score >= 8 else "7-8" if score >= 7 else "<7"


def _net_ret(entry: float, exit_: float) -> Optional[float]:
    if not entry or not exit_:
        return None
    qty = max(LOT, int(floor(SIGNAL_NOTIONAL / entry / LOT) * LOT))
    buy, sell = entry * qty, exit_ * qty
    cost = buy + fees(buy, "buy")
    return round((sell - fees(sell, "sell") - cost) / cost * 100, 4)


def _fwd(market, code, start_idx, cal, n):
    """start_idx 为入场日在 cal 中的位置；返回第 n 个交易日后的收盘价（未到期返回 None）。"""
    j = start_idx + n
    if j >= len(cal):
        return None
    b = market.bar(code, cal[j])
    return b[3] if b else None


def signal_outcomes(days: List[str], pools: Dict[str, Dict], market, st: Dict) -> List[Dict]:
    """每个池日所有通过技术入场规则（同 quant_topn 资格；不看槽位/环境/已持有/行业上限）的候选。"""
    from app.services.quant_topn import quant_topn
    cal = list(days)
    out = []
    for d in cal:
        pool = pools.get(d)
        if not pool:
            continue
        cfg = {**st, "top_n": 10 ** 6, "sector_cap": 0, "signal_date": d}
        res = quant_topn(pool.get("details") or [], existing_codes=[], config=cfg, factor_map=pool.get("factor_map"),
                         price_features=pool.get("price_features") or {}, negative_codes=pool.get("negative_codes") or [])
        ns = pool.get("news_scores") or {}
        fav = (pool.get("regime") or {}).get("favorable")
        i = cal.index(d)
        from app.services.shadow_conditions import admit_shadow_rec
        for rec in res.get("buy_recommendations") or []:
            r = admit_shadow_rec(pool, rec)
            if not r:
                continue
            code, buy, vu = r["code"], float(r["buy_price"]), r.get("valid_until") or d
            row = {"market_date": d, "code": code, "name": r.get("name", ""), "news_score": ns.get(code),
                   "regime_favorable": None if fav is None else int(bool(fav)), "quant_score": r.get("quant_score"),
                   "buy_price": buy, "valid_until": vu, "fill_date": None, "fill_price": None, "limit_status": "pending",
                   "ret5_limit": None, "ret10_limit": None, "open_date": None, "open_price": None,
                   "ret5_open": None, "ret10_open": None}
            for k in range(i + 1, len(cal)):
                if cal[k] > vu:
                    break
                b = market.bar(code, cal[k])
                if b and b[2] <= buy:
                    row.update(fill_date=cal[k], fill_price=round(min(b[0], buy), 3), limit_status="filled")
                    row["ret5_limit"] = _net_ret(row["fill_price"], _fwd(market, code, k, cal, 5))
                    row["ret10_limit"] = _net_ret(row["fill_price"], _fwd(market, code, k, cal, 10))
                    break
            if row["limit_status"] == "pending" and cal and cal[-1] >= vu:
                row["limit_status"] = "unfilled"
            if i + 1 < len(cal):
                b = market.bar(code, cal[i + 1])
                if b:
                    row.update(open_date=cal[i + 1], open_price=b[0])
                    row["ret5_open"] = _net_ret(b[0], _fwd(market, code, i + 1, cal, 5))
                    row["ret10_open"] = _net_ret(b[0], _fwd(market, code, i + 1, cal, 10))
            out.append(row)
    return out


def _stats(vals) -> Dict:
    v = sorted(x for x in vals if x is not None)
    if not v:
        return {"n": 0, "mean": None, "median": None, "win_rate": None}
    m = len(v) // 2
    med = v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2
    return {"n": len(v), "mean": round(sum(v) / len(v), 3), "median": round(med, 3),
            "win_rate": round(sum(x > 0 for x in v) / len(v) * 100, 1)}


def _bucket(rows) -> Dict:
    return {"count": len(rows), "filled": sum(r.limit_status == "filled" for r in rows),
            "unfilled": sum(r.limit_status == "unfilled" for r in rows),
            "pending": sum(r.limit_status == "pending" for r in rows),
            **{k: _stats(getattr(r, k) for r in rows) for k in ("ret5_limit", "ret10_limit", "ret5_open", "ret10_open")}}


def signal_report(db) -> Dict:
    from app.models.shadow_portfolio import ShadowSignalOutcome
    rows = db.query(ShadowSignalOutcome).filter_by(engine_version=ENGINE_VERSION).order_by(
        ShadowSignalOutcome.market_date.asc(), ShadowSignalOutcome.code.asc()).all()
    from app.models.shadow_portfolio import ShadowCandidatePool
    sources = {p.market_date: p.source for p in db.query(ShadowCandidatePool).all()}
    by_source = {source: _bucket([r for r in rows if sources.get(r.market_date, "unknown") == source])
                 for source in sorted({sources.get(r.market_date, "unknown") for r in rows})}
    reg = {"favorable": [r for r in rows if r.regime_favorable == 1],
           "unfavorable": [r for r in rows if r.regime_favorable != 1]}
    return {
        "note": "通过技术入场规则的全部候选（不看槽位/环境）；限价=MA10×1.01 有效期内触及即成交，另附次日开盘入场对照；净收益含 paper_mirror 费率，名义2万/条",
        "by_source": by_source,
        "total": _bucket(rows),
        "by_news": {b: _bucket([r for r in rows if news_bucket(r.news_score) == b]) for b in NEWS_BUCKETS},
        "by_regime": {k: _bucket(v) for k, v in reg.items()},
        "rows": [{c: getattr(r, c) for c in ("market_date", "code", "name", "news_score", "regime_favorable", "buy_price",
                                             "valid_until", "limit_status", "fill_date", "fill_price", "ret5_limit",
                                             "ret10_limit", "open_price", "ret5_open", "ret10_open")} for r in rows[-300:]],
    }


def _fmt(v) -> str:
    return "-" if v is None else f"{v:+.2f}%"


def rename_legacy_variants(db) -> int:
    """S1_high_conviction -> S1b_news8（保留已有行，不删除）。"""
    from app.models.shadow_portfolio import ShadowPortfolioDaily, ShadowPortfolioEvent
    n = 0
    for m in (ShadowPortfolioDaily, ShadowPortfolioEvent):
        n += db.query(m).filter_by(variant="S1_high_conviction").update({"variant": "S1b_news8"}, synchronize_session=False)
    return n
