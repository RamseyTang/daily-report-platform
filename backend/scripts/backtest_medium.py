"""中长线持有方案回测（研究用，只读 DB，不改模拟盘策略）。

决策时点 = 交易日 D 收盘后；成交在 D+1 及以后（T+1、涨停买不到、跌停卖不出）。
入场：MA60 上行（高于 10 日前）且 收盘>MA60、MA20>MA60；不追高（10日涨幅≤20%、偏离MA60≤25%、MACD柱≥0 可选）；
      信号后 5 日内回踩 MA20×1.01 或 MA10×1.01 限价成交。
催化（可选）：近 N 日高分利好新闻 / 业绩预增类新闻 / 供应链卡点节点（choke≥4）利好传导；近 5 日无 ≥6.5 利空。
市场环境（可选）：全市场等权指数 > 其 MA60，且全市场站上 MA60 的比例 ≥45%（只用 D 及以前数据）。
离场：收盘跌破 MA60 → 次日开盘卖；盘中触及 -10% 止损；自最高收盘回撤 trail（可选）→ 次日开盘；
      新的 ≥6.5 利空（新闻变体）→ 次日开盘；最长 H 个交易日按收盘卖；样本末仍持有按最后收盘价估值（标记 mtm）。
费用往返 0.15%；超额 = 收益 − 同期全市场等权。

  python scripts/backtest_medium.py            → reports/backtest/medium_results.json
"""
import collections, json, os, re, sqlite3, statistics, sys
import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "scripts")]
import backtest_multihorizon as bm  # noqa: E402

EARN = re.compile(r"(净利润?|归母).{0,12}(同比)?(增长|增|预增)|业绩预增|预增|扭亏|业绩大增|翻倍")


def regime_series(arrays, cal, bench):
    above, tot = np.zeros(len(cal)), np.zeros(len(cal))
    pos = {d: i for i, d in enumerate(cal)}
    for S, ind in arrays.values():
        g = np.array([pos[d] for d in S[0]])
        ok = ~np.isnan(ind["ma60"])
        np.add.at(tot, g[ok], 1)
        np.add.at(above, g[ok], (S[4] > ind["ma60"])[ok])
    breadth = np.where(tot > 0, above / np.maximum(tot, 1), 0)
    bma = bm.sma(bench, 60)
    return (bench > bma) & (breadth >= 0.45), breadth


def earnings_events(con, names):
    rows = con.execute("select title, coalesce(pub_time, created_at), score from analyzed_news "
                       "where score>=6.5 and coalesce(sentiment_norm, sentiment)='利好'").fetchall()
    ev = collections.defaultdict(dict)
    for t, ts, s in rows:
        if not t or not EARN.search(t):
            continue
        hit = [c for n, c in names.items() if n in t]
        if 0 < len(hit) <= 3:
            for c in hit:
                ev[c][str(ts)[:10]] = max(ev[c].get(str(ts)[:10], 0), float(s))
    return ev


def day_arr(ix, ev, n):
    a = np.zeros(n)
    for d, s in ev.items():
        k = int(np.searchsorted(ix, d))
        if k < n:
            a[k] = max(a[k], s)
    return a


def simulate(code, S, ind, cal_pos, bench, regime, *, cat, lb, pb, trail, use_regime, H, start, end,
             macd=True, exit_ma="ma60", stop=0.10):
    ix, o, h, l, c, _ = S
    n = len(ix)
    lo, hi = int(np.searchsorted(ix, start)), int(np.searchsorted(ix, end, side="right"))
    ma60 = ind["ma60"]
    ma60_10 = np.insert(ma60, 0, [np.nan] * 10)[:n]
    with np.errstate(invalid="ignore"):
        mask = np.zeros(n, dtype=bool)
        mask[max(lo, 70):hi] = True
        mask[n - 1] = False
        mask &= (c > ma60) & (ind["ma20"] > ma60) & (ma60 > ma60_10)
        mask &= (ind["ret10"] <= 0.20) & (c / ma60 - 1 <= 0.25) & (c < ind["hh20"] * 0.97)
        if macd:
            mask &= ind["macd_hist"] >= 0
        if use_regime:
            mask &= np.array([regime[cal_pos[d]] for d in ix])
        if cat != "none":
            mask &= bm.rolling_any_max(ind["cat_" + cat], lb) > 0
            mask &= bm.rolling_any_max(ind["neg"], 5) < 6.5
    trades, signals, unfilled, last_sig, busy = [], 0, 0, -999, -1
    for i in map(int, np.nonzero(mask)[0]):
        if i <= busy or i - last_sig <= 5:
            continue
        signals += 1
        last_sig = i
        fj = fp = None
        for j in range(i + 1, min(i + 6, n)):
            if c[j - 1] < ma60[j - 1]:
                break
            lvl = ind[pb][j - 1] * 1.01
            if l[j] <= lvl and h[j] != l[j]:
                fj, fp = j, min(o[j], lvl)
                break
        if fj is None:
            unfilled += 1
            continue
        stop_p, peak = fp * (1 - stop), fp
        ej = ep = why = None
        pending = None
        for j in range(fj, n):
            if j > fj:
                if ind["down_lock"][j]:
                    continue
                if pending:
                    ej, ep, why = j, o[j], pending
                    break
                if l[j] <= stop_p:
                    ej, ep, why = j, min(o[j], stop_p), "止损-10%"
                    break
                if j - fj + 1 >= H:
                    ej, ep, why = j, c[j], f"到期{H}日"
                    break
            peak = max(peak, c[j])
            if c[j] < ind[exit_ma][j]:
                pending = "收盘破" + exit_ma.upper()
            elif trail and c[j] <= peak * (1 - trail):
                pending = f"高点回撤{int(trail * 100)}%"
            elif cat != "none" and ind["neg"][j] >= 6.5:
                pending = "利空新闻"
        mtm = ej is None
        if mtm:
            ej, ep, why = n - 1, c[n - 1], "样本末持有(估值)"
        busy = ej
        gi, ge = cal_pos[ix[fj]], cal_pos[ix[ej]]
        base = bench[gi - 1]
        ret = ep / fp - 1 - bm.FEE
        trades.append(dict(code=code, sig=ix[i], entry=ix[fj], exit=ix[ej], buy=round(float(fp), 2), sell=round(float(ep), 2),
                           ret=ret, excess=ret - (bench[ge] / base - 1), days=ej - fj + 1, why=why, mtm=mtm, done=True,
                           fwd={}))
    return trades, signals, unfilled


def stats(T, sig, unf):
    m = bm.metrics(T, sig, unf)
    m["mtm"] = sum(t["mtm"] for t in T)
    m["why"] = dict(collections.Counter(t["why"] for t in T).most_common())
    return m


def main():
    con = sqlite3.connect(f"file:{bm.DB}?mode=ro", uri=True)
    raw, nm, cal, bench = bm.load(con, "2025-01-01")
    cal_pos = {d: i for i, d in enumerate(cal)}
    names = {}
    for code, name in nm.items():
        nn = re.sub(r"^\*?ST|^N|^C", "", name.replace(" ", ""))
        if len(nn) >= 3 or (len(nn) == 2 and nn not in ("中国", "国际", "科技", "电子", "银行")):
            names[nn] = code
    events, _, _ = bm.build_news(con, names)
    pos, neg = collections.defaultdict(dict), collections.defaultdict(dict)
    for c_, d, s, kind in events:
        t = pos if kind == "pos" else neg
        t[c_][d] = max(t[c_].get(d, 0), s)
    earn = earnings_events(con, names)
    sc_ev, _ = bm.build_sc_events(con)
    sc = collections.defaultdict(dict)
    for c_, d, s, side, w, rel, ch in sc_ev:
        if side == "pos" and ch >= 4 and w >= 0.5 and s >= 8:
            sc[c_][d] = max(sc[c_].get(d, 0), s)
    arrays = {}
    for code in raw:
        S = bm.stock_arrays(raw[code], cal)
        if not S:
            continue
        ind = bm.prepare(code, nm.get(code, ""), S, pos, neg)
        n = len(S[0])
        ind["cat_news8"] = (ind["pos"] >= 8).astype(float)
        ind["cat_news65"] = (ind["pos"] >= 6.5).astype(float)
        ind["cat_earn"] = day_arr(S[0], earn.get(code, {}), n)
        ind["cat_sc"] = day_arr(S[0], sc.get(code, {}), n)
        ind["cat_any"] = np.maximum.reduce([ind["cat_news8"], ind["cat_earn"], ind["cat_sc"]])
        arrays[code] = (S, ind)
    regime, breadth = regime_series(arrays, cal, bench)
    print("stocks", len(arrays), "earn-linked", len(earn), "sc-choke", len(sc), "regime-on share 2026",
          round(float(np.mean([regime[cal_pos[d]] for d in cal if d >= "2026-04-01"])), 2), flush=True)
    news_p = {"IS": ("2026-04-01", "2026-06-30"), "OOS": ("2026-07-01", "2026-10-29")}
    long_p = {"IS": ("2025-04-01", "2025-12-31"), "OOS": ("2026-01-01", "2026-10-29")}
    results, keep = [], {}
    grid = []
    for cat in ("none", "news8", "news65", "earn", "sc", "any"):
        for lb in ((20,) if cat == "none" else (10, 20)):
            for pbk in ("ma20", "ma10"):
                for trail in (0, 0.13):
                    for rg in (False, True):
                        grid.append((cat, lb, pbk, trail, rg, 40, "ma60"))
    # 对照：同样入场但用 MA20 离场 / 20 日上限
    grid += [("news8", 20, "ma20", 0, False, 40, "ma20"), ("news8", 20, "ma20", 0, False, 20, "ma60"),
             ("none", 20, "ma20", 0, False, 40, "ma20")]
    for cat, lb, pbk, trail, rg, H, ex in grid:
        periods = dict(news_p)
        if cat == "none":
            periods.update({"L-IS": long_p["IS"], "L-OOS": long_p["OOS"]})
        for pname, (s, e) in periods.items():
            T, sg, uf = [], 0, 0
            for code, (S, ind) in arrays.items():
                t, a, u = simulate(code, S, ind, cal_pos, bench, regime, cat=cat, lb=lb, pb=pbk, trail=trail,
                                   use_regime=rg, H=H, start=s, end=e, exit_ma=ex)
                T += t; sg += a; uf += u
            m = stats(T, sg, uf)
            m.update(cat=cat, lb=lb, pb=pbk, trail=trail, regime=rg, H=H, exit=ex, period=pname)
            results.append(m)
            key = f"{cat}|{lb}|{pbk}|{trail}|{rg}|{H}|{ex}|{pname}"
            keep[key] = [dict(t, name=nm.get(t["code"], ""), ret=round(t["ret"] * 100, 2),
                              excess=round(t["excess"] * 100, 2)) for t in T]
            print(json.dumps({k: m.get(k) for k in ("cat", "lb", "pb", "trail", "regime", "H", "exit", "period", "trades",
                                                    "mtm", "unfilled", "win", "avg", "median", "pf", "days")},
                             ensure_ascii=False), flush=True)
    os.makedirs(bm.OUT, exist_ok=True)
    json.dump(dict(results=results, trades=keep), open(os.path.join(bm.OUT, "medium_results.json"), "w", encoding="utf-8"),
              ensure_ascii=False, default=float)


if __name__ == "__main__":
    main()