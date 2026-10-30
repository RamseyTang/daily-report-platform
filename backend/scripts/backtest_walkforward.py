r"""Walk-forward 回测：quant_topn 排序 + 行业上限 + 统一短线离场规则。

只读数据库，不联网、不调 LLM、不发通知。输出到 backend/reports/backtest/（已 gitignore）。
用法（backend 目录）：
  .venv\Scripts\python.exe scripts\backtest_walkforward.py            # 生成/复用信号缓存并回测
  .venv\Scripts\python.exe scripts\backtest_walkforward.py --rebuild  # 重新生成信号

无前视：
- 信号 = run 的 analyzed_news 评分 + 当日 market_snapshot_date 的行情快照 + 同日 stock_factors
- 入场 = 信号之后第一个交易日开盘（run 在 09:00 前启动且快照早于 run_date 时为 run_date 开盘）
- 离场按每日收盘判断、以收盘价成交（与模拟盘一致）；利空新闻在下一交易日开盘离场
- 一字/高开涨停（开盘 >= 涨停价*0.995）买不进；停牌（无 K 线）不买、持仓顺延；跌停收盘卖不出，次日开盘卖
成本：佣金 0.025%/边，印花税 0.05%（卖），滑点 0.1%/边。
"""
from __future__ import annotations

import argparse, csv, json, math, os, sqlite3, statistics, sys, collections
from datetime import date, datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(HERE, "reports", "backtest")
DB = os.path.join(HERE, "data", "daily_report.db")
EXCLUDE_RUNS = {164, 165, 166, 167, 168}   # 接管期测试 run（与 163 同日重复）
COMM, STAMP, SLIP = 0.00025, 0.0005, 0.001
BUY_COST = COMM + SLIP
SELL_COST = COMM + STAMP + SLIP


# ───────────────────────── 信号生成（慢，缓存） ─────────────────────────
def build_signals(path):
    sys.path[:0] = [HERE, os.path.join(HERE, "legacy")]
    os.environ.pop("DRP_NOTIFICATIONS_ENABLED", None)
    os.environ.pop("DRP_PAID_LLM_ENABLED", None)
    from app.database import SessionLocal
    from app.models.analysis import AnalysisRun
    from app.services.pipeline_service import _snapshot_from_db, _analysis_from_db
    from app.services.quant_topn import quant_topn
    from tracker.stock_recommender import StockRecommender
    from sqlalchemy import text

    db = SessionLocal()
    manual_runs = {r[0] for r in db.execute(text(
        "select distinct run_id from manual_ai_tasks where task_type='pipeline_scoring' and status='applied'"))}
    runs = (db.query(AnalysisRun).filter(AnalysisRun.status == "completed", AnalysisRun.market_snapshot_date.isnot(None))
            .order_by(AnalysisRun.id).all())
    by_day = {}
    for r in runs:
        if r.id in EXCLUDE_RUNS:
            continue
        by_day[str(r.run_date)] = r          # 同一 run_date 取最后一个（去重）
    rec = StockRecommender()
    out = []
    for day, run in sorted(by_day.items()):
        snap = _snapshot_from_db(db, run.market_snapshot_date)
        news = _analysis_from_db(db, run.id)[0]
        if not snap or not news:
            continue
        fm = {}
        for r in db.execute(text("select code, technical_score, money_flow_score, valuation_score, quality_score, "
                                 "composite_score, data_confidence, data_quality from stock_factors where date=:d"),
                            {"d": str(run.market_snapshot_date)}).mappings():
            fm[r["code"]] = dict(r)
        codes = rec.select_candidate_codes(snap, news, factor_map=fm)
        details = rec.select_candidate_details({c: snap[c] for c in codes if c in snap}, news, factor_map=fm)
        res = quant_topn(details, config={"top_n": 30, "sector_cap": 0}, factor_map=fm)
        neg = [{"title": n.get("title", ""), "brief": n.get("brief", ""), "score": n.get("score"), "sentiment": n.get("sentiment")}
               for n in news if isinstance(n.get("score"), (int, float)) and n["score"] >= 6.5
               and str(n.get("sentiment") or "") in ("利空", "negative", "bearish")]
        scored = [n for n in news if isinstance(n.get("score"), (int, float))]
        ranked = []
        for p in res["buy_recommendations"]:
            name = p["name"]
            linked = [n["score"] for n in scored if (p["code"] in str(n.get("title", "")) or (len(name) >= 2 and name in
                      f"{n.get('title', '')} {n.get('brief', '')}"))]
            ranked.append({"code": p["code"], "name": name, "sector": p.get("sector") or "", "score": p["quant_score"],
                           "completeness": p.get("data_completeness"), "news_score": max(linked) if linked else None,
                           "ref_price": float((snap.get(p["code"]) or {}).get("price") or 0)})
        out.append({"run_id": run.id, "run_date": day, "snapshot_date": str(run.market_snapshot_date),
                    "started_hour": run.started_at.hour if run.started_at else 18,
                    "regime": "codex_manual" if run.id in manual_runs else "api",
                    "ranked": ranked, "negative_news": neg})
        print(f"run {run.id} {day} 候选 {len(details)} 排名 {len(ranked)} 利空 {len(neg)}", flush=True)
    db.close()
    json.dump(out, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    return out


# ───────────────────────── 行情 ─────────────────────────
def load_market(codes, start):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    pri = {"unadjusted": 0, "legacy_unknown": 1, "qfq": 2}
    k = collections.defaultdict(dict)
    q = ",".join("?" * len(codes))
    for code, d, o, h, l, c, chg, basis in con.execute(
            f"select code,date,open,high,low,close,change_pct,adjustment_basis from stock_klines "
            f"where is_active=1 and date>=? and code in ({q})", [start, *codes]):
        cur = k[code].get(d)
        if cur is None or pri.get(basis, 9) < cur[-1]:
            k[code][d] = (o, h, l, c, chg, pri.get(basis, 9))
    cal = [r[0] for r in con.execute(
        "select date from stock_klines where date>=? and is_active=1 group by date having count(*)>1000 order by date", [start])]
    sh = {d: p for d, p in con.execute("select date, price from daily_indices where index_name='上证指数' and date>=?", [start])}
    ew = {d: v for d, v in con.execute(
        "select date, avg(change_pct) from stock_klines where date>=? and is_active=1 and adjustment_basis='unadjusted' "
        "and change_pct between -21 and 21 group by date", [start])}
    con.close()
    return k, cal, sh, ew


def limit_pct(code, name=""):
    if "ST" in (name or "").upper():
        return 5.0
    if code.startswith(("300", "301", "688", "689")):
        return 20.0
    if code.startswith(("8", "4", "92")):
        return 30.0
    return 10.0


# ───────────────────────── 模拟 ─────────────────────────
def simulate(signals, mkt, *, top_n=5, sector_cap=2, stop=6.0, trail_on=8.0, trail_pb=4.0, max_hold=10,
             max_pos=5, pos_pct=10.0, neg_exit=True, entry="open", period=None):
    k, cal, _, _ = mkt
    idx = {d: i for i, d in enumerate(cal)}
    sig_by_entry = collections.defaultdict(list)
    for s in signals:
        if period and not (period[0] <= s["run_date"] <= period[1]):
            continue
        after = [d for d in cal if d > s["snapshot_date"]]
        if s["started_hour"] < 9 and s["snapshot_date"] < s["run_date"] and s["run_date"] in idx:
            after = [d for d in cal if d >= s["run_date"]]
        else:
            after = [d for d in after if d > s["run_date"]] or []
        if after:
            sig_by_entry[after[0]].append(s)
    neg_by_day = collections.defaultdict(list)
    for s in signals:
        nxt = [d for d in cal if d > s["snapshot_date"] and d > s["run_date"]]
        if nxt:
            neg_by_day[nxt[0]].extend(s["negative_news"])
    nav, cash = 1.0, 1.0
    open_pos, trades, curve = [], [], []
    for d in cal:
        i = idx[d]
        # 1) 利空新闻：开盘离场
        if neg_exit:
            for p in list(open_pos):
                hit = any(p["code"] in n["title"] or (len(p["name"]) >= 2 and p["name"] in f"{n['title']} {n.get('brief','')}")
                          for n in neg_by_day.get(d, []))
                bar = k[p["code"]].get(d)
                if hit and bar and d > p["entry_date"]:
                    _close(p, bar[0], d, "negative_news", trades, open_pos)
                    cash += p["value_out"]
        # 2) 新信号入场
        for s in sig_by_entry.get(d, []):
            held = {p["code"] for p in open_pos}
            cnt = collections.Counter()
            chosen = []
            for r in s["ranked"]:
                if len(chosen) >= top_n:
                    break
                if r["code"] in held:
                    continue
                if sector_cap and r["sector"] and cnt[r["sector"]] >= sector_cap:
                    continue
                cnt[r["sector"]] += 1
                chosen.append(r)
            for r in chosen:
                if len(open_pos) >= max_pos:
                    break
                bar = k[r["code"]].get(d)
                if not bar:
                    continue                       # 停牌/无数据
                o, h, l, c, chg, _ = bar
                prev = c / (1 + chg / 100) if chg not in (None, -100) else o
                up = prev * (1 + limit_pct(r["code"], r["name"]) / 100)
                if entry == "open":
                    if o >= up * 0.995:
                        continue                   # 涨停开盘买不进
                    px = o
                else:                              # 回踩区间：参考价 -3% ~ +1%
                    lo_z, hi_z = r["ref_price"] * 0.97, r["ref_price"] * 1.01
                    if r["ref_price"] <= 0 or l > hi_z or o >= up * 0.995:
                        continue
                    px = min(o, hi_z) if o <= hi_z else hi_z
                    px = max(px, lo_z, l)
                alloc = min(nav * pos_pct / 100, cash)
                if alloc <= 1e-6:
                    break
                cash -= alloc
                open_pos.append({"code": r["code"], "name": r["name"], "sector": r["sector"], "entry_date": d,
                                 "entry_px": px, "cost_px": px * (1 + BUY_COST), "alloc": alloc, "peak": px,
                                 "days": 0, "score": r["score"], "news_score": r["news_score"], "regime": s["regime"],
                                 "signal_date": s["run_date"], "completeness": r["completeness"], "pending_sell": None,
                                 "last": px})
        # 3) 收盘规则
        for p in list(open_pos):
            bar = k[p["code"]].get(d)
            if not bar:
                continue
            o, h, l, c, chg, _ = bar
            if p["pending_sell"]:
                _close(p, o, d, p["pending_sell"], trades, open_pos); cash += p["value_out"]; continue
            p["days"] += 1
            p["last"] = c
            p["peak"] = max(p["peak"], c)
            ret = (c / p["entry_px"] - 1) * 100
            why = None
            if ret <= -stop + 1e-9:
                why = "stop_loss"
            elif (p["peak"] / p["entry_px"] - 1) * 100 >= trail_on - 1e-9 and (c / p["peak"] - 1) * 100 <= -trail_pb + 1e-9:
                why = "trailing_take_profit"
            elif p["days"] >= max_hold:
                why = "max_hold"
            if why:
                if chg is not None and chg <= -(limit_pct(p["code"], p["name"]) - 0.3):
                    p["pending_sell"] = why        # 跌停卖不出
                    continue
                _close(p, c, d, why, trades, open_pos); cash += p["value_out"]
        mv = sum(p["alloc"] * (p["last"] / p["entry_px"]) for p in open_pos)
        nav = cash + mv
        curve.append((d, nav, len(open_pos)))
    for p in open_pos:
        p["open_at_end"] = True
        _close(p, p["last"], cal[-1], "open_at_end", trades, [p])
    return trades, curve


def _close(p, px, d, why, trades, open_pos):
    net = px * (1 - SELL_COST) / p["cost_px"] - 1
    p.update(exit_date=d, exit_px=px, exit_reason=why, ret=net, value_out=p["alloc"] * (1 + net))
    trades.append(p)
    if p in open_pos:
        open_pos.remove(p)


# ───────────────────────── 统计 ─────────────────────────
def bench_ret(mkt, a, b, kind):
    k, cal, sh, ew = mkt
    if kind == "sh":
        prev = [d for d in cal if d < a]
        pa = sh.get(prev[-1]) if prev else None
        pb = sh.get(b)
        return (pb / pa - 1) if pa and pb else None
    r = 1.0
    for d in cal:
        if a <= d <= b and ew.get(d) is not None:
            r *= 1 + ew[d] / 100
    return r - 1


def stats(trades, curve, mkt):
    closed = [t for t in trades if t["exit_reason"] != "open_at_end"]
    rs = [t["ret"] for t in closed]
    if not rs:
        return {"trades": 0}
    wins = [x for x in rs if x > 0]; loss = [x for x in rs if x <= 0]
    navs = [n for _, n, _ in curve]
    peak, mdd = 0, 0
    for n in navs:
        peak = max(peak, n); mdd = min(mdd, n / peak - 1)
    days = len(curve)
    ann = navs[-1] ** (242 / days) - 1 if days > 0 and navs[-1] > 0 else None
    ex_sh = [t["ret"] - (bench_ret(mkt, t["entry_date"], t["exit_date"], "sh") or 0) for t in closed]
    ex_ew = [t["ret"] - bench_ret(mkt, t["entry_date"], t["exit_date"], "ew") for t in closed]
    first = min(t["entry_date"] for t in closed); last = max(t["exit_date"] for t in closed)
    return {
        "trades": len(rs), "open_at_end": len(trades) - len(closed), "period": f"{first}~{last}",
        "win_rate": len(wins) / len(rs), "avg_ret": statistics.mean(rs), "median_ret": statistics.median(rs),
        "profit_factor": (sum(wins) / -sum(loss)) if loss and sum(loss) < 0 else float("inf"),
        "avg_excess_sh": statistics.mean(ex_sh), "avg_excess_ew": statistics.mean(ex_ew),
        "max_drawdown": mdd, "total_return": navs[-1] - 1, "annualized": ann, "days": days,
        "avg_hold": statistics.mean(t["days"] for t in closed),
    }


def group(trades, key, mkt):
    g = collections.defaultdict(list)
    for t in trades:
        if t["exit_reason"] != "open_at_end":
            g[key(t)].append(t)
    rows = []
    for k_, ts in sorted(g.items(), key=lambda x: str(x[0])):
        rs = [t["ret"] for t in ts]
        w = [x for x in rs if x > 0]; l = [x for x in rs if x <= 0]
        ex = [t["ret"] - bench_ret(mkt, t["entry_date"], t["exit_date"], "ew") for t in ts]
        rows.append({"group": k_, "trades": len(ts), "win_rate": round(len(w) / len(ts), 3),
                     "avg_ret_pct": round(statistics.mean(rs) * 100, 2), "median_ret_pct": round(statistics.median(rs) * 100, 2),
                     "avg_excess_ew_pct": round(statistics.mean(ex) * 100, 2),
                     "profit_factor": round(sum(w) / -sum(l), 2) if l and sum(l) < 0 else None})
    return rows


def band(x):
    if x is None:
        return "无直连新闻"
    return "≥8" if x >= 8 else "6.5-8" if x >= 6.5 else "5-6.5" if x >= 5 else "<5"


def write_csv(path, rows):
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)


def fmt(s):
    if not s.get("trades"):
        return "无交易"
    pct = lambda v: f"{v * 100:.2f}%" if v is not None else "-"
    return (f"交易 {s['trades']}（期末未平 {s['open_at_end']}），胜率 {pct(s['win_rate'])}，均值 {pct(s['avg_ret'])}，"
            f"中位 {pct(s['median_ret'])}，PF {s['profit_factor']:.2f}，均超额(等权) {pct(s['avg_excess_ew'])}，"
            f"均超额(上证) {pct(s['avg_excess_sh'])}，最大回撤 {pct(s['max_drawdown'])}，总收益 {pct(s['total_return'])}，"
            f"年化 {pct(s['annualized'])}，平均持有 {s['avg_hold']:.1f} 天")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    cache = os.path.join(OUT, "signals_cache.json")
    signals = build_signals(cache) if a.rebuild or not os.path.exists(cache) else json.load(open(cache, encoding="utf-8"))
    sys.path[:0] = [HERE, os.path.join(HERE, "legacy")]
    from app.services.short_strategy import industry_map
    imap = industry_map()
    for s in signals:
        for r in s["ranked"]:
            r["sector"] = imap.get(r["code"]) or r.get("sector") or ""
    codes = sorted({r["code"] for s in signals for r in s["ranked"]})
    start = min(s["snapshot_date"] for s in signals)
    mkt = load_market(codes, start)
    trades, curve = simulate(signals, mkt)
    base = stats(trades, curve, mkt)
    tr_rows = [{k_: t.get(k_) for k_ in ("signal_date", "regime", "code", "name", "sector", "score", "news_score",
                                         "completeness", "entry_date", "entry_px", "exit_date", "exit_px", "days",
                                         "exit_reason", "ret")} for t in trades]
    write_csv(os.path.join(OUT, "trades.csv"), tr_rows)
    write_csv(os.path.join(OUT, "nav.csv"), [{"date": d, "nav": round(n, 5), "positions": c} for d, n, c in curve])
    groups = {
        "month": group(trades, lambda t: t["entry_date"][:7], mkt),
        "news_band": group(trades, lambda t: band(t["news_score"]), mkt),
        "sector": group(trades, lambda t: t["sector"] or "未知", mkt),
        "exit_reason": group(trades, lambda t: t["exit_reason"], mkt),
        "regime": group(trades, lambda t: t["regime"], mkt),
    }
    for g, rows in groups.items():
        write_csv(os.path.join(OUT, f"by_{g}.csv"), rows)
    dates = sorted(s["run_date"] for s in signals)
    mid = dates[len(dates) // 2]
    variants = []
    def run_v(name, **kw):
        t_, c_ = simulate(signals, mkt, **kw)
        s_ = stats(t_, c_, mkt); s_["variant"] = name; variants.append(s_); return s_
    run_v("基准 top5/cap2/止损6/持有10")
    run_v("前半段", period=(dates[0], mid)); run_v("后半段", period=(mid, dates[-1]))
    for st in (5.0, 8.0): run_v(f"止损{st:g}%", stop=st)
    run_v("最长持有5", max_hold=5)
    run_v("top3", top_n=3, max_pos=3)
    run_v("无行业上限", sector_cap=0)
    run_v("回踩区间入场", entry="pullback")
    run_v("无利空离场", neg_exit=False)
    run_v("信号质量（不限容量，每日Top5都入场，1%仓）", max_pos=10**6, pos_pct=1.0)
    run_v("信号质量 Top1", top_n=1, max_pos=10**6, pos_pct=1.0)
    run_v("信号质量 Top5 持有5", max_pos=10**6, pos_pct=1.0, max_hold=5)
    run_v("信号质量 Top5 无止损", max_pos=10**6, pos_pct=1.0, stop=99.0)
    write_csv(os.path.join(OUT, "variants.csv"), [{k_: (round(v, 4) if isinstance(v, float) else v) for k_, v in s.items()} for s in variants])
    gate = {
        "交易数≥100": base.get("trades", 0) >= 100,
        "覆盖≥3个月": base.get("days", 0) >= 60,
        "胜率≥50%": base.get("win_rate", 0) >= 0.5,
        "均超额≥+0.8%/笔": base.get("avg_excess_ew", -1) >= 0.008,
        "PF≥1.3": base.get("profit_factor", 0) >= 1.3,
        "最大回撤≤10%": base.get("max_drawdown", -1) >= -0.10,
    }
    lines = [f"# 回测摘要（{datetime.now():%Y-%m-%d %H:%M}）", "", f"信号日 {len(signals)} 个（{dates[0]}~{dates[-1]}），"
             f"中点 {mid}", "", "## 基准", fmt(base), "", "## 实盘门槛"]
    lines += [f"- {k_}: {'通过' if v else '未通过'}" for k_, v in gate.items()]
    lines += ["", f"结论：{'通过' if all(gate.values()) else '未通过'}", "", "## 变体"]
    lines += [f"- {v['variant']}: {fmt(v)}" for v in variants]
    for g, rows in groups.items():
        lines += ["", f"## 按 {g}", "| 组 | 笔数 | 胜率 | 均值% | 中位% | 均超额(等权)% | PF |", "|---|---|---|---|---|---|---|"]
        lines += [f"| {r['group']} | {r['trades']} | {r['win_rate']} | {r['avg_ret_pct']} | {r['median_ret_pct']} | "
                  f"{r['avg_excess_ew_pct']} | {r['profit_factor']} |" for r in rows]
    open(os.path.join(OUT, "summary.md"), "w", encoding="utf-8").write("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
