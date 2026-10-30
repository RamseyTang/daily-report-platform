"""短线回撤轨道：大盘环境过滤 + 止损线研究（只读 DB / positions.json，不改模拟盘配置）。

基准规则 = 模拟盘现行（commit 9526018）：收盘>MA20>MA60、MA20 上行、MACD柱≥0、防追高、距20日高≥3%；
信号后 5 日内 MA10×1.01 限价；离场：收盘 -6% 止损 / 收盘破 MA20 或 MA20 拐头 / 利空次日开盘 / 5 日到期。
新闻版：近 3 日 ≥6.5 利好且无 ≥6.5 利空（2026-04..10）；纯指标版：近 20 日新高回踩（2025-04..2026-10）。
  python scripts/backtest_regime_stop.py   → reports/backtest/regime_stop.json
"""
import collections, json, os, re, sqlite3, statistics, sys
import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "scripts")]
import backtest_multihorizon as bm  # noqa: E402

PER = {"news": {"IS": ("2026-04-01", "2026-06-30"), "OOS": ("2026-07-01", "2026-10-29")},
       "ind": {"IS": ("2025-04-01", "2025-12-31"), "OOS": ("2026-01-01", "2026-10-29")}}


def regimes(arrays, cal, bench):
    pos = {d: i for i, d in enumerate(cal)}
    above60, above20, tot = (np.zeros(len(cal)) for _ in range(3))
    for S, ind in arrays.values():
        g = np.array([pos[d] for d in S[0]])
        ok = ~np.isnan(ind["ma60"])
        np.add.at(tot, g[ok], 1)
        np.add.at(above60, g[ok], (S[4] > ind["ma60"])[ok])
        np.add.at(above20, g[ok], (S[4] > ind["ma20"])[ok])
    b60 = above60 / np.maximum(tot, 1)
    m60, m20 = bm.sma(bench, 60), bm.sma(bench, 20)
    m60_10 = np.insert(m60, 0, [np.nan] * 10)[:len(cal)]
    with np.errstate(invalid="ignore"):
        R = {
            "off": np.ones(len(cal), bool),
            "idx>MA60&宽度≥45%": (bench > m60) & (b60 >= 0.45),
            "idx>MA60&宽度≥40%": (bench > m60) & (b60 >= 0.40),
            "idx>MA60&宽度≥50%": (bench > m60) & (b60 >= 0.50),
            "idx>MA20&宽度≥45%": (bench > m20) & (b60 >= 0.45),
            "idx>MA60": bench > m60,
            "MA60上行&宽度≥45%": (m60 > m60_10) & (b60 >= 0.45),
        }
    return R, b60


def run_stock(code, S, ind, cal_pos, bench, *, mode, start, end, stop):
    """stop: dict(kind=pct|atr|struct_low|ma20buf|ma60|none, k, basis=close|intraday, confirm=1|2, trend_exit=True)"""
    ix, o, h, l, c, _ = S
    n = len(ix)
    variant = "d" if mode == "news" else "b"
    mask = bm.simulate_stock(S, ind, cal_pos, bench, variant=variant, entry="pullback", pb_kind="ma10", window=5,
                             horizon=5, stop=0.06, news_th=6.5, news_lb=3, start=start, end=end, macd=True,
                             near_high=(mode == "news"), mask_only=True)
    gap = 5 if mode == "news" else 10
    out, last, busy = [], -999, -1
    for i in map(int, np.nonzero(mask)[0]):
        if i <= busy or i - last <= gap:
            continue
        last = i
        fj = fp = None
        for j in range(i + 1, min(i + 6, n)):
            if ind["ma20"][j - 1] < ind["ma20_5"][j - 1]:
                break
            lvl = ind["ma10"][j - 1] * 1.01
            if l[j] <= lvl and h[j] != l[j]:
                fj, fp = j, min(o[j], lvl)
                break
        if fj is None:
            continue
        k = stop["kind"]
        atr = ind["atrp"][fj - 1] * c[fj - 1]
        if k == "pct":
            sp = fp * (1 - stop["k"])
        elif k == "atr":
            sp = fp - stop["k"] * atr
        elif k == "struct_low":
            sp = min(l[fj], l[fj - 1]) * 0.99
        elif k == "regime_pct":
            sp = fp * (1 - (stop["k_fav"] if stop["fav"][cal_pos[ix[i]]] else stop["k"]))
        else:
            sp = None
        ej = ep = why = None
        pending, below = None, 0
        mae = 0.0
        for j in range(fj, n):
            mae = min(mae, l[j] / fp - 1)
            if j > fj:
                if ind["down_lock"][j]:
                    continue
                if pending:
                    ej, ep, why = j, o[j], pending
                    break
                if stop.get("intraday_k") and l[j] <= fp * (1 - stop["intraday_k"]):
                    ej, ep, why = j, min(o[j], fp * (1 - stop["intraday_k"])), "stop_intraday"
                    break
                if sp is not None and stop["basis"] == "intraday" and l[j] <= sp:
                    ej, ep, why = j, min(o[j], sp), "stop"
                    break
                lvl = sp if sp is not None else (ind["ma20"][j] * (1 - stop.get("k", 0)) if k == "ma20buf" else ind["ma60"][j] if k == "ma60" else None)
                if lvl is not None and stop["basis"] == "close":
                    below = below + 1 if c[j] <= lvl else 0
                    if below >= stop.get("confirm", 1):
                        ej, ep, why = j, c[j], "stop"
                        break
                if stop.get("trend_exit", True) and (c[j] < ind["ma20"][j] or ind["ma20"][j] < ind["ma20_5"][j]):
                    ej, ep, why = j, c[j], "trend"
                    break
                if j - fj + 1 >= 5:
                    ej, ep, why = j, c[j], "time"
                    break
            if mode == "news" and ind["neg"][j] >= 6.5:
                pending = "neg"
        if ej is None:
            continue
        busy = ej
        base = bench[cal_pos[ix[fj]] - 1]
        ret = ep / fp - 1 - bm.FEE
        post = {}
        for H in (5, 10, 20):
            seg = c[ej + 1: ej + 1 + H]
            post[H] = bool(len(seg) and seg.max() > fp)
        out.append(dict(code=code, sig=ix[i], si=cal_pos[ix[i]], entry=ix[fj], exit=ix[ej], buy=float(fp), sell=float(ep),
                        ret=ret, excess=ret - (bench[cal_pos[ix[ej]]] / base - 1), days=ej - fj + 1, why=why,
                        mae=mae, post=post, score=float(bm.rolling_any_max(ind["pos"], 3)[i]), done=True, fwd={}))
    return out


def portfolio(T, slots_fn):
    """按信号日顺序、新闻分排序，最多同时持仓 slots_fn(信号日序号) 只。"""
    T = sorted(T, key=lambda t: (t["entry"], -t["score"]))
    openx, keep = [], []
    for t in T:
        openx = [e for e in openx if e >= t["entry"]]
        if len(openx) < slots_fn(t["si"]):
            keep.append(t)
            openx.append(t["exit"])
    return keep


def summ(T, months, extra=None):
    m = bm.metrics(T, len(T), 0)
    m.pop("unfilled", None)
    ex = sorted(t["excess"] for t in T)
    if ex:
        m["worst"] = round(ex[0] * 100, 2)
        m["p5"] = round(ex[max(0, int(len(ex) * 0.05) - 1)] * 100, 2)
    st = [t for t in T if t["why"] == "stop"]
    m["stops"] = len(st)
    for H in (5, 10, 20):
        m[f"rec{H}"] = round(sum(t["post"][H] for t in st) / len(st), 3) if st else None
    m["per_month"] = round(len(T) / months, 1)
    if extra:
        m.update(extra)
    return m


def months_of(s, e):
    return (int(e[:4]) - int(s[:4])) * 12 + int(e[5:7]) - int(s[5:7]) + 1


def final(arrays, cal, cal_pos, bench, nm):
    """模拟盘最终规则确认：现行（5 仓、收盘-6%） vs 新规则（好5/差2 + 收盘-6% + 盘中-8%）。"""
    R, _ = regimes(arrays, cal, bench)
    fav = R["idx>MA60&宽度≥45%"]
    out = []
    for mode in ("news", "ind"):
        for pn, (s, e) in PER[mode].items():
            mo = months_of(s, e)
            for name, stop, slots in (("现行：5仓 收盘-6%", dict(kind="pct", k=0.06, basis="close"), lambda si: 5),
                                      ("仅盘中-8%：5仓", dict(kind="pct", k=0.06, basis="close", intraday_k=0.08), lambda si: 5),
                                      ("新规则：好5/差2 + 收盘-6% + 盘中-8%", dict(kind="pct", k=0.06, basis="close", intraday_k=0.08),
                                       lambda si: 5 if fav[si] else 2)):
                T = []
                for code, (S, ind) in arrays.items():
                    if mode == "news" and not ind["pos"].any():
                        continue
                    T += run_stock(code, S, ind, cal_pos, bench, mode=mode, start=s, end=e, stop=stop)
                P = portfolio(T, slots)
                m = summ(P, mo, dict(mode=mode, period=pn, rule=name))
                m["intraday_stops"] = sum(t["why"] == "stop_intraday" for t in P)
                out.append(m)
                print("FINAL", json.dumps({k: m.get(k) for k in ("mode", "period", "rule", "trades", "avg", "pf", "win", "mdd", "worst",
                                                               "p5", "per_month", "intraday_stops")}, ensure_ascii=False), flush=True)
    json.dump(out, open(os.path.join(bm.OUT, "regime_stop_final.json"), "w", encoding="utf-8"), ensure_ascii=False, default=float)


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
    arrays = {}
    for code in raw:
        S = bm.stock_arrays(raw[code], cal)
        if S:
            arrays[code] = (S, bm.prepare(code, nm.get(code, ""), S, pos, neg))
    if "--final" in sys.argv:
        return final(arrays, cal, cal_pos, bench, nm)
    R, breadth = regimes(arrays, cal, bench)
    base_fav = R["idx>MA60&宽度≥45%"]
    STOPS = {
        "收盘-6%（现行）": dict(kind="pct", k=0.06, basis="close"),
        "收盘-4%": dict(kind="pct", k=0.04, basis="close"),
        "收盘-8%": dict(kind="pct", k=0.08, basis="close"),
        "收盘-10%": dict(kind="pct", k=0.10, basis="close"),
        "盘中-6%": dict(kind="pct", k=0.06, basis="intraday"),
        "盘中-8%": dict(kind="pct", k=0.08, basis="intraday"),
        "ATR×1.5": dict(kind="atr", k=1.5, basis="close"),
        "ATR×2": dict(kind="atr", k=2.0, basis="close"),
        "ATR×2.5": dict(kind="atr", k=2.5, basis="close"),
        "ATR×3": dict(kind="atr", k=3.0, basis="close"),
        "回踩低点-1%": dict(kind="struct_low", basis="close"),
        "-6% 连续2日确认": dict(kind="pct", k=0.06, basis="close", confirm=2),
        "-8% 连续2日确认": dict(kind="pct", k=0.08, basis="close", confirm=2),
        "环境好-8%/差-6%": dict(kind="regime_pct", k=0.06, k_fav=0.08, fav=base_fav, basis="close"),
        "无固定止损（仅破MA20离场）": dict(kind="none", basis="close"),
        "MA20-3%（不用破MA20离场）": dict(kind="ma20buf", k=0.03, basis="close", trend_exit=False),
        "MA20-3% 连续2日（不用破MA20）": dict(kind="ma20buf", k=0.03, basis="close", confirm=2, trend_exit=False),
        "破MA60（不用破MA20离场）": dict(kind="ma60", basis="close", trend_exit=False),
    }
    res = dict(regime=[], stops=[], examples={}, paper=[], blocked={})
    for mode in ("news", "ind"):
        for pn, (s, e) in PER[mode].items():
            mo = months_of(s, e)
            lo, hi = cal_pos[min(d for d in cal if d >= s)], cal_pos[max(d for d in cal if d <= e)]
            for rn, rv in R.items():
                res["blocked"][f"{mode}|{pn}|{rn}"] = round(1 - float(rv[lo:hi + 1].mean()), 3)
            T0 = []
            for code, (S, ind) in arrays.items():
                if mode == "news" and not ind["pos"].any():
                    continue
                T0 += run_stock(code, S, ind, cal_pos, bench, mode=mode, start=s, end=e, stop=STOPS["收盘-6%（现行）"])
            for rn, rv in R.items():
                T = [t for t in T0 if rv[t["si"]]]
                res["regime"].append(summ(T, mo, dict(mode=mode, period=pn, regime=rn, slots="不限",
                                                       blocked=res["blocked"][f"{mode}|{pn}|{rn}"])))
                res["regime"].append(summ(portfolio(T, lambda si: 5), mo, dict(mode=mode, period=pn, regime=rn, slots="5")))
            res["regime"].append(summ(portfolio(T0, lambda si: 5 if base_fav[si] else 2), mo,
                                      dict(mode=mode, period=pn, regime="减槽位：好5/差2", slots="5/2")))
            res["regime"].append(summ(portfolio(T0, lambda si: 5 if base_fav[si] else 1), mo,
                                      dict(mode=mode, period=pn, regime="减槽位：好5/差1", slots="5/1")))
            for sn, sp in STOPS.items():
                T = []
                for code, (S, ind) in arrays.items():
                    if mode == "news" and not ind["pos"].any():
                        continue
                    T += run_stock(code, S, ind, cal_pos, bench, mode=mode, start=s, end=e, stop=sp)
                for rn in ("off", "idx>MA60&宽度≥45%"):
                    TT = [t for t in T if R[rn][t["si"]]]
                    m = summ(TT, mo, dict(mode=mode, period=pn, stop=sn, regime=rn))
                    w = [t["mae"] for t in TT if t["excess"] > 0]
                    ls = [t["mae"] for t in TT if t["excess"] <= 0]
                    if w and ls:
                        m["mae_win_p50"] = round(float(np.percentile(w, 50)) * 100, 2)
                        m["mae_win_p90"] = round(float(np.percentile(w, 10)) * 100, 2)
                        m["mae_loss_p50"] = round(float(np.percentile(ls, 50)) * 100, 2)
                    res["stops"].append(m)
                    print(json.dumps({k: m.get(k) for k in ("mode", "period", "stop", "regime", "trades", "avg", "pf", "win", "mdd",
                                                            "worst", "p5", "stops", "rec5", "rec10", "rec20", "per_month")},
                                     ensure_ascii=False), flush=True)
                if mode == "news" and pn == "OOS" and sn in ("收盘-6%（现行）", "无固定止损（仅破MA20离场）"):
                    res["examples"][sn] = [dict(t, name=nm.get(t["code"], "")) for t in T]
    for m in res["regime"]:
        print("REG", json.dumps({k: m.get(k) for k in ("mode", "period", "regime", "slots", "trades", "avg", "pf", "win", "mdd",
                                                         "worst", "per_month", "blocked")}, ensure_ascii=False), flush=True)
    # 模拟盘真实止损单：离场后 5/10/20 日是否收回买入价
    P = json.load(open(os.path.join(HERE, "legacy", "data", "positions.json"), encoding="utf-8"))
    for p in P.get("closed", []):
        r = str(p.get("exit_reason") or "")
        if "止损" not in r:
            continue
        code, ed, xd = p.get("code"), str(p.get("entry_date") or "")[:10], str(p.get("exit_date") or "")[:10]
        if code not in arrays or not xd:
            continue
        S, ind = arrays[code]
        ix, c = S[0], S[4]
        k = int(np.searchsorted(ix, xd))
        bp, xp = float(p.get("entry_price") or 0), float(p.get("exit_price") or 0)
        rawc = S[5]
        f = c / rawc     # 复权因子，用于把未复权买卖价换算
        row = dict(code=code, name=p.get("name"), entry=ed, buy=bp, exit=xd, sell=xp, ret=round((xp / bp - 1) * 100, 2) if bp else None)
        for H in (5, 10, 20):
            seg = rawc[k + 1: k + 1 + H] * (f[k + 1: k + 1 + H] / f[k]) if k + 1 < len(ix) else []
            row[f"max{H}"] = round((float(np.max(seg)) / bp - 1) * 100, 2) if len(seg) and bp else None
            row[f"rec{H}"] = bool(len(seg) and bp and np.max(seg) > bp)
        row["avail"] = int(len(ix) - k - 1)
        res["paper"].append(row)
        print("PAPER", json.dumps(row, ensure_ascii=False), flush=True)
    json.dump(res, open(os.path.join(bm.OUT, "regime_stop.json"), "w", encoding="utf-8"), ensure_ascii=False, default=float)


if __name__ == "__main__":
    main()