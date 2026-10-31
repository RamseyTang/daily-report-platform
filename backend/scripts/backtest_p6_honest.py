r"""p6 诚实复测：与模拟盘逐条对齐的短线回撤回测（只读 DB，不调 LLM，不发通知）。

对齐模拟盘（commit p6 之后的代码）的口径：
- 信号（D 日收盘后）：收盘>MA20>MA60、MA20 高于 5 日前、MACD 柱>=0、5 日涨幅<=12%、10 日<=20%、
  偏离 MA20<=12%、ATR%<=6%；新闻版另需近 3 日 >=6.5 利好且无 >=6.5 利空/风险、距 20 日高点>=3%；
  纯指标版用 20 日新高回踩信号（与 regime_stop 的 ind 模式一致）。情绪统一走 app.services.sentiment。
- 挂单：MA10(前一日)×1.01 限价，有效 5 个交易日；每日收盘复核：收盘<MA20、MA20 拐头、不满足趋势、
  新出现 >=6.5 利空/风险 -> 取消（同 refresh_pullback_watchlist）。成交：最低价<=限价且非一字板，价=min(开盘, 限价)。
- 离场（T+1：买入当日不卖）：盘中 -8%（按成交价）触价即卖 min(开盘, 止损价)；收盘 -6%；收盘出现利空；
  收盘<MA20 或 MA20 拐头；持有满 5 个交易日（买入日之后第 5 个交易日收盘，与 trading_days_between 一致）。
- 组合：环境好（等权指数>MA60 且宽度>=45%）5 槽、否则 2 槽；槽位按“持仓 + 未成交挂单”计（同模拟盘）。
  行业上限（2 只）未建模（K 线库无行业字段）。
- 费用：往返 0.15%；超额 = 收益 - 等权基准同期（买入日前收 -> 离场日收）。
输出：reports/backtest/p6_honest_backtest.json
"""
import collections, json, os, re, sqlite3, statistics, sys
import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "scripts")]
import backtest_multihorizon as bm  # noqa: E402
import backtest_regime_stop as rs  # noqa: E402

OUT = os.path.join(HERE, "reports", "backtest", "p6_honest_backtest.json")
PER = {"news": {"IS": ("2026-04-01", "2026-06-30"), "OOS": ("2026-07-01", "2026-10-29")},
       "ind": {"IS": ("2025-04-01", "2025-12-31"), "OOS": ("2026-01-01", "2026-10-29")}}
BAD_RUNS = {151, 152}                         # 模板化打分批次（95% 同分 + 套话）
BAD_DATES = ("2026-04-28", "2026-05-31")      # 几乎全部 >=6.5 的滥打分区间
HOLD, STOP_CLOSE, STOP_INTRA, WIN = 5, 0.06, 0.08, 5


def run_stock(code, S, ind, *, mode, start, end):
    ix, o, h, l, c, _ = S
    n = len(ix)
    variant = {"news": "d", "ind": "b", "ind_veto": "b"}[mode]
    mask = bm.simulate_stock(S, ind, None, None, variant=variant, entry="pullback", pb_kind="ma10", window=WIN,
                             horizon=HOLD, stop=STOP_CLOSE, news_th=6.5, news_lb=3, start=start, end=end, macd=True,
                             near_high=(mode == "news"), mask_only=True)
    use_neg = mode in ("news", "ind_veto")
    if mode == "ind_veto":
        mask &= bm.rolling_any_max(ind["neg"], 3) < 6.5
    gap = WIN if mode == "news" else 10
    out, last, busy = [], -999, -1
    for i in map(int, np.nonzero(mask)[0]):
        if i <= busy or i - last <= gap:
            continue
        last = i
        fj = fp = None
        end_j, why_c = min(n - 1, i + WIN), "expired"
        for j in range(i + 1, min(i + 1 + WIN, n)):
            p = j - 1
            trend_ok = c[p] > ind["ma20"][p] > ind["ma60"][p] and ind["ma20"][p] >= ind["ma20_5"][p]
            if not trend_ok:
                end_j, why_c = p, "cancel_trend"
                break
            if use_neg and p > i and ind["neg"][p] >= 6.5:
                end_j, why_c = p, "cancel_news"
                break
            lvl = ind["ma10"][p] * 1.01
            if l[j] <= lvl and h[j] != l[j]:
                fj, fp = j, min(o[j], lvl)
                break
        order = dict(code=code, sig=ix[i], filled=fj is not None, score=float(bm.rolling_any_max(ind["pos"], 3)[i]))
        if fj is None:
            order.update(end=ix[end_j], why=why_c)
            out.append(order)
            busy = end_j
            continue
        ej = ep = why = None
        for j in range(fj + 1, n):
            if ind["down_lock"][j]:
                continue
            if l[j] <= fp * (1 - STOP_INTRA):
                ej, ep, why = j, min(o[j], fp * (1 - STOP_INTRA)), "stop_intraday"
                break
            if c[j] <= fp * (1 - STOP_CLOSE):
                ej, ep, why = j, c[j], "stop_close"
                break
            if use_neg and (ind["neg"][j] >= 6.5 or (j == fj + 1 and ind["neg"][fj] >= 6.5)):
                ej, ep, why = j, c[j], "neg_news"
                break
            if c[j] < ind["ma20"][j] or ind["ma20"][j] < ind["ma20_5"][j]:
                ej, ep, why = j, c[j], "trend"
                break
            if j - fj >= HOLD:
                ej, ep, why = j, c[j], "time"
                break
        if ej is None:          # 样本末仍持有：不计入（如实记录数量）
            order.update(end=ix[-1], open_at_end=True)
            out.append(order)
            busy = n
            continue
        busy = ej
        order.update(entry=ix[fj], exit=ix[ej], end=ix[ej], buy=float(fp), sell=float(ep), why=why,
                     ret=float(ep / fp - 1 - bm.FEE), days=int(ej - fj))
        out.append(order)
    return out


def portfolio(orders, slots_fn, cal_pos, sector_of=None, sector_cap=0):
    """按信号日顺序（同日按新闻分降序）准入；占用 = 持仓 + 未成交挂单（同模拟盘 regime 槽位口径）。
    p7 B6：sector_cap>0 时同时模拟生产的“同行业≤N”（行业来自 short_strategy.industry_map；无行业不限）。"""
    orders = sorted(orders, key=lambda t: (t["sig"], -t["score"], t["code"]))
    active, keep = [], []
    for t in orders:
        d = t["sig"]
        active = [a for a in active if a["end"] >= d]
        if any(a["code"] == t["code"] for a in active):
            continue
        if sector_cap and sector_of:
            sec = sector_of.get(t["code"], "")
            if sec and sum(1 for a in active if sector_of.get(a["code"], "") == sec) >= sector_cap:
                continue
        if len(active) < slots_fn(cal_pos[d]):
            keep.append(t)
            active.append(t)
    return keep


def stats(T, bench, cal_pos):
    done = [t for t in T if t.get("exit")]
    for t in done:
        base = bench[cal_pos[t["entry"]] - 1]
        t["excess"] = t["ret"] - (bench[cal_pos[t["exit"]]] / base - 1)
    ex = sorted(t["excess"] for t in done)
    m = dict(orders=len(T), filled=len(done) + sum(1 for t in T if t.get("open_at_end")),
             open_at_end=sum(1 for t in T if t.get("open_at_end")), trades=len(done),
             unfilled=sum(1 for t in T if not t["filled"]),
             cancelled=dict(collections.Counter(t["why"] for t in T if not t["filled"])))
    if len(ex) < 2:
        return m
    g, ls = sum(x for x in ex if x > 0), -sum(x for x in ex if x < 0)
    sd = statistics.stdev(ex)
    m.update(avg=round(statistics.mean(ex) * 100, 2), median=round(statistics.median(ex) * 100, 2),
             win=round(sum(x > 0 for x in ex) / len(ex), 3), pf=round(g / ls, 2) if ls else None,
             t=round(statistics.mean(ex) / (sd / len(ex) ** 0.5), 2) if sd else None,
             avg_ex_top3=round(statistics.mean(ex[:-3]) * 100, 2) if len(ex) > 3 else None,
             top3=[round(x * 100, 1) for x in ex[-3:]], worst=round(ex[0] * 100, 2),
             avg_raw=round(statistics.mean(t["ret"] for t in done) * 100, 2),
             worst_raw=round(min(t["ret"] for t in done) * 100, 2),
             exits=dict(collections.Counter(t["why"] for t in done)), small_sample=len(ex) < 30)
    return m


def build(con, names, raw, cal, nm, exclude=None):
    events, _, _ = bm.build_news(con, names, exclude=exclude)
    pos, neg = collections.defaultdict(dict), collections.defaultdict(dict)
    for c_, d, s, kind in events:
        t = pos if kind == "pos" else neg
        t[c_][d] = max(t[c_].get(d, 0), s)
    arrays = {}
    for code in raw:
        S = bm.stock_arrays(raw[code], cal)
        if S:
            arrays[code] = (S, bm.prepare(code, nm.get(code, ""), S, pos, neg))
    return arrays, len(events)


def main():
    con = sqlite3.connect(f"file:{bm.DB}?mode=ro", uri=True)
    raw, nm, cal, bench = bm.load(con, "2025-01-01")
    cal_pos = {d: i for i, d in enumerate(cal)}
    names = {}
    for code, name in nm.items():
        nn = re.sub(r"^\*?ST|^N|^C", "", name.replace(" ", ""))
        if len(nn) >= 3 or (len(nn) == 2 and nn not in ("中国", "国际", "科技", "电子", "银行")):
            names[nn] = code

    def bad(run_id, d):
        return (run_id in BAD_RUNS) or (BAD_DATES[0] <= d <= BAD_DATES[1])
    sets = {"all_news": build(con, names, raw, cal, nm), "robust_news": build(con, names, raw, cal, nm, exclude=bad)}
    R, _ = rs.regimes(sets["all_news"][0], cal, bench)
    fav = R["idx>MA60&宽度≥45%"]
    res = {"meta": {"rules": __doc__, "news_events": {k: v[1] for k, v in sets.items()},
                    "bad_runs_excluded": sorted(BAD_RUNS), "bad_dates_excluded": BAD_DATES,
                    "tuned_on_oos": "是：5/2 槽位、宽度45%、盘中-8% 是在 8692fac 的研究里同时看过 IS 与 OOS 后选定的；"
                                    "因此 2026-07..10 的 OOS 已不是真正样本外。干净留出期从 2026-11-02 开始（见 docs/MANUAL_AI.md）。",
                    "not_modeled": ["分钟级止损确认（p6 起模拟盘保险止损也改为触价即卖）"]},
           "results": []}
    from app.services.short_strategy import industry_map
    imap = industry_map()
    for setname, (arrays, _) in sets.items():
        for mode in ("news", "ind_veto", "ind"):
            if mode == "ind" and setname != "all_news":
                continue
            pmode = "news" if mode == "news" else "ind"
            periods = dict(PER[pmode])
            if mode == "ind_veto":
                periods = dict(PER["news"])        # 有新闻打分的区间
            for pn, (s, e) in periods.items():
                T = []
                for code, (S, ind) in arrays.items():
                    if mode == "news" and not ind["pos"].any():
                        continue
                    T += run_stock(code, S, ind, mode=mode, start=s, end=e)
                for slot_name, fn, cap in (("无槽位限制", lambda si: 10 ** 6, 0),
                                           ("好5/差2(含挂单)", lambda si: 5 if fav[si] else 2, 0),
                                           ("好5/差2+同行业≤2", lambda si: 5 if fav[si] else 2, 2)):
                    P = T if slot_name == "无槽位限制" else portfolio(T, fn, cal_pos, imap, cap)
                    m = stats(P, bench, cal_pos)
                    m.update(news_set=setname, mode=mode, period=pn, start=s, end=e, slots=slot_name)
                    res["results"].append(m)
                    print(json.dumps({k: m.get(k) for k in ("news_set", "mode", "period", "slots", "trades", "avg", "median", "win",
                                                            "pf", "t", "avg_ex_top3", "worst", "worst_raw", "unfilled")},
                                     ensure_ascii=False), flush=True)
    json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1, default=float)
    print("saved", OUT)


if __name__ == "__main__":
    main()