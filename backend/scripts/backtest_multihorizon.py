r"""多周期（短/中/长）时点一致回测：新闻 + 指标，顺势回撤入场。

只读数据库；不联网、不调 LLM、不发通知。输出 backend/reports/backtest/multihorizon_*（gitignore）。
用法（backend 目录）：
  .venv/Scripts/python.exe scripts/backtest_multihorizon.py [--rebuild-news]

无前视约定：
- 决策时点 = 交易日 D 收盘后。只用 pub_time 日期 <= D 的新闻（pub_time 缺失用 created_at），
  以及截至 D 的 K 线计算的指标；订单在 D+1 及之后执行。
- 回撤入场：信号后 W 个交易日内，以 D'-1 收盘时已知的 MA10/MA20/近高回撤价挂限价单，
  当日最低价触及则成交，成交价 = min(开盘, 挂单价)。开盘涨停/一字板不可买。
- 离场：止损价盘中触及即按 min(开盘, 止损价)；趋势破坏（收盘 < MA20 或 MA20 拐头向下）、
  新利空（变体 d）于次日开盘离场；到期按第 H 天收盘离场；一字跌停顺延。
- 价格用 change_pct 修复除权跳空后的复权序列；基准 = 全市场等权日收益（上证指数仅自 2026-04-15 才有）。
- 费用：往返 0.15%。
"""
from __future__ import annotations

import argparse, collections, json, math, os, re, sqlite3, statistics

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys as _sys  # noqa: E402
if HERE not in _sys.path:
    _sys.path.insert(0, HERE)
from app.services.sentiment import is_positive, is_veto  # noqa: E402  共享情绪规范（p6）
from app.services.price_adjust import adjust_factors  # noqa: E402  共享复权（p6）
OUT = os.path.join(HERE, "reports", "backtest")
DB = os.path.join(HERE, "data", "daily_report.db")
FEE = 0.0015
POS = ("利好",)
NEG = ("利空",)
HORIZONS = {"short": (5, 0.06), "medium": (20, 0.08), "long": (60, 0.10)}
FWD = (1, 3, 5, 10, 20, 60)


# ───────────── 指标（纯函数，便于测试） ─────────────
def sma(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        c = np.cumsum(np.insert(x, 0, 0.0))
        out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def rolling_max(x, n):
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        out[i] = np.max(x[i - n + 1:i + 1])
    return out


def adjust_series(close, chg):
    """用 change_pct 修正除权/拆分跳空，返回后复权系数（最后一日=1）。"""
    return np.array(adjust_factors(list(close), list(chg)))


def limit_pct(code, name=""):
    if "ST" in (name or "").upper():
        return 0.05
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code.startswith(("8", "4", "92")):
        return 0.30
    return 0.10


def indicators(o, h, l, c):
    ma10, ma20, ma60 = sma(c, 10), sma(c, 20), sma(c, 60)
    prev = np.insert(c[:-1], 0, np.nan)
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev), np.abs(l - prev)]), axis=0)
    atrp = sma(tr, 14) / c
    ret5 = c / np.insert(c, 0, [np.nan] * 5)[:len(c)] - 1
    ret10 = c / np.insert(c, 0, [np.nan] * 10)[:len(c)] - 1
    hh20 = rolling_max(h, 20)
    ma20_5 = np.insert(ma20, 0, [np.nan] * 5)[:len(c)]
    trend = (c > ma20) & (ma20 > ma60) & (ma20 > ma20_5)
    dif = ema(c, 12) - ema(c, 26)
    macd_hist = dif - ema(dif, 9)
    return dict(ma10=ma10, ma20=ma20, ma60=ma60, atrp=atrp, ret5=ret5, ret10=ret10, hh20=hh20,
                ma20_5=ma20_5, trend=trend, dif=dif, macd_hist=macd_hist)


def ema(x, n):
    out = np.empty(len(x))
    a = 2 / (n + 1)
    for i, v in enumerate(x):
        out[i] = v if i == 0 else a * v + (1 - a) * out[i - 1]
    return out


def anti_chase_ok(ind, i, *, max_ret5=0.12, max_ret10=0.20, max_dist=0.12, max_atr=0.06):
    return (ind["ret5"][i] <= max_ret5 and ind["ret10"][i] <= max_ret10
            and ind["c"][i] / ind["ma20"][i] - 1 <= max_dist and ind["atrp"][i] <= max_atr)


def pullback_level(kind, ind, j, sig_high):
    """在第 j 日挂单价（只用 j-1 及之前数据）。"""
    p = j - 1
    if kind == "ma10":
        return ind["ma10"][p] * 1.01
    if kind == "ma20":
        return ind["ma20"][p] * 1.01
    if kind == "retrace5":
        return sig_high * 0.95
    raise ValueError(kind)


# ───────────── 新闻 → 个股 ─────────────
def build_news(con, names, exclude=None):
    """exclude(run_id, date) -> True 时丢弃该条（稳健性检验：剔除不可靠打分批次）。情绪走共享规范化。"""
    rows = con.execute(
        "select title, coalesce(brief,''), substr(coalesce(content,''),1,300), coalesce(pub_time, created_at), score, sentiment, run_id "
        "from analyzed_news where score>=6.5 and coalesce(sentiment,'')<>'' and coalesce(pub_time,created_at)>='2026-03-01' "
        "order by score desc").fetchall()
    rows = [r for r in rows if is_positive(r[5]) or is_veto(r[5])]
    if exclude is not None:
        rows = [r for r in rows if not exclude(r[6], str(r[3])[:10])]
    seen, events = set(), []
    name_items = [(n, c) for n, c in names.items()]
    code_re = re.compile(r"(?<!\d)([036]\d{5})(?!\d)")
    for title, brief, content, ts, score, sent, _rid in rows:
        d = str(ts)[:10]
        key = (title, d, is_positive(sent))
        if key in seen:
            continue
        seen.add(key)
        text = f"{title} {brief} {content}"
        codes = {m for m in code_re.findall(text) if m in names.values()}
        for n, c in name_items:
            if n in text:
                codes.add(c)
        if len(codes) > 5:      # 列表型/行业综述新闻，不视为个股新闻
            continue
        for c in codes:
            events.append((c, d, float(score), "pos" if is_positive(sent) else "neg"))
    return events, len(rows), len(seen)


def load(con, start):
    pri = {"unadjusted": 0, "legacy_unknown": 1, "qfq": 2}
    raw = collections.defaultdict(dict)
    nm = {}
    for code, name, d, o, h, l, c, chg, basis in con.execute(
            "select code,name,date,open,high,low,close,change_pct,adjustment_basis from stock_klines "
            "where is_active=1 and date>=?", [start]):
        if not c or not o or c <= 0:
            continue
        cur = raw[code].get(d)
        p = pri.get(basis, 9)
        if cur is None or p < cur[-1]:
            raw[code][d] = (o, h, l, c, chg, p)
        if name:
            nm[code] = name
    cal = [r[0] for r in con.execute(
        "select date from stock_klines where date>=? and is_active=1 group by date having count(*)>3000 order by date", [start])]
    ew = {d: v for d, v in con.execute(
        "select date, avg(change_pct) from stock_klines where date>=? and is_active=1 and adjustment_basis='unadjusted' "
        "and change_pct between -21 and 21 group by date", [start])}
    bench = np.array([ew.get(d, 0.0) or 0.0 for d in cal]) / 100
    return raw, nm, cal, np.cumprod(1 + bench)


def stock_arrays(raw_code, cal):
    ix = [d for d in cal if d in raw_code]
    if len(ix) < 80:
        return None
    a = np.array([raw_code[d][:4] for d in ix], dtype=float)
    chg = [raw_code[d][4] for d in ix]
    chg = [float("nan") if v is None else float(v) for v in chg]
    f = adjust_series(a[:, 3], chg)
    o, h, l, c = (a[:, k] * f for k in range(4))
    rawc = a[:, 3]
    return np.array(ix), o, h, l, c, rawc


# ───────────── 模拟 ─────────────
def prepare(code, name, S, news_pos, news_neg):
    ix, o, h, l, c, rawc = S
    ind = indicators(o, h, l, c)
    ind["c"] = c
    lim = limit_pct(code, name)
    prevc = np.insert(c[:-1], 0, np.nan)
    ind["up_open"] = o >= prevc * (1 + lim) * 0.995
    ind["down_lock"] = (h == l) & (c <= prevc * (1 - lim) * 1.005)
    n = len(ix)

    def day_scores(ev):
        arr = np.zeros(n)
        for d, s in ev.items():
            k = int(np.searchsorted(ix, d))      # 非交易日新闻归到下一个交易日（盘前已知）
            if k < n:
                arr[k] = max(arr[k], s)
        return arr
    ind["pos"] = day_scores(news_pos.get(code, {}))
    ind["neg"] = day_scores(news_neg.get(code, {}))
    return ind


def rolling_any_max(arr, lb):
    out = np.zeros(len(arr))
    for k in range(lb):
        out[k:] = np.maximum(out[k:], arr[:len(arr) - k])
    return out


def simulate_stock(S, ind, cal_pos, bench, *, variant, entry, pb_kind, window, horizon, stop, news_th, news_lb,
                   start, end, macd=False, near_high=False, close_stop=False, cancel_ma20_down=False,
                   trend_exit_close=False, allowed=None, mask_only=False, expiry_review=False, max_hold_days_hard=15):
    ix, o, h, l, c, _ = S
    n = len(ix)
    use_news = variant in ("a", "c", "d")
    use_ind = variant in ("b", "c", "d")
    lo, hi = int(np.searchsorted(ix, start)), int(np.searchsorted(ix, end, side="right"))
    mask = np.zeros(n, dtype=bool)
    mask[max(lo, 60):hi] = True
    mask[n - 1] = False
    with np.errstate(invalid="ignore"):
        if use_news:
            pmax = rolling_any_max(ind["pos"], news_lb)
            nmax = rolling_any_max(ind["neg"], news_lb)
            mask &= (pmax >= news_th) & (nmax < 6.5)
        if use_ind:
            mask &= ind["trend"] & (ind["ret5"] <= 0.12) & (ind["ret10"] <= 0.20) \
                & (c / ind["ma20"] - 1 <= 0.12) & (ind["atrp"] <= 0.06)
            if not use_news:
                mask &= h >= ind["hh20"] * 0.999
            if macd:                # MACD 柱不为负（DIF >= DEA）
                mask &= ind["macd_hist"] >= 0
            if near_high:           # 收盘距 20 日最高 <3% 视为追高
                mask &= c < ind["hh20"] * 0.97
    if allowed is not None:
        mask &= allowed
    if mask_only:
        return mask
    gap = window if entry == "pullback" else news_lb
    if not use_news:
        gap = 10
    trades, signals, unfilled = [], 0, 0
    last_sig, busy_until = -999, -1
    for i in map(int, np.nonzero(mask)[0]):
        if i <= busy_until or i - last_sig <= gap:
            continue
        signals += 1
        last_sig = i
        fill_j = fill_p = None
        if entry == "immediate":
            j = i + 1
            if not ind["up_open"][j] and not ind["down_lock"][j]:
                fill_j, fill_p = j, o[j]
        else:
            sig_high = h[i]
            for j in range(i + 1, min(n, i + 1 + window)):
                if use_news and ind["neg"][i + 1:j].max(initial=0) >= 6.5:
                    break
                if use_ind and not (c[j - 1] > ind["ma20"][j - 1] > ind["ma60"][j - 1]):
                    break            # 趋势已坏 → 放弃（不抄底）
                if cancel_ma20_down and ind["ma20"][j - 1] < ind["ma20_5"][j - 1]:
                    break
                sig_high = max(sig_high, h[j - 1])
                lvl = pullback_level(pb_kind, ind, j, sig_high)
                if l[j] <= lvl and h[j] != l[j]:
                    fill_j, fill_p = j, min(o[j], lvl)
                    break
        if fill_j is None:
            unfilled += 1
            continue
        buy, stop_p = fill_p, fill_p * (1 - stop)
        exit_j = exit_p = why = None
        pending = None
        for j in range(fill_j, n):
            if j > fill_j:
                if ind["down_lock"][j]:
                    continue
                if pending:
                    exit_j, exit_p, why = j, o[j], pending
                    break
                if close_stop and c[j] <= stop_p:
                    exit_j, exit_p, why = j, c[j], "stop"
                    break
                if not close_stop and l[j] <= stop_p:
                    exit_j, exit_p, why = j, min(o[j], stop_p), "stop"
                    break
                if trend_exit_close and (c[j] < ind["ma20"][j] or ind["ma20"][j] < ind["ma20_5"][j]):
                    exit_j, exit_p, why = j, c[j], "trend_break"     # 模拟盘口径：收盘判定、收盘价离场
                    break
                if j - fill_j + 1 >= horizon:
                    if expiry_review:
                        from app.services.expiry_review import expiry_review_decision
                        decision = expiry_review_decision({'entry_price': buy}, close=c[j],
                            days_held=j-fill_j+1, features={'ma20': ind['ma20'][j], 'ma20_prev5': ind['ma20_5'][j]},
                            cfg={'max_hold_days': horizon, 'stop_loss_pct': stop*100,
                                 'exit_on_negative_news': True, 'exit_on_ma20_break': True},
                            negative_news=variant == 'd' and ind['neg'][j] >= 6.5,
                            max_hold_days_hard=max_hold_days_hard)
                        if decision:
                            exit_j, exit_p, why = j, c[j], decision['category']
                            break
                        continue
                    exit_j, exit_p, why = j, c[j], "time"
                    break
            elif c[j] <= stop_p and not close_stop:
                pending = "stop"         # T+1：当日不可卖
            if pending is None and (c[j] < ind["ma20"][j] or ind["ma20"][j] < ind["ma20_5"][j]):
                pending = "trend_break"
            if pending is None and variant == "d" and ind["neg"][j] >= 6.5:
                pending = "neg_news"
        if exit_j is None:
            trades.append(dict(sig=ix[i], entry=ix[fill_j], done=False))
            busy_until = n
            continue
        busy_until = exit_j
        gi, ge = cal_pos[ix[fill_j]], cal_pos[ix[exit_j]]
        base = bench[gi - 1]
        ret = exit_p / buy - 1 - FEE
        fwd = {}
        for k in FWD:
            jj = fill_j + k - 1
            if jj < n:
                fwd[k] = c[jj] / buy - 1 - FEE - (bench[cal_pos[ix[jj]]] / base - 1)
        trades.append(dict(sig=ix[i], entry=ix[fill_j], exit=ix[exit_j], ret=ret, excess=ret - (bench[ge] / base - 1),
                           days=exit_j - fill_j + 1, why=why, fwd=fwd, done=True,
                           post_exit={k: float(c[exit_j+k]/exit_p-1) for k in (5, 10) if exit_j+k < n}))
    return trades, signals, unfilled

def metrics(trades, signals, unfilled):
    done = [t for t in trades if t["done"]]
    ex = [t["excess"] for t in done]
    m = dict(trades=len(done), open=len(trades) - len(done), signals=signals,
             unfilled=round(unfilled / signals, 3) if signals else None)
    if not ex:
        return m
    g, ls = sum(x for x in ex if x > 0), -sum(x for x in ex if x < 0)
    curve, peak, mdd, eq = {}, 1.0, 0.0, 1.0
    for t in sorted(done, key=lambda t: t["exit"]):
        curve.setdefault(t["exit"], []).append(t["excess"])
    for d in sorted(curve):        # 按离场日把当日平仓交易等权、以 10% 仓位计入净值
        for x in curve[d]:
            eq *= 1 + 0.1 * x       # 每笔 10% 仓位
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)
    m.update(win=round(sum(x > 0 for x in ex) / len(ex), 3), avg=round(statistics.mean(ex) * 100, 2),
             median=round(statistics.median(ex) * 100, 2), pf=round(g / ls, 2) if ls else None,
             mdd=round(mdd * 100, 1), days=round(statistics.mean(t["days"] for t in done), 1),
             small=len(done) < 30)
    for k in FWD:
        v = [t["fwd"][k] for t in done if k in t["fwd"]]
        if v:
            m[f"fwd{k}"] = round(statistics.mean(v) * 100, 2)
            m[f"fwd{k}_n"] = len(v)
    return m



# ───────────── 供应链传导对照（--supply-chain） ─────────────
def build_sc_events(con, start="2026-03-01"):
    """对去重后的高分利好/利空新闻做供应链传导，返回 [(code, date, score, side, weight, relation, choke)]（不含 direct）。"""
    import sys as _s
    _s.path[:0] = [HERE]
    from app.services.supply_chain import load_map, propagate
    m = load_map()
    rows = con.execute(
        "select title, coalesce(brief,''), coalesce(pub_time, created_at), score, sentiment, scoring_metadata_json "
        "from analyzed_news where score>=6.5 and coalesce(sentiment_norm, sentiment) in ('利好','利空','风险') and coalesce(pub_time,created_at)>=?",
        [start]).fetchall()
    seen, out = set(), []
    for title, brief, ts, score, sent, meta in rows:
        d = str(ts)[:10]
        if (title, d) in seen:
            continue
        seen.add((title, d))
        try:
            md = json.loads(meta or "{}")
        except Exception:
            md = {}
        links = propagate(f"{title} {brief}", m, chain_tag=str(md.get("supply_chain") or ""),
                          up_codes=md.get("supply_chain_codes") or ())
        for c, l in links.items():
            if l["relation"] == "direct":
                continue
            out.append((c, d, float(score), "pos" if is_positive(sent) else "neg", l["weight"], l["relation"], l["choke"]))
    return out, m


def _day_arr(ix, ev, n, fn=max):
    arr = np.zeros(n)
    for d, v in ev:
        k = int(np.searchsorted(ix, d))
        if k < n:
            arr[k] = fn(arr[k], v)
    return arr


def run_supply_chain(con, arrays, cal, cal_pos, bench, nm, min_w=0.5, lb=3, top_n=5):
    ev, m = build_sc_events(con)
    by = collections.defaultdict(lambda: {"pos": [], "neg": [], "rank": [], "rank_boost": []})
    for c, d, s, side, w, rel, ch in ev:
        if w < min_w or c not in arrays:
            continue
        by[c][side].append((d, s))
        if side == "pos":
            by[c]["rank"].append((d, s * w))
            by[c]["rank_boost"].append((d, s * w + (0.3 * ch if rel in ("upstream_chokepoint", "peer", "manual") else 0)))
    map_codes = {c for ch in m["chains"].values() for n in ch["nodes"] for c, _ in n["stocks"]}
    print("sc links", len(ev), "stocks w/ pos", sum(1 for v in by.values() if v["pos"]), "map stocks", len(map_codes), flush=True)
    # 回看偏差敏感性：剔除地图中 2026-04-01→10-29 涨幅最高的 20%
    rets = {}
    for c in map_codes:
        if c in arrays:
            S = arrays[c][0]
            i0, i1 = int(np.searchsorted(S[0], "2026-04-01")), len(S[0]) - 1
            if i0 < i1:
                rets[c] = S[4][i1] / S[4][i0] - 1
    top = set(sorted(rets, key=rets.get, reverse=True)[: max(1, len(rets) // 5)])
    print("excluded top rallies:", sorted((c, nm.get(c, ""), round(rets[c] * 100)) for c in top), flush=True)
    periods = {"IS": ("2026-04-01", "2026-06-30"), "OOS": ("2026-07-01", "2026-10-29")}
    kw = dict(variant="d", entry="pullback", pb_kind="ma10", window=5, stop=0.06, news_th=6.5, news_lb=lb,
              macd=True, near_high=True, close_stop=True, cancel_ma20_down=True, trend_exit_close=True)
    results = []

    def inds(code, mode, exclude):
        S, ind = arrays[code]
        n = len(S[0])
        sc = by.get(code)
        ind2 = dict(ind)
        rank = rolling_any_max(ind["pos"], lb)
        if mode in ("b", "c", "d") and sc and not (exclude and code in top):
            psc = _day_arr(S[0], sc["pos"], n)
            ind2["pos"] = np.maximum(ind["pos"], psc)
            r = _day_arr(S[0], sc["rank_boost" if mode in ("c", "d") else "rank"], n)
            rank = np.maximum(rank, rolling_any_max(r, lb))
            if mode == "d":
                ind2["neg"] = np.maximum(ind["neg"], _day_arr(S[0], sc["neg"], n))
        elif mode == "d" and sc:
            ind2["neg"] = np.maximum(ind["neg"], _day_arr(S[0], sc["neg"], n))
        return S, ind2, rank

    for H in (5, 20):
        for exclude in (False, True):
            for mode in ("a", "b", "c", "d"):
                if exclude and mode == "a":
                    continue
                for capped in (True, False):
                    for pname, (s, e) in periods.items():
                        prepared, cand = {}, collections.defaultdict(list)
                        for code in arrays:
                            S, ind2, rank = inds(code, mode, exclude)
                            if not ind2["pos"].any():
                                continue
                            mk = simulate_stock(S, ind2, cal_pos, bench, horizon=H, start=s, end=e, mask_only=True, **kw)
                            prepared[code] = (S, ind2, mk)
                            if capped:
                                for i in np.nonzero(mk)[0]:
                                    cand[S[0][i]].append((rank[i], code, int(i)))
                        allow = collections.defaultdict(set)
                        if capped:
                            for d, lst in cand.items():
                                for _, code, i in sorted(lst, reverse=True)[:top_n]:
                                    allow[code].add(i)
                        T, sig, unf = [], 0, 0
                        for code, (S, ind2, mk) in prepared.items():
                            al = None
                            if capped:
                                al = np.zeros(len(S[0]), dtype=bool)
                                al[list(allow.get(code, ()))] = True
                            t, a, u = simulate_stock(S, ind2, cal_pos, bench, horizon=H, start=s, end=e, allowed=al, **kw)
                            T += t; sig += a; unf += u
                        mt = metrics(T, sig, unf)
                        mt.update(horizon=H, mode=mode, exclude_top_rally=exclude, top5_cap=capped, period=pname)
                        results.append(mt)
                        print(json.dumps({k: v for k, v in mt.items() if not k.startswith("fwd")}, ensure_ascii=False, default=float), flush=True)
    json.dump(dict(results=results, excluded=sorted(top), map_version=m["version"]),
              open(os.path.join(OUT, "multihorizon_supply_chain.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1, default=float)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-01-01")
    ap.add_argument("--supply-chain", action="store_true", help="供应链传导对照：a 直连 / b +传导候选 / c +卡点加权 / d +传导利空否决离场")
    ap.add_argument("--final", action="store_true", help="只跑模拟盘最终规则（短线 d + MA10 回踩）及 MACD/近高过滤对照")
    args = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    raw, nm, cal, bench = load(con, args.start)
    cal_pos = {d: i for i, d in enumerate(cal)}
    names = {}
    for code, name in nm.items():
        n = re.sub(r"^\*?ST|^N|^C", "", name.replace(" ", ""))
        if len(n) >= 3 or (len(n) == 2 and n not in ("中国", "国际", "科技", "电子", "银行")):
            names[n] = code
    events, n_raw, n_dedup = build_news(con, names)
    news_pos, news_neg = collections.defaultdict(dict), collections.defaultdict(dict)
    for c_, d, s, kind in events:
        tgt = news_pos if kind == "pos" else news_neg
        tgt[c_][d] = max(tgt[c_].get(d, 0), s)
    print("news rows", n_raw, "dedup", n_dedup, "stock-links", len(events), flush=True)
    arrays = {}
    for code in raw:
        S = stock_arrays(raw[code], cal)
        if S:
            arrays[code] = (S, prepare(code, nm.get(code, ""), S, news_pos, news_neg))
    print("stocks", len(arrays), "cal", cal[0], cal[-1], len(cal), flush=True)

    if args.supply_chain:
        return run_supply_chain(con, arrays, cal, cal_pos, bench, nm)
    if args.final:
        periods = {"IS": ("2026-04-01", "2026-06-30"), "OOS": ("2026-07-01", "2026-10-29")}
        out = []
        for th in (6.5, 8.0):
            for macd, near_high, tclose in ((False, False, False), (True, False, False), (False, True, False),
                                            (True, True, False), (True, True, True)):
                if True:
                    for pname, (s, e) in periods.items():
                        T, sig, unf = [], 0, 0
                        for code, (S, ind) in arrays.items():
                            if not ind["pos"].any():
                                continue
                            t, a, u = simulate_stock(S, ind, cal_pos, bench, variant="d", entry="pullback", pb_kind="ma10",
                                                     window=5, horizon=5, stop=0.06, news_th=th, news_lb=3, start=s,
                                                     end=e, macd=macd, near_high=near_high, close_stop=True,
                                                     cancel_ma20_down=True, trend_exit_close=tclose)
                            T += t; sig += a; unf += u
                        m = metrics(T, sig, unf)
                        m.update(news_th=th, macd=macd, near_high=near_high, trend_exit_close=tclose, period=pname)
                        out.append(m)
                        print(json.dumps(m, ensure_ascii=False, default=float), flush=True)
        json.dump(out, open(os.path.join(OUT, "multihorizon_final.json"), "w", encoding="utf-8"), ensure_ascii=False,
                  indent=1, default=float)
        return
    periods = {"IS": ("2026-04-01", "2026-06-30"), "OOS": ("2026-07-01", "2026-10-29")}
    ind_periods = {"IS": ("2025-04-01", "2025-12-31"), "OOS": ("2026-01-01", "2026-10-29")}
    grid = []
    for hz, (H, stop) in HORIZONS.items():
        for variant in ("a", "b", "c", "d"):
            for entry in ("immediate", "pullback"):
                if variant == "a" and entry == "pullback":
                    pass
                for pb in (("ma10", "ma20", "retrace5") if entry == "pullback" else ("-",)):
                    for th in ((6.5, 8.0) if variant != "b" else (0,)):
                        grid.append((hz, H, stop, variant, entry, pb, th))
    results, all_trades = [], []
    for hz, H, stop, variant, entry, pb, th in grid:
        pers = dict(periods)
        if variant == "b":
            pers.update({"IS_long": ind_periods["IS"], "OOS_long": ind_periods["OOS"]})
        for pname, (s, e) in pers.items():
            T, sig, unf = [], 0, 0
            for code, (S, ind) in arrays.items():
                if variant != "b" and not ind["pos"].any():
                    continue
                t, a, u = simulate_stock(S, ind, cal_pos, bench, variant=variant, entry=entry, pb_kind=pb if pb != "-" else "ma10",
                                         window=5, horizon=H, stop=stop, news_th=th, news_lb=3, start=s, end=e)
                T += t; sig += a; unf += u
            m = metrics(T, sig, unf)
            m.update(horizon=hz, variant=variant, entry=entry, pullback=pb, news_th=th, period=pname)
            results.append(m)
            print(json.dumps(m, ensure_ascii=False, default=float), flush=True)
            if variant in ("c", "d") and pname in ("IS", "OOS"):
                for t in T:
                    if t["done"]:
                        all_trades.append({**t, "horizon": hz, "variant": variant, "entry_mode": entry, "pb": pb,
                                           "th": th, "period": pname})
    json.dump(dict(results=results, meta=dict(news_rows=n_raw, news_dedup=n_dedup, links=len(events),
                                               stocks=len(arrays), cal=[cal[0], cal[-1], len(cal)])),
              open(os.path.join(OUT, "multihorizon_results.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump(all_trades, open(os.path.join(OUT, "multihorizon_trades_cd.json"), "w", encoding="utf-8"), ensure_ascii=False)


if __name__ == "__main__":
    main()








