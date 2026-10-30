"""新信号方向研究（只读、离线、零 LLM）：事件类型事件研究 / 突破入场 / 行业层面信号。

用法（backend 目录）：.venv/Scripts/python.exe scripts/research_signals.py
输出：reports/backtest/research_*.csv、research_summary.json
口径：成本/涨跌停/停牌与 backtest_walkforward 相同；样本内 < 2026-08-17，样本外 >= 2026-08-17（只评估一次）。
"""
from __future__ import annotations

import collections, csv, json, math, os, re, sqlite3, statistics, sys, unicodedata
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "legacy"), os.path.join(HERE, "scripts")]
from backtest_walkforward import load_market, limit_pct, BUY_COST, SELL_COST, OUT, DB  # noqa

SPLIT = "2026-08-17"
EXCLUDE_RUNS = set(range(164, 200))
TICK = 0.01

# ───────── 事件类型规则（透明、可审计） ─────────
EVENT_RULES = [
    ("减持", r"减持(?!.*(完毕|结果|实施完成))|拟减持|减持计划"),
    ("回购/增持", r"回购(股份|公司股份|方案|计划|进展|实施)|增持(计划|股份|公司股份|进展|实施)|拟增持|拟回购"),
    ("中标/订单/合同", r"中标|预中标|签订.*(合同|协议)|重大(经营)?合同|订单|框架协议"),
    ("业绩大增/扭亏", r"__EARN_UP__"),
    ("业绩大降/转亏", r"__EARN_DOWN__"),
    ("重组/并购/复牌", r"重大资产重组|资产重组|发行股份.*购买资产|收购|并购|吸收合并|复牌|重组"),
    ("定增", r"定向增发|向特定对象发行|非公开发行|定增"),
    ("解禁", r"解禁|限售股.*上市流通|限售股份上市流通"),
    ("监管处罚/立案", r"立案|行政处罚|监管措施|警示函|纪律处分|公开谴责|退市风险|终止上市"),
    ("获批/临床", r"获批|批准上市|注册证|临床试验|FDA|NMPA|药品注册|通过一致性评价"),
    ("政策利好", r"__POLICY__"),
]
EARN_CTX = r"(净利|归母|利润|业绩|营收|扣非)"
PCT = r"(?:增长|增|上升|同比增长|同比增|大增|预增)\s*([0-9]+(?:\.[0-9]+)?)\s*%"
PCT_DOWN = r"(?:下降|下滑|减少|同比下降|同比减少|预减)\s*([0-9]+(?:\.[0-9]+)?)\s*%"


def classify(title: str) -> list:
    t = title or ""
    out = []
    for name, rx in EVENT_RULES:
        if rx == "__EARN_UP__":
            if re.search(EARN_CTX, t) and (re.search(r"扭亏|扭转亏损|同比扭亏", t) or
                                          any(float(x) >= 50 for x in re.findall(PCT, t))):
                out.append(name)
        elif rx == "__EARN_DOWN__":
            if re.search(EARN_CTX, t) and (re.search(r"转亏|由盈转亏|首亏|亏损扩大|续亏", t) or
                                          any(float(x) >= 50 for x in re.findall(PCT_DOWN, t))):
                out.append(name)
        elif rx == "__POLICY__":
            continue
        elif re.search(rx, t):
            out.append(name)
    return out


POLICY_RX = r"(国务院|发改委|工信部|财政部|央行|证监会|商务部|多部门|四部门|三部门|印发|出台|发布).{0,20}(支持|促进|推动|加快|鼓励|扶持|方案|意见|规划|政策)"


def norm(s):
    return unicodedata.normalize("NFKC", s or "").replace(" ", "")


def main():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    runs = con.execute("select id, run_date, market_snapshot_date from analysis_runs where status='completed' "
                       "and market_snapshot_date is not null order by id").fetchall()
    by_day = {}
    for rid, rd, sd in runs:
        if rid not in EXCLUDE_RUNS:
            by_day[rd] = (rid, sd)
    run_ids = [v[0] for v in by_day.values()]
    # 名称表
    last = con.execute("select max(date) from stock_snapshots").fetchone()[0]
    names = {}
    for code, name in con.execute("select code, name from stock_snapshots where date=?", [last]):
        n = norm(name)
        n = re.sub(r"^(\*?ST)", "", n)
        n = re.sub(r"-[UW]$", "", n)
        if len(n) >= 2:
            names[n] = code
    from app.services.short_strategy import industry_map
    imap = industry_map()
    # 新闻（按标题去重：同一标题取最早发布）
    seen = {}
    q = ",".join("?" * len(run_ids))
    for rid, title, pub, score, sent, sector, src in con.execute(
            f"select run_id, title, pub_time, score, sentiment, sector, source from analyzed_news where run_id in ({q})", run_ids):
        key = re.sub(r"^【(公告|研报)】", "", norm(title))[:60]
        if not key:
            continue
        rd = next((d for d, v in by_day.items() if v[0] == rid), None)
        cur = seen.get(key)
        item = {"title": title or "", "pub": pub or "", "score": score if isinstance(score, (int, float)) else None,
                "sent": sent or "", "src": src or "", "run_date": rd, "snap": by_day[rd][1] if rd else None}
        if cur is None or (item["pub"] and item["pub"] < (cur["pub"] or "9")):
            seen[key] = item
    news = list(seen.values())
    print("去重新闻", len(news), flush=True)
    # 关联个股
    code_rx = re.compile(r"(?<!\d)([036]\d{5}|8\d{5}|4\d{5}|92\d{4})(?!\d)")
    for n in news:
        t = norm(n["title"])
        m = code_rx.search(t)
        code = m.group(1) if m else None
        if not code:
            head = re.split(r"[：:]", re.sub(r"^【[^】]*】", "", t), 1)[0]
            head = re.sub(r"^(\*?ST)", "", head)
            if 2 <= len(head) <= 8 and head in names:
                code = names[head]
        n["code"] = code
        n["types"] = classify(n["title"]) if code else []
        if not code and re.search(POLICY_RX, t):
            n["types"] = ["政策利好"]
    linked = [n for n in news if n["code"]]
    codes = sorted({n["code"] for n in linked} | set(imap.keys()) & set(names.values()))
    mkt = load_market(codes, "2026-03-01")
    k, cal, sh, ew = mkt
    idx = {d: i for i, d in enumerate(cal)}

    def entry_day(n):
        pub = n["pub"]
        d = pub[:10] if pub else (n["snap"] or n["run_date"])
        tm = pub[11:19] if len(pub) >= 19 else "00:00:00"
        if not d:
            return None, "unknown"
        if tm != "00:00:00" and tm < "09:25:00" and d in idx:
            return d, "pre_open"
        timing = "after_close" if tm >= "15:00:00" else ("intraday" if tm != "00:00:00" else "date_only")
        nxt = next((x for x in cal if x > d), None)
        return nxt, timing

    # ───────── 1. 事件研究 ─────────
    events = []
    dedup = set()
    for n in linked:
        if not n["types"]:
            continue
        E, timing = entry_day(n)
        if not E or E not in idx:
            continue
        bar = k[n["code"]].get(E)
        if not bar:
            continue
        o, h, l, c, chg, _ = bar
        prev = c / (1 + chg / 100) if chg not in (None, -100) else o
        if o >= prev * (1 + limit_pct(n["code"]) / 100) * 0.995:
            limit_open = True
        else:
            limit_open = False
        i = idx[E]
        pd_ = cal[i - 1] if i > 0 else None
        pbar = k[n["code"]].get(pd_) if pd_ else None
        moved = (pbar[4] or 0) if pbar else 0
        cum = {}
        for H in (1, 3, 5, 10, 20):
            if i + H - 1 >= len(cal):
                continue
            last_d = cal[i + H - 1]
            lb = k[n["code"]].get(last_d)
            if not lb:
                continue
            r = lb[3] / o - 1
            b = 1.0
            for d in cal[i:i + H]:
                b *= 1 + (ew.get(d) or 0) / 100
            # 当日开盘->收盘的基准近似：首日用等权当日涨跌
            cum[H] = r - (b - 1)
        for tp in n["types"]:
            key = (n["code"], tp, E)
            if key in dedup:
                continue
            dedup.add(key)
            events.append({"code": n["code"], "type": tp, "E": E, "timing": timing, "score": n["score"],
                           "moved": moved, "limit_open": limit_open, "half": "IS" if E < SPLIT else "OOS", **{f"ar{h}": v for h, v in cum.items()},
                           "title": n["title"][:60]})
    def tstat(xs):
        return statistics.mean(xs) / (statistics.stdev(xs) / math.sqrt(len(xs))) if len(xs) > 2 and statistics.stdev(xs) > 0 else 0
    def band(s):
        return "无分" if s is None else "≥8" if s >= 8 else "6.5-8" if s >= 6.5 else "5-6.5" if s >= 5 else "<5"
    es_rows = []
    cells = 0
    def add_rows(label, evs):
        nonlocal cells
        for H in (1, 3, 5, 10, 20):
            xs = [e[f"ar{H}"] for e in evs if f"ar{H}" in e and not e["limit_open"]]
            if len(xs) < 5:
                continue
            cells += 1
            es_rows.append({"group": label, "H": H, "n": len(xs), "mean%": round(statistics.mean(xs) * 100, 2),
                            "median%": round(statistics.median(xs) * 100, 2), "hit%": round(sum(x > 0 for x in xs) / len(xs) * 100, 1),
                            "t": round(tstat(xs), 2)})
    types = [r[0] for r in EVENT_RULES]
    for tp in types:
        evs = [e for e in events if e["type"] == tp]
        add_rows(f"{tp}|全部", evs)
        add_rows(f"{tp}|样本内", [e for e in evs if e["half"] == "IS"])
        add_rows(f"{tp}|样本外", [e for e in evs if e["half"] == "OOS"])
        for b in ("≥8", "6.5-8", "5-6.5", "<5", "无分"):
            add_rows(f"{tp}|分数{b}", [e for e in evs if band(e["score"]) == b])
        add_rows(f"{tp}|T日已涨>5%", [e for e in evs if e["moved"] > 5])
        add_rows(f"{tp}|T日未涨>5%", [e for e in evs if e["moved"] <= 5])
    timing_ct = collections.Counter(e["timing"] for e in events)
    write(os.path.join(OUT, "research_event_study.csv"), es_rows)
    write(os.path.join(OUT, "research_events.csv"), events)

    # 一致性：样本内与样本外同向且 |t|>=2（以 5 日为主）
    consistent = []
    for tp in types:
        for H in (1, 3, 5, 10):
            a = next((r for r in es_rows if r["group"] == f"{tp}|样本内" and r["H"] == H), None)
            b = next((r for r in es_rows if r["group"] == f"{tp}|样本外" and r["H"] == H), None)
            if a and b and a["n"] >= 20 and b["n"] >= 10 and a["mean%"] * b["mean%"] > 0 and abs(a["t"]) >= 2:
                consistent.append({"type": tp, "H": H, "IS_mean%": a["mean%"], "IS_t": a["t"], "IS_n": a["n"],
                                   "OOS_mean%": b["mean%"], "OOS_t": b["t"], "OOS_n": b["n"]})

    # ───────── 交易模拟（共用） ─────────
    def run_trade(code, E, entry_px, hold, stop=6.0, name=""):
        i = idx[E]; peak = entry_px; days = 0; pending = None
        for d in cal[i:]:
            b = k[code].get(d)
            if not b:
                continue
            o, h, l, c, chg, _ = b
            if pending:
                return d, o, pending
            days += 1; peak = max(peak, c)
            why = None
            if (c / entry_px - 1) * 100 <= -stop + 1e-9:
                why = "stop_loss"
            elif (peak / entry_px - 1) * 100 >= 8 - 1e-9 and (c / peak - 1) * 100 <= -4 + 1e-9:
                why = "trailing"
            elif days >= hold:
                why = "max_hold"
            if why:
                if chg is not None and chg <= -(limit_pct(code, name) - 0.3):
                    pending = why; continue
                return d, c, why
        return None, None, "open_at_end"

    def portfolio(entries, max_pos=5, pos=0.10):
        """entries: (E, code, px, exit_d, exit_px, why, meta) 已算好；按日期组合约束 5 只。"""
        entries = sorted(entries, key=lambda x: x[0])
        nav_cash = 1.0; open_ = []; taken = []
        for e in entries:
            E = e[0]
            open_ = [x for x in open_ if (x[3] or "9999") >= E]
            if len(open_) >= max_pos or any(x[1] == e[1] for x in open_):
                continue
            open_.append(e); taken.append(e)
        return taken

    def stats(trs, label):
        cl = [t for t in trs if t[5] != "open_at_end" and t[3]]
        if not cl:
            return {"variant": label, "trades": 0}
        rs = [t[4] * (1 - SELL_COST) / (t[2] * (1 + BUY_COST)) - 1 for t in cl]
        w = [x for x in rs if x > 0]; ls = [x for x in rs if x <= 0]
        def bret(a, b, kind):
            if kind == "sh":
                p = [d for d in cal if d < a]
                pa, pb = (sh.get(p[-1]) if p else None), sh.get(b)
                return (pb / pa - 1) if pa and pb else 0
            r = 1.0
            for d in cal:
                if a <= d <= b:
                    r *= 1 + (ew.get(d) or 0) / 100
            return r - 1
        ex_ew = [r - bret(t[0], t[3], "ew") for r, t in zip(rs, cl)]
        ex_sh = [r - bret(t[0], t[3], "sh") for r, t in zip(rs, cl)]
        # 组合 NAV（10%/笔，按平仓日记账的近似回撤）
        nav = 1.0; pk = 1.0; mdd = 0
        for r, t in sorted(zip(rs, cl), key=lambda x: x[1][3]):
            nav *= 1 + 0.10 * r; pk = max(pk, nav); mdd = min(mdd, nav / pk - 1)
        return {"variant": label, "trades": len(rs), "win%": round(len(w) / len(rs) * 100, 1),
                "avg%": round(statistics.mean(rs) * 100, 2), "median%": round(statistics.median(rs) * 100, 2),
                "PF": round(sum(w) / -sum(ls), 2) if ls and sum(ls) < 0 else 99,
                "ex_ew%": round(statistics.mean(ex_ew) * 100, 2), "ex_sse%": round(statistics.mean(ex_sh) * 100, 2),
                "maxDD%": round(mdd * 100, 2), "gate": gate(len(rs), len(w) / len(rs), statistics.mean(ex_ew),
                                                              (sum(w) / -sum(ls)) if ls and sum(ls) < 0 else 99, mdd)}

    def gate(n, win, ex, pf, dd):
        fails = [x for x, ok in (("笔数", n >= 100), ("胜率", win >= 0.5), ("超额", ex >= 0.008), ("PF", pf >= 1.3), ("回撤", dd >= -0.10)) if not ok]
        return "通过" if not fails else "未过:" + "/".join(fails)

    # 1b. 事件策略：样本内选（类型 × 持有 5/10 × 是否排除 T 日已涨>5%）
    ev_variants = []
    for tp in types:
        for hold in (5, 10):
            for skip_moved in (False, True):
                ev_variants.append((tp, hold, skip_moved))
    def ev_trades(tp, hold, skip_moved, half):
        out = []
        for e in events:
            if e["type"] != tp or e["half"] != half or e["limit_open"]:
                continue
            if skip_moved and e["moved"] > 5:
                continue
            px = k[e["code"]][e["E"]][0]
            xd, xp, why = run_trade(e["code"], e["E"], px, hold)
            out.append((e["E"], e["code"], px, xd, xp, why, e))
        return out
    ev_is = []
    for v in ev_variants:
        trs = ev_trades(*v, "IS")
        s = stats(trs, f"{v[0]}|h{v[1]}|{'排除已涨' if v[2] else '全部'}"); s["v"] = v; ev_is.append(s)
    cand = [s for s in ev_is if s["trades"] >= 30]
    best_ev = sorted(cand, key=lambda s: (s["ex_ew%"], s["PF"]), reverse=True)[:3]
    ev_out = []
    for s in best_ev:
        v = s["v"]
        free = stats(ev_trades(*v, "OOS"), s["variant"] + "·样本外·不限容量")
        port = stats(portfolio(ev_trades(*v, "OOS")), s["variant"] + "·样本外·组合5只")
        port_is = stats(portfolio(ev_trades(*v, "IS")), s["variant"] + "·样本内·组合5只")
        ev_out += [dict(s, variant=s["variant"] + "·样本内·不限容量"), port_is, free, port]
    for s in ev_out:
        s.pop("v", None)

    # ───────── 2. 突破入场 ─────────
    sigs = json.load(open(os.path.join(OUT, "signals_cache.json"), encoding="utf-8"))
    def pick5(s):
        cnt = collections.Counter(); out = []
        for r in s["ranked"]:
            sec = imap.get(r["code"]) or ""
            if sec and cnt[sec] >= 2:
                continue
            cnt[sec] += 1; out.append(r)
            if len(out) >= 5:
                break
        return out
    def first_after(d):
        return next((x for x in cal if x > d), None)
    def bo_trades(N, hold, half, mode):
        out = []
        for s in sigs:
            T = s["snapshot_date"]
            if (T < SPLIT) != (half == "IS"):
                continue
            E0 = first_after(max(T, s["run_date"]))
            if not E0 or T not in idx:
                continue
            for r in pick5(s):
                tb = k[r["code"]].get(T)
                if not tb:
                    continue
                hT, cT = tb[1], tb[3]
                i0 = idx[E0]
                fill = None
                for d in cal[i0:i0 + (N if mode == "breakout" else 1)]:
                    b = k[r["code"]].get(d)
                    if not b:
                        continue
                    o, h, l, c, chg, _ = b
                    prev = c / (1 + chg / 100) if chg not in (None, -100) else o
                    up = prev * (1 + limit_pct(r["code"], r["name"]) / 100)
                    if mode == "next_open":
                        if o < up * 0.995:
                            fill = (d, o)
                        break
                    if d == E0 and o > cT * 1.05:
                        break
                    trig = hT + TICK
                    if h >= trig:
                        px = max(o, trig)
                        if px >= up * 0.995:
                            break
                        fill = (d, px); break
                if fill:
                    xd, xp, why = run_trade(r["code"], fill[0], fill[1], hold, name=r["name"])
                    out.append((fill[0], r["code"], fill[1], xd, xp, why, r))
        return out
    bo_rows = []
    bo_grid = [(N, hold) for N in (1, 2, 3) for hold in (5, 10)]
    bo_is = []
    for N, hold in bo_grid:
        st = stats(bo_trades(N, hold, "IS", "breakout"), f"突破N{N}|h{hold}"); st["v"] = (N, hold); bo_is.append(st)
    bbest = sorted([s for s in bo_is if s["trades"] >= 30], key=lambda s: (s["ex_ew%"], s["PF"]), reverse=True)[0]
    N, hold = bbest["v"]
    for s in bo_is:
        s2 = dict(s); s2.pop("v"); s2["variant"] += "·样本内·不限容量"; bo_rows.append(s2)
    bo_rows.append(stats(bo_trades(N, hold, "OOS", "breakout"), f"选定 突破N{N}|h{hold}·样本外·不限容量"))
    bo_rows.append(stats(portfolio(bo_trades(N, hold, "IS", "breakout")), f"选定 突破N{N}|h{hold}·样本内·组合5只"))
    bo_rows.append(stats(portfolio(bo_trades(N, hold, "OOS", "breakout")), f"选定 突破N{N}|h{hold}·样本外·组合5只"))
    for h_ in (5, 10):
        bo_rows.append(stats(bo_trades(1, h_, "IS", "next_open"), f"对照 次日开盘|h{h_}·样本内·不限容量"))
        bo_rows.append(stats(bo_trades(1, h_, "OOS", "next_open"), f"对照 次日开盘|h{h_}·样本外·不限容量"))
    # 突破 × 事件类型（全期，仅描述）
    bo_ev = []
    for tp in types:
        trs = []
        for e in events:
            if e["type"] != tp:
                continue
            i0 = idx[e["E"]]
            pd_ = cal[i0 - 1] if i0 > 0 else None
            tb = k[e["code"]].get(pd_) if pd_ else None
            if not tb:
                continue
            for d in cal[i0:i0 + N]:
                b = k[e["code"]].get(d)
                if not b:
                    continue
                o, h, l, c, chg, _ = b
                prev = c / (1 + chg / 100) if chg not in (None, -100) else o
                up = prev * (1 + limit_pct(e["code"]) / 100)
                if d == e["E"] and o > tb[3] * 1.05:
                    break
                if h >= tb[1] + TICK:
                    px = max(o, tb[1] + TICK)
                    if px < up * 0.995:
                        xd, xp, why = run_trade(e["code"], d, px, hold)
                        trs.append((d, e["code"], px, xd, xp, why, e))
                    break
        for half in ("IS", "OOS"):
            bo_ev.append(stats([t for t in trs if (t[0] < SPLIT) == (half == "IS")], f"{tp}+突破·{'样本内' if half=='IS' else '样本外'}"))

    # ───────── 3. 行业信号 ─────────
    sec_daily = collections.defaultdict(lambda: collections.defaultdict(float))
    for n in linked:
        if n["score"] is None or not n["run_date"]:
            continue
        sec = imap.get(n["code"])
        if not sec:
            continue
        sign = -1 if n["sent"] in ("利空", "negative", "bearish") else 1
        if n["score"] >= 6.5:
            sec_daily[n["snap"] or n["run_date"]][sec] += sign * (n["score"] - 5)
    days_sorted = sorted(sec_daily)
    caps = {}
    def leaders(T, sec, n_):
        if T not in caps:
            caps[T] = {}
            for code, mc, to in con.execute("select code, mkt_cap, turnover from stock_snapshots where date=?", [T]):
                s_ = imap.get(code)
                if s_ and mc:
                    caps[T].setdefault(s_, []).append((mc, code))
        return [c for _, c in sorted(caps[T].get(sec, []), reverse=True)[:n_]]
    def sector_trades(K, NL, H, metric, half):
        out = []
        hist = collections.defaultdict(list)
        for T in days_sorted:
            sc = sec_daily[T]
            for s_ in set(list(sc) + list(hist)):
                hist[s_].append(sc.get(s_, 0.0))
            if (T < SPLIT) != (half == "IS"):
                continue
            if metric == "level":
                rank = sorted(sc.items(), key=lambda x: -x[1])
            else:
                rank = sorted(((s_, sc.get(s_, 0) - statistics.mean(hist[s_][-21:-1] or [0])) for s_ in sc), key=lambda x: -x[1])
            rank = [r for r in rank if r[1] > 0][:K]
            E = first_after(T)
            if not E:
                continue
            i = idx[E]
            if i + H - 1 >= len(cal):
                continue
            X = cal[i + H - 1]
            for s_, _ in rank:
                for code in leaders(T, s_, NL):
                    b = k[code].get(E); xb = k[code].get(X)
                    if not b or not xb:
                        continue
                    o, h, l, c, chg, _ = b
                    prev = c / (1 + chg / 100) if chg not in (None, -100) else o
                    if o >= prev * (1 + limit_pct(code) / 100) * 0.995:
                        continue
                    out.append((E, code, o, X, xb[3], "max_hold", s_))
        return out
    sec_grid = [(K, NL, H, m) for K in (1, 2, 3) for NL in (3, 5) for H in (3, 5, 10) for m in ("level", "delta")]
    sec_is = []
    for v in sec_grid:
        st = stats(sector_trades(*v, "IS"), f"行业top{v[0]}|龙头{v[1]}|h{v[2]}|{v[3]}"); st["v"] = v; sec_is.append(st)
    sbest = sorted([s for s in sec_is if s["trades"] >= 30], key=lambda s: (s["ex_ew%"], s["PF"]), reverse=True)[:3]
    sec_rows = []
    for s in sbest:
        v = s.pop("v")
        sec_rows.append(dict(s, variant=s["variant"] + "·样本内"))
        sec_rows.append(stats(sector_trades(*v, "OOS"), s["variant"] + "·样本外"))
    sec_is_pos = sum(1 for s in sec_is if s["trades"] >= 30 and s["ex_ew%"] > 0)

    summary = {
        "news_dedup": len(news), "linked": len(linked), "events": len(events), "timing": dict(timing_ct),
        "event_type_counts": dict(collections.Counter(e["type"] for e in events)),
        "event_study_cells": cells, "consistent": consistent,
        "event_strategy_variants": len(ev_variants), "event_strategy": ev_out,
        "breakout_variants": len(bo_grid), "breakout": bo_rows, "breakout_by_type": bo_ev,
        "sector_variants": len(sec_grid), "sector_is_positive": sec_is_pos, "sector": sec_rows,
        "event_study": es_rows,
    }
    json.dump(summary, open(os.path.join(OUT, "research_summary.json"), "w", encoding="utf-8"), ensure_ascii=False, default=str)
    print(json.dumps({k_: v for k_, v in summary.items() if k_ != "event_study"}, ensure_ascii=False, default=str, indent=1))


def write(path, rows):
    if not rows:
        return
    keys = list(rows[0].keys())
    for r in rows:
        for k_ in r:
            if k_ not in keys:
                keys.append(k_)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=keys); w.writeheader(); w.writerows(rows)


if __name__ == "__main__":
    main()
