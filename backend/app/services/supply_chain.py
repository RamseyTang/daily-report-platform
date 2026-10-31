"""供应链卡点地图 + 新闻沿产业链传导（Serenity 式）。纯函数，不联网、不调 LLM。

地图：backend/data/supply_chain/chains.yaml（版本化；layer 0=最下游，越大越上游；choke 0-5）。
传导：新闻命中 个股名/代码 -> 所在节点；或命中 节点关键词 -> 该节点；或只命中 链关键词 -> 视作下游需求事件（layer 0 起点）。
  direct（被点名的公司）1.0；peer（同节点其他公司）0.5；
  upstream：卡点节点（choke>=3）0.7、非卡点 0.35，每多隔一层 ×0.8；downstream 0.4，每多隔一层 ×0.8。
  人工标注（'ch' 链/节点，'up' 受益代码）优先：up 列出的代码记 manual 0.8。
利空同样传导（例：客户砍单 -> 上游供应商；出口管制 -> 下游用户），由调用方按情绪决定用途（否决/离场）。
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import Dict, Iterable, List, Optional

MAP_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "data", "supply_chain", "chains.yaml")
W_DIRECT, W_PEER, W_UP_CHOKE, W_UP, W_DOWN, W_MANUAL, DECAY = 1.0, 0.5, 0.7, 0.35, 0.4, 0.8, 0.8
CHOKE_MIN = 3


def _parse_stock(s: str):
    code, _, name = str(s).strip().partition(" ")
    return code.strip(), name.strip()


@lru_cache(maxsize=4)
def load_map(path: str = MAP_PATH, exclude: tuple = ()) -> Dict:
    import yaml
    with open(path, encoding="utf-8-sig") as fh:
        raw = yaml.safe_load(fh)
    chains = {}
    excl = set(exclude)
    for cid, ch in (raw.get("chains") or {}).items():
        nodes = []
        for n in ch.get("nodes") or []:
            stocks = [_parse_stock(s) for s in n.get("stocks") or []]
            nodes.append({**n, "chain": cid, "stocks": [(c, nm) for c, nm in stocks if c and c not in excl],
                          "keywords": list(n.get("keywords") or [])})
        chains[cid] = {"id": cid, "name": ch.get("name", cid), "keywords": list(ch.get("keywords") or []), "nodes": nodes}
    return {"version": raw.get("version"), "chains": chains}


def stock_index(m: Dict) -> Dict[str, List[Dict]]:
    idx: Dict[str, List[Dict]] = {}
    for ch in m["chains"].values():
        for n in ch["nodes"]:
            for code, _ in n["stocks"]:
                idx.setdefault(code, []).append(n)
    return idx


def _add(out: Dict, code: str, name: str, w: float, rel: str, node: Dict, origin: str):
    cur = out.get(code)
    if cur is None or w > cur["weight"]:
        out[code] = {"code": code, "name": name, "weight": round(w, 3), "relation": rel, "chain": node["chain"],
                     "node": node["id"], "node_name": node.get("name", ""), "choke": int(node.get("choke") or 0),
                     "origin": origin}


def propagate_from_node(m: Dict, node: Dict, out: Dict, *, direct_codes: Iterable[str] = (), origin: str = ""):
    direct_codes = set(direct_codes)
    ch = m["chains"][node["chain"]]
    for code, name in node["stocks"]:
        if code in direct_codes:
            _add(out, code, name, W_DIRECT, "direct", node, origin)
        else:
            _add(out, code, name, W_PEER, "peer", node, origin)
    L = int(node.get("layer") or 0)
    for other in ch["nodes"]:
        if other is node:
            continue
        d = int(other.get("layer") or 0) - L
        if d > 0:
            base = W_UP_CHOKE if int(other.get("choke") or 0) >= CHOKE_MIN else W_UP
            rel = "upstream_chokepoint" if base == W_UP_CHOKE else "upstream"
            w = base * DECAY ** (d - 1)
        elif d < 0:
            w, rel = W_DOWN * DECAY ** (-d - 1), "downstream"
        else:
            continue                     # 同层其他节点：不同环节，不传导
        for code, name in other["stocks"]:
            _add(out, code, name, w, rel, other, origin)


def propagate(text: str, m: Optional[Dict] = None, *, chain_tag: str = "", up_codes: Iterable[str] = (),
              name_to_code: Optional[Dict[str, str]] = None) -> Dict[str, Dict]:
    """返回 {code: {weight, relation, chain, node, choke, ...}}。text 为标题+摘要。"""
    m = m or load_map()
    idx = stock_index(m)
    text = text or ""
    out: Dict[str, Dict] = {}
    names = {nm: c for c, nodes in idx.items() for n in nodes for cc, nm in n["stocks"] if cc == c}
    if name_to_code:
        names.update({k: v for k, v in name_to_code.items() if v in idx})
    direct = {c for c in re.findall(r"(?<!\d)([036]\d{5})(?!\d)", text) if c in idx}
    direct |= {c for nm, c in names.items() if len(nm) >= 2 and nm in text}
    # 1) 人工标注
    for c in up_codes or ():
        c = str(c).strip()
        for n in idx.get(c, []):
            nm = next((x for cc, x in n["stocks"] if cc == c), "")
            _add(out, c, nm, W_MANUAL, "manual", n, "manual_up")
    tag_chain, _, tag_node = str(chain_tag or "").partition("/")
    if tag_chain in m["chains"]:
        ch = m["chains"][tag_chain]
        nodes = [n for n in ch["nodes"] if n["id"] == tag_node] or [min(ch["nodes"], key=lambda n: n["layer"])]
        for n in nodes:
            propagate_from_node(m, n, out, direct_codes=direct, origin="manual_ch")
    # 2) 点名个股
    for c in direct:
        for n in idx[c]:
            propagate_from_node(m, n, out, direct_codes=direct, origin="direct")
    if out:
        return out
    # 3) 节点关键词 / 链关键词（未点名任何地图内公司时）
    for ch in m["chains"].values():
        hit_nodes = [n for n in ch["nodes"] if any(k and k in text for k in n["keywords"])]
        if hit_nodes:
            for n in hit_nodes:
                propagate_from_node(m, n, out, origin="node_keyword")
        elif any(k and k in text for k in ch["keywords"]):
            low = min(ch["nodes"], key=lambda n: n["layer"])
            propagate_from_node(m, low, out, origin="chain_keyword")
    return out


def news_links(news: Iterable[Dict], m: Optional[Dict] = None, min_score: float = 6.5) -> Dict[str, Dict[str, Dict]]:
    """对一批已打分新闻做传导，返回 {"pos": {code: link}, "neg": {code: link}}（取最大权重；link 含 score）。"""
    m = m or load_map()
    res: Dict[str, Dict[str, Dict]] = {"pos": {}, "neg": {}}
    for n in news or []:
        if not isinstance(n, dict):
            continue
        try:
            score = float(n.get("score"))
        except (TypeError, ValueError):
            continue
        if score < min_score:
            continue
        from app.services.sentiment import is_positive, is_veto
        snt = n.get("sentiment")
        side = "pos" if is_positive(snt) else "neg" if is_veto(snt) else ""
        if not side:
            continue
        links = propagate(f"{n.get('title') or ''} {n.get('brief') or ''}", m,
                          chain_tag=str(n.get("supply_chain") or ""), up_codes=n.get("supply_chain_codes") or ())
        for c, l in links.items():
            cur = res[side].get(c)
            val = l["weight"] * score
            if cur is None or val > cur["weight"] * cur["score"]:
                res[side][c] = {**l, "score": score, "title": str(n.get("title") or "")[:60]}
    return res


def rank_bonus(link: Dict, boost: bool = True) -> float:
    """候选排序分：新闻分 × 传导权重，卡点节点额外 +0.3×choke（boost 开启时）。"""
    s = float(link.get("score") or 0) * float(link.get("weight") or 0)
    if boost and link.get("relation") in ("upstream_chokepoint", "manual", "peer", "direct"):
        s += 0.3 * int(link.get("choke") or 0)
    return round(s, 3)


def augment_candidates(details: List[Dict], analyzed_news: Iterable[Dict], snapshot: Dict, *,
                       boost: bool = True, min_weight: float = 0.5, min_score: float = 6.5,
                       m: Optional[Dict] = None):
    """把供应链传导出的利好标的加入候选（仍需通过回撤/趋势/MACD/防追高/利空否决闸门），返回 (details, neg_codes, stats)。

    已在候选中的标的只附加 supply_chain 信息并按 rank_bonus 取较大分；利空传导（权重≥min_weight）返回为否决集合。
    """
    links = news_links(analyzed_news, m, min_score=min_score)
    out = list(details or [])
    have = {str(d.get("code")): d for d in out}
    added = 0
    for code, l in links["pos"].items():
        if l["weight"] < min_weight:
            continue
        bonus = rank_bonus(l, boost)
        if code in have:
            d = have[code]
            d.setdefault("supply_chain", l)
            if d.get("event_bucket") == "market_factor":
                d["event_bucket"] = "supply_chain"
            d["score"] = max(float(d.get("score") or 0), bonus)
            continue
        info = (snapshot or {}).get(code)
        if not info:
            continue
        info = dict(info)
        info.setdefault("name", l.get("name", ""))
        out.append({"code": code, "info": info, "score": bonus, "event_bucket": "supply_chain",
                    "sector": l.get("chain", ""), "forced": False, "supply_chain": l,
                    "reasons": [f"供应链{l['relation']}:{l.get('origin','')}→{l.get('node','')}"],
                    "valuation_flags": []})
        added += 1
    neg = {c for c, l in links["neg"].items() if l["weight"] >= min_weight}
    return out, neg, {"added": added, "pos_links": len(links["pos"]), "neg_links": len(neg)}
