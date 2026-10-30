"""限价入场回测（Phase 3b）：每条推荐给出买入价 P，到价才成交，过期作废。

只读数据库 + 复用 backtest_walkforward 的信号缓存（reports/backtest/signals_cache.json），
不联网、不调 LLM。输出 reports/backtest/limit_*.csv / limit_summary.md。

无前视：P 只用信号日 T（market_snapshot_date）及以前的 K 线；挂单从入场日（T 之后第一个可交易日，
与基准回测一致）起有效 N 个交易日，创建当天不成交；成交价 = min(开盘, P)（跳空低开按开盘）。
"recover" 模式：当日最低价触及 P 且收盘 >= P 时以收盘价成交（对抗"只在继续下跌的股票上成交"）。
离场：统一规则，从实际成交价计算（收盘 -6% 止损；+8% 后回撤 4% 止盈；最长持有 H 天）。
样本切分：信号日 < SPLIT 为样本内（选参），>= SPLIT 为样本外（只评估一次）。
"""
from __future__ import annotations

import csv, itertools, json, os, statistics, sys, collections

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "legacy"), os.path.join(HERE, "scripts")]
from backtest_walkforward import load_market, limit_pct, BUY_COST, SELL_COST, OUT  # noqa

SPLIT = "2026-08-17"


def features(k):
    """每只股票每日（仅用 <= 当日数据）的特征。"""
    feats = {}
    for code, bars in k.items():
        ds = sorted(bars)
        f = {}
        trs, closes = [], []
        prev_c = None
        for d in ds:
            o, h, l, c, chg, _ = bars[d]
            if not c or c <= 0:
                continue
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c)) if prev_c else h - l
            trs.append(tr); closes.append(c)
            atr = statistics.mean(trs[-14:]) if len(trs) >= 5 else None
            f[d] = {
                "close": c, "high": h, "low": l, "chg": chg if chg is not None else ((c / prev_c - 1) * 100 if prev_c else 0),
                "atr": atr, "atr_pct": (atr / c * 100) if atr else None,
                "ma5": statistics.mean(closes[-5:]) if len(closes) >= 5 else None,
                "ma10": statistics.mean(closes[-10:]) if len(closes) >= 10 else None,
                "run5": (c / closes[-6] - 1) * 100 if len(closes) >= 6 else None,
                "typ": (h + l + c) / 3,
            }
            prev_c = c
        feats[code] = f
    return feats


def buy_price(ft, rule):
    kind, x = rule
    c = ft["close"]
    if kind == "pct":
        return c * (1 - x / 100)
    if kind == "atr":
        return c - x * ft["atr"] if ft.get("atr") else None
    if kind == "typ":
        return min(ft["typ"], c)
    if kind == "ma":
        v = ft.get(f"ma{int(x)}")
        return min(v, c) if v else None
    if kind == "band":   # 旧回踩区间上沿 +1%（对照组）
        return c * 1.01
    return None


def rank_items(items, feats, sd, rr):
    """重排：降低 >=8 分直连新闻权重、加分 6.5-8，惩罚信号日大涨与 5 日涨幅。"""
    out = []
    for r in items:
        ft = feats.get(r["code"], {}).get(sd)
        if not ft:
            continue
        s = r["score"]
        if rr:
            ns = r.get("news_score")
            if ns is not None and ns >= 8:
                s -= 3.0
            elif ns is not None and ns >= 6.5:
                s += 2.0
            s -= 0.5 * max(0.0, (ft["chg"] or 0) - 3)
            s -= 0.3 * max(0.0, (ft["run5"] or 0) - 8)
        out.append((s, r, ft))
    out.sort(key=lambda x: -x[0])
    return out


def simulate(signals, mkt, feats, atr_cut, p, period):
    k, cal, _, _ = mkt
    idx = {d: i for i, d in enumerate(cal)}
    orders, open_pos, trades, curve = [], [], [], []
    stats = collections.Counter()
    nav = cash = 1.0
    sig_by_day = collections.defaultdict(list)
    for s in signals:
        if not (period[0] <= s["run_date"] < period[1]):
            continue
        if s["started_hour"] < 9 and s["snapshot_date"] < s["run_date"] and s["run_date"] in idx:
            first = next((d for d in cal if d >= s["run_date"]), None)
        else:
            first = next((d for d in cal if d > s["snapshot_date"] and d > s["run_date"]), None)
        if first:
            sig_by_day[first].append(s)
    for d in cal:
        # 新挂单（当日起有效，但"创建当天不成交"：信号在 T 晚上产生，当日 = T 之后首个交易日，可成交）
        for s in sig_by_day.get(d, []):
            sd = s["snapshot_date"]
            held = {x["code"] for x in open_pos} | {o["code"] for o in orders}
            cnt = collections.Counter(); n = 0
            for sc, r, ft in rank_items(s["ranked"], feats, sd, p["rerank"]):
                if n >= p["top"]:
                    break
                if r["code"] in held:
                    continue
                if p["max_chg"] is not None and (ft["chg"] or 0) > p["max_chg"]:
                    stats["skip_chg"] += 1; continue
                if p["max_run5"] is not None and (ft["run5"] or 0) > p["max_run5"]:
                    stats["skip_run5"] += 1; continue
                if p["atr_cut"] and ft.get("atr_pct") is not None and ft["atr_pct"] > atr_cut:
                    stats["skip_atr"] += 1; continue
                if r["sector"] and cnt[r["sector"]] >= 2:
                    continue
                P = buy_price(ft, p["rule"])
                if not P or P <= 0:
                    continue
                cnt[r["sector"]] += 1; n += 1
                orders.append({"code": r["code"], "name": r["name"], "sector": r["sector"], "P": P, "ref": ft["close"],
                               "start": d, "exp": cal[min(idx[d] + p["valid"] - 1, len(cal) - 1)], "regime": s["regime"],
                               "news_score": r.get("news_score"), "signal": sd})
                stats["orders"] += 1
        # 撮合
        for o in list(orders):
            if d > o["exp"]:
                orders.remove(o); stats["expired"] += 1
                o["filled"] = False; o["fwd"] = fwd_ret(k, o, cal, idx); trades_unfilled.append(o)
                continue
            bar = k[o["code"]].get(d)
            if not bar:
                continue
            op, h, l, c, chg, _ = bar
            if p["no_chase"] and d == o["start"] and op > o["ref"] * 1.03:
                orders.remove(o); stats["gap_cancel"] += 1; continue
            if l > o["P"]:
                continue
            if p["mode"] == "recover":
                if c < o["P"]:
                    continue
                px = c
            else:
                px = min(op, o["P"])
            orders.remove(o); stats["hits"] += 1
            if len(open_pos) >= p.get("max_pos", 5):
                stats["full"] += 1; continue
            alloc = min(nav * p.get("pos_pct", 0.10), cash)
            if alloc <= 1e-6:
                continue
            cash -= alloc; stats["fills"] += 1
            open_pos.append({**o, "entry_date": d, "entry_px": px, "cost_px": px * (1 + BUY_COST), "alloc": alloc,
                             "peak": px, "days": 0, "last": px, "pending": None, "fresh": p["mode"] != "recover"})
        # 收盘离场
        for x in list(open_pos):
            bar = k[x["code"]].get(d)
            if not bar:
                continue
            op, h, l, c, chg, _ = bar
            if x["pending"]:
                close_pos(x, op, d, x["pending"], trades, open_pos); cash += x["out"]; continue
            if x["entry_date"] == d and not x["fresh"]:
                continue   # recover 模式当日收盘才买入
            x["days"] += 1; x["last"] = c; x["peak"] = max(x["peak"], c)
            ret = (c / x["entry_px"] - 1) * 100
            why = None
            if ret <= -6 + 1e-9:
                why = "stop_loss"
            elif (x["peak"] / x["entry_px"] - 1) * 100 >= 8 - 1e-9 and (c / x["peak"] - 1) * 100 <= -4 + 1e-9:
                why = "trailing_take_profit"
            elif x["days"] >= p["hold"]:
                why = "max_hold"
            if why:
                if chg is not None and chg <= -(limit_pct(x["code"], x["name"]) - 0.3):
                    x["pending"] = why; continue
                close_pos(x, c, d, why, trades, open_pos); cash += x["out"]
        nav = cash + sum(x["alloc"] * x["last"] / x["entry_px"] for x in open_pos)
        curve.append((d, nav))
    for x in list(open_pos):
        close_pos(x, x["last"], cal[-1], "open_at_end", trades, open_pos)
    return trades, curve, stats


trades_unfilled = []


def fwd_ret(k, o, cal, idx):
    i = idx.get(o["start"])
    if i is None:
        return None
    j = min(i + 9, len(cal) - 1)
    b = k[o["code"]].get(cal[j])
    return (b[3] / o["ref"] - 1) if b else None


def close_pos(x, px, d, why, trades, open_pos):
    net = px * (1 - SELL_COST) / x["cost_px"] - 1
    x.update(exit_date=d, exit_px=px, exit_reason=why, ret=net, out=x["alloc"] * (1 + net))
    trades.append(x); open_pos.remove(x)


def bench(mkt, a, b, kind):
    k, cal, sh, ew = mkt
    if kind == "sh":
        prev = [d for d in cal if d < a]
        pa, pb = (sh.get(prev[-1]) if prev else None), sh.get(b)
        return (pb / pa - 1) if pa and pb else 0.0
    r = 1.0
    for d in cal:
        if a <= d <= b and ew.get(d) is not None:
            r *= 1 + ew[d] / 100
    return r - 1


def metrics(trades, curve, stats, mkt):
    cl = [t for t in trades if t["exit_reason"] != "open_at_end"]
    m = {"orders": stats["orders"], "fills": stats["fills"],
         "fill_rate": stats["hits"] / stats["orders"] if stats["orders"] else 0, "trades": len(cl)}
    if not cl:
        return m
    rs = [t["ret"] for t in cl]; w = [x for x in rs if x > 0]; l = [x for x in rs if x <= 0]
    navs = [n for _, n in curve]; pk = mdd = 0
    for n in navs:
        pk = max(pk, n); mdd = min(mdd, n / pk - 1)
    m.update(win=len(w) / len(rs), avg=statistics.mean(rs), med=statistics.median(rs),
             pf=(sum(w) / -sum(l)) if l and sum(l) < 0 else 99.0,
             ex_ew=statistics.mean(t["ret"] - bench(mkt, t["entry_date"], t["exit_date"], "ew") for t in cl),
             ex_sh=statistics.mean(t["ret"] - bench(mkt, t["entry_date"], t["exit_date"], "sh") for t in cl),
             mdd=mdd, total=navs[-1] - 1, days=len(curve))
    return m


def gate(m):
    return {"trades>=100": m.get("trades", 0) >= 100, "win>=50%": m.get("win", 0) >= 0.5,
            "ex>=0.8%": m.get("ex_ew", -1) >= 0.008, "PF>=1.3": m.get("pf", 0) >= 1.3, "DD<=10%": m.get("mdd", -1) >= -0.10}


def row(name, m):
    f = lambda v: round(v * 100, 2) if isinstance(v, float) else v
    return {"variant": name, "orders": m.get("orders"), "fill_rate%": f(m.get("fill_rate")), "trades": m.get("trades"),
            "win%": f(m.get("win")), "avg%": f(m.get("avg")), "median%": f(m.get("med")),
            "PF": round(m["pf"], 2) if "pf" in m else None, "ex_ew%": f(m.get("ex_ew")), "ex_sse%": f(m.get("ex_sh")),
            "maxDD%": f(m.get("mdd")), "total%": f(m.get("total"))}


def main():
    signals = json.load(open(os.path.join(OUT, "signals_cache.json"), encoding="utf-8"))
    from app.services.short_strategy import industry_map
    im = industry_map()
    for s in signals:
        for r in s["ranked"]:
            r["sector"] = im.get(r["code"]) or r.get("sector") or ""
    codes = sorted({r["code"] for s in signals for r in s["ranked"]})
    mkt = load_market(codes, "2026-02-01")
    feats = features(mkt[0])
    # ATR% 前 10% 阈值：只用样本内信号日候选计算
    atrs = sorted(f["atr_pct"] for s in signals if s["run_date"] < SPLIT for r in s["ranked"]
                  for f in [feats.get(r["code"], {}).get(s["snapshot_date"])] if f and f.get("atr_pct"))
    atr_cut = atrs[int(len(atrs) * 0.9)] if atrs else None
    dates = sorted(s["run_date"] for s in signals)
    IS, OOS = (dates[0], SPLIT), (SPLIT, "9999")
    rules = [("pct", 2), ("pct", 3), ("pct", 5), ("atr", 0.5), ("atr", 1.0), ("typ", 0), ("ma", 5), ("ma", 10)]
    grid = list(itertools.product(rules, [2, 3, 5], [5, 10], ["limit", "recover"], [False, True], [None, 5.0],
                                  [None, 15.0], [False, True]))
    rows = []
    best = None
    for rule, valid, hold, mode, rr, max_chg, max_run5, atrf in grid:
        p = dict(rule=rule, valid=valid, hold=hold, mode=mode, rerank=rr, max_chg=max_chg, max_run5=max_run5,
                 atr_cut=atrf, top=5, no_chase=True)
        p.update(max_pos=10**6, pos_pct=0.01)   # 选参用"不限容量"的信号质量口径，样本更大
        t, c, st = simulate(signals, mkt, feats, atr_cut, p, IS)
        m = metrics(t, c, st, mkt)
        p.update(max_pos=5, pos_pct=0.10)
        name = f"{rule[0]}{rule[1]}|v{valid}|h{hold}|{mode}|rr{int(rr)}|chg{max_chg}|run{max_run5}|atr{int(atrf)}"
        rows.append(row(name, m))
        # 选参：样本内至少 40 笔，按 均超额(等权) 再按 PF
        if m.get("trades", 0) >= 120:
            keyv = (m["ex_ew"], m["pf"])
            if best is None or keyv > best[0]:
                best = (keyv, name, p, m)
    with open(os.path.join(OUT, "limit_grid_in_sample.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    lines = [f"# 限价入场回测", f"样本内 {IS[0]}~{SPLIT}，样本外 {SPLIT}~{dates[-1]}；网格 {len(grid)} 个变体；ATR% 前10%阈值 {atr_cut:.2f}%"]
    # 对照组（样本内/外各一次）
    refs = {
        "对照：次日开盘买入（旧基准）": dict(rule=("pct", -50), valid=1, hold=10, mode="limit", rerank=False, max_chg=None,
                                       max_run5=None, atr_cut=False, top=5, no_chase=False),
        "对照：旧回踩区间(+1%上沿)": dict(rule=("band", 0), valid=3, hold=10, mode="limit", rerank=False, max_chg=None,
                                     max_run5=None, atr_cut=False, top=5, no_chase=False),
    }
    out_rows = []
    global trades_unfilled
    for nm, p in refs.items():
        for lab, per in (("样本内", IS), ("样本外", OOS)):
            trades_unfilled = []
            t0, c0, s0 = simulate(signals, mkt, feats, atr_cut, dict(p, max_pos=10**6, pos_pct=0.01), per)
            out_rows.append(row(f"{nm}·{lab}·不限容量", metrics(t0, c0, s0, mkt)))
            t, c, st = simulate(signals, mkt, feats, atr_cut, p, per)
            m = metrics(t, c, st, mkt); out_rows.append(row(f"{nm}·{lab}", m))
            if "回踩" in nm and lab == "样本内":
                fr = [x["ret"] for x in t if x["exit_reason"] != "open_at_end"]
                uf = [x["fwd"] for x in trades_unfilled if x.get("fwd") is not None]
                fw = []
                kk, cal, _, _ = mkt; ix = {d: i for i, d in enumerate(cal)}
                for x in t:
                    fw.append(fwd_ret(kk, x, cal, ix))
                fw = [v for v in fw if v is not None]
                lines.append(f"逆向选择检验（旧回踩，样本内）：成交单 信号收盘→10日后收盘 均值 {statistics.mean(fw)*100:.2f}%（{len(fw)} 笔）；"
                             f"未成交/过期单 同口径 {statistics.mean(uf)*100 if uf else float('nan'):.2f}%（{len(uf)} 笔）")
    name, p = best[1], best[2]
    lines.append(f"选定参数（样本内按均超额，>=40笔）：{name}")
    for lab, per in (("样本内", IS), ("样本外（一次）", OOS), ("全期", (dates[0], "9999"))):
        trades_unfilled = []
        pf_ = dict(p, max_pos=10**6, pos_pct=0.01)
        t2, c2, st2 = simulate(signals, mkt, feats, atr_cut, pf_, per)
        out_rows.append(row(f"选定·{lab}·不限容量(信号质量)", metrics(t2, c2, st2, mkt)))
        t, c, st = simulate(signals, mkt, feats, atr_cut, p, per)
        m = metrics(t, c, st, mkt); out_rows.append(row(f"选定·{lab}·组合(5只x10%)", m))
        if lab.startswith("样本外"):
            g = gate(m); lines.append("样本外门槛：" + "，".join(f"{k_} {'通过' if v else '未通过'}" for k_, v in g.items()))
            with open(os.path.join(OUT, "limit_trades_oos.csv"), "w", newline="", encoding="utf-8-sig") as f:
                ks = ["signal", "code", "name", "sector", "P", "entry_date", "entry_px", "exit_date", "exit_px", "exit_reason", "ret", "regime", "news_score"]
                w = csv.DictWriter(f, fieldnames=ks); w.writeheader(); w.writerows([{k_: x.get(k_) for k_ in ks} for x in t])
    # 样本内前 5 名在样本外的表现（稳健性）
    top_is = sorted([r for r in rows if (r["trades"] or 0) >= 120], key=lambda r: (r["ex_ew%"] or -99), reverse=True)[:5]
    for r in top_is:
        pr = dict(zip(["rule", "valid", "hold", "mode", "rerank", "max_chg", "max_run5", "atr_cut"], [None] * 8))
        for cand in grid:
            nm = f"{cand[0][0]}{cand[0][1]}|v{cand[1]}|h{cand[2]}|{cand[3]}|rr{int(cand[4])}|chg{cand[5]}|run{cand[6]}|atr{int(cand[7])}"
            if nm == r["variant"]:
                pr = dict(rule=cand[0], valid=cand[1], hold=cand[2], mode=cand[3], rerank=cand[4], max_chg=cand[5],
                          max_run5=cand[6], atr_cut=cand[7], top=5, no_chase=True)
        pr.update(max_pos=10**6, pos_pct=0.01)
        t, c, st = simulate(signals, mkt, feats, atr_cut, pr, OOS)
        out_rows.append(row(f"样本内Top·{r['variant']}·样本外", metrics(t, c, st, mkt)))
    # 样本内分布
    exs = [r["ex_ew%"] for r in rows if r["ex_ew%"] is not None and (r["trades"] or 0) >= 120]
    lines.append(f"样本内（不限容量口径）>=120 笔的变体 {len(exs)} 个；均超额为正的 {sum(1 for x in exs if x > 0)} 个；中位 {statistics.median(exs) if exs else 'NA'}%")
    with open(os.path.join(OUT, "limit_results.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0].keys())); w.writeheader(); w.writerows(out_rows)
    lines += ["", "| 变体 | 挂单 | 成交率% | 笔数 | 胜率% | 均值% | 中位% | PF | 超额等权% | 超额上证% | 回撤% | 总收益% |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    lines += ["| " + " | ".join(str(v) for v in r.values()) + " |" for r in out_rows]
    open(os.path.join(OUT, "limit_summary.md"), "w", encoding="utf-8").write("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
