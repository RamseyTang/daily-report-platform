"""精简的手动 AI 打分通道（manual_ai.lean_scoring = "on"，默认开）。

- 只把预筛后的新闻放入 pipeline_scoring 任务（基础上限 news.prefilter_max_items=300；重大事件超出时
  自动放宽到 news.prefilter_hard_cap=500，见 news_prefilter）；
  被预筛掉的新闻以 2 分规则低分写入阶段缓存 prefilter_dropped，应用结果时一并入库。
- 输入只含紧凑字段：i(序号) t(标题) c(正文前 200 字) s(来源) p(时间) k(预筛命中的事件类别)。
- 输出可用紧凑格式，只列出值得关注的新闻，其余用 default_score 统一兜底：
    {"default_score": 3, "items": [{"i": 0, "s": 8.5, "sec": "半导体", "snt": "利好", "b": "一句话"}]}
  也兼容旧格式（完整 items，含 index/score/...）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

COMPACT_KEYS = {
    "i": "index", "s": "score", "sec": "sector", "snt": "sentiment", "b": "brief",
    "op": "operation", "r": "risk", "md": "market_direction", "cl": "core_logic",
    "ch": "supply_chain", "up": "supply_chain_codes",
    "bsec": "beneficiary_sectors", "secs": "beneficiary_sectors",
}
CONTENT_CHARS = 200
MAX_DEFAULT_SCORE = 4.0          # p6：未列出条目的兜底分上限（只允许压低，不允许抬高）
REQUIRED_COVERAGE = 0.0          # 用户 10-31 调整：不要求全部逐条；只有 must-score 条目必须显式打分
MUST_SCORE_EXTRA_RE = re.compile(r"重大资产重组|并购重组|停牌|暴雷|\*ST|制裁|召回|爆炸|安全事故")
_OLD_REQUIRED_COVERAGE_NOTE = 1.0          # p6：预筛保留条目必须 100% 显式打分（含理由与情绪），否则拒绝提交（--force 除外）
CLUMP_SHARE = 0.5                # p6：同一分值占显式条目 >50%（且 >=30 条）视为扎堆
BOILERPLATE_MIN = 3              # p6：同一理由文本出现 >=3 次视为模板化

RUBRIC = {
    "dimensions": [
        {"key": "impact", "name": "市场影响面", "weight": 0.30, "desc": "对个股/板块盈利或估值的影响幅度与范围"},
        {"key": "certainty", "name": "信号确定性", "weight": 0.25, "desc": "事实是否已发生/官方确认；传闻、预期、评论降分"},
        {"key": "timeliness", "name": "时效性", "weight": 0.20, "desc": "是否首次披露、距发布时间、是否已被价格反映"},
        {"key": "actionability", "name": "可操作性", "weight": 0.15, "desc": "能否落到具体 A 股标的并在短线内交易"},
        {"key": "scarcity", "name": "信息稀缺性", "weight": 0.10, "desc": "是否独家/少见；重复转载、例行公告降分"},
    ],
    "formula": "s = 10 × Σ(维度得分0-1 × 权重)；≥8 高价值，6.5-8 中价值，<6.5 低价值",
    "sentiment": "snt 必填：利好/利空/中性/风险。利空与风险会触发一票否决/离场；亏损、由盈转亏、减持、冻结、问询、立案、重整、退市风险等须标 利空 或 风险",
    "reason": "b 必填：一句具体理由（写出受影响公司/板块与原因），禁止套话或复制标题",
}

LEAN_SCHEMA = {
    "rubric": RUBRIC,
    "format": {"default_score": f"0-{MAX_DEFAULT_SCORE:g}，未列出的例行新闻统一按此分、情绪=中性；must_score 列出的序号必须逐条打分",
               "items": [{"i": "新闻序号(int)", "s": "分数 0-10", "sec": "板块(可选)", "snt": "利好/利空/中性(可选)",
                          "b": "一句话摘要(可选)", "op": "操作建议(可选)", "r": "风险(可选)",
                          "bsec": "受益板块列表，如 [\"券商\",\"非银金融\"] (可选，政策类建议填写)",
                          "ch": "供应链节点 chain/node，如 ai_compute/hbm (可选)", "up": "受益卡点股票代码列表，如 [\"688347\"] (可选)"}]},
    "rules": [
        "must_score 中的序号（命中重要/利空关键词、政策类 must_keep，或涉及持仓/自选/待买池股票）必须逐条列出，且 s、snt、b 必填；缺一条提交即被拒绝；不可用 default_score 静默兜底",
        "其余例行新闻可不列，由 default_score（≤4、中性）统一兜底；凡列出的条目同样须有 snt 和具体 b",
        "snt 只能是 利好/利空/中性/风险；b 写具体理由，不得用同一句套话批量填写",
        "每个 i 最多出现一次，范围 0..count-1",
        "分数含义：≥8 高价值（直接影响个股/板块且可交易），6.5-8 中价值，<6.5 低价值",
        "最好在 b/sec 中写出受益公司名或板块，便于候选股匹配",
        "ch/up 可选：判断新闻冲击的产业链节点和真正的瓶颈（卡点）供应商；不填则按 data/supply_chain/chains.yaml 自动传导",
    ],
    "example": {"default_score": 3, "items": [
        {"i": 0, "s": 8.5, "sec": "半导体", "snt": "利好", "b": "某公司获大额订单，受益标的XX"},
        {"i": 7, "s": 6.8, "sec": "银行", "snt": "利好", "b": "降准预期升温"},
    ]},
}


def lean_enabled(db) -> bool:
    try:
        from app.services.config_service import get_config
        value = get_config(db, "manual_ai.lean_scoring")
    except Exception:
        value = None
    return str(value if value is not None else "on").strip().lower() not in ("off", "false", "0")


def build_lean_scoring_input(run_id: int, news: List[Dict], *, scoring_config: Optional[dict] = None,
                             prefilter_stats: Optional[dict] = None) -> dict:
    rows = []
    for idx, item in enumerate(news or []):
        rows.append({
            "i": idx,
            "t": str(item.get("title") or "")[:120],
            "c": str(item.get("content") or item.get("brief") or "")[:CONTENT_CHARS],
            "s": str(item.get("source") or "")[:20],
            "p": str(item.get("pub_time") or "")[:16],
            "k": ",".join((item.get("_prefilter") or {}).get("hits") or [])[:40],
        })
    return {
        "run_id": run_id,
        "task_type": "pipeline_scoring",
        "lean": True,
        "count": len(rows),
        "prefilter": prefilter_stats or {},
        "scoring_config": scoring_config or {},
        "output_schema": LEAN_SCHEMA,
        "rubric": RUBRIC,
        "news": rows,
    }


def prepare_manual_scoring(db, run_id: int, raw_news: List[Dict], stage_cache) -> Tuple[List[Dict], Optional[dict]]:
    """返回 (送人工打分的新闻, 精简输入)。lean 关闭时返回 (raw_news, None) 走旧逻辑。"""
    if not lean_enabled(db):
        return raw_news, None
    from app.services.news_prefilter import (prefilter_with_stats, dropped_as_scored, load_company_names,
                                             prefilter_limits)
    load_company_names(db)
    max_items, hard_cap = prefilter_limits(db)
    kept, dropped, pstats = prefilter_with_stats(raw_news, max_items=max_items, hard_cap=hard_cap)
    reasons: Dict[str, int] = {}
    for _, why in dropped:
        reasons[why] = reasons.get(why, 0) + 1
    stats = {"raw": len(raw_news), "kept": len(kept), "dropped": len(dropped), "reasons": reasons, **pstats}
    if pstats.get("raised"):
        import logging
        logging.getLogger(__name__).warning(f"[prefilter] {pstats.get('reason')}")
    stage_cache.set("raw_news_before_prefilter_count", len(raw_news))
    if not stage_cache.get("raw_news_full"):
        stage_cache.set("raw_news_full", list(raw_news))      # p6：保留预筛前全集，new-run 可完整重放
    # Post-close dedupe: keep preopen-scored items' scores; do not re-ask the model.
    prescored_reused = []
    try:
        from app.models.analysis import AnalysisRun
        from app.services.manual_ai_preopen import prescored_title_keys, split_prescored
        run = db.get(AnalysisRun, int(run_id)) if run_id else None
        on_date = str(run.run_date) if run and run.run_date else ""
        # Skip when this run itself is preopen
        is_preopen = bool(run and "preopen" in str(run.trigger or ""))
        if on_date and not is_preopen:
            need, reused = split_prescored(kept, prescored_title_keys(db, on_date=on_date))
            if reused:
                prescored_reused = reused
                kept = need
                stats["prescored_reused"] = len(reused)
                import logging
                logging.getLogger(__name__).info(
                    "[prefilter] reused %s preopen-scored items; %s remain for scoring",
                    len(reused), len(kept),
                )
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("[prefilter] prescored dedupe skipped: %s", e)
    stage_cache.set("raw_news", kept)
    stage_cache.set("prefilter_dropped", dropped_as_scored(dropped))
    if prescored_reused:
        # Merge into dropped-as-scored style cache so apply includes them with real scores
        stage_cache.set("prescored_reused", prescored_reused)
        prev = list(stage_cache.get("prefilter_dropped") or [])
        stage_cache.set("prefilter_dropped", prev + prescored_reused)
    stage_cache.set("prefilter_stats", stats)
    try:
        from app.services.config_service import get_scoring_config_dict
        scoring = get_scoring_config_dict(db)
        scoring_config = {k: scoring.get(k) for k in ("high_value_threshold", "mid_value_threshold") if k in scoring}
    except Exception:
        scoring_config = {}
    return kept, build_lean_scoring_input(run_id, kept, scoring_config=scoring_config, prefilter_stats=stats)


def expand_lean_output(output: Any, sources: List[Dict]) -> Any:
    """把紧凑输出展开为完整覆盖的 items；旧格式原样返回。不合法时抛 ValueError。"""
    if isinstance(output, str):
        output = json.loads(output)
    if not isinstance(output, dict):
        return output
    items = output.get("items")
    default = output.get("default_score")
    if not isinstance(items, list):
        raise ValueError("输出必须包含 items 数组")
    if default is None and not any(isinstance(r, dict) and "i" in r for r in items):
        _normalize_sentiments(items, key="sentiment")
        return output  # 旧完整格式：交给原有校验（情绪已规范化）
    expanded, seen = [], set()
    for row in items:
        if not isinstance(row, dict):
            raise ValueError("items 中每项必须是对象")
        full = {COMPACT_KEYS.get(k, k): v for k, v in row.items()}
        idx = full.get("index")
        if type(idx) is not int or not 0 <= idx < len(sources):
            raise ValueError(f"非法序号 i={idx!r}（范围 0..{len(sources) - 1}）")
        if idx in seen:
            raise ValueError(f"序号重复 i={idx}")
        score = full.get("score")
        if "scoring_status" not in full and (type(score) not in (int, float) or not 0 <= score <= 10):
            raise ValueError(f"i={idx} 的分数必须是 0..10 的数字")
        if "supply_chain" in full and not isinstance(full["supply_chain"], str):
            raise ValueError(f"i={idx} 的 ch 必须是字符串 chain/node")
        if "supply_chain_codes" in full:
            up = full["supply_chain_codes"]
            if isinstance(up, str):
                up = [up]
            if not isinstance(up, list) or not all(isinstance(c, str) and re.fullmatch(r"\d{6}", c) for c in up):
                raise ValueError(f"i={idx} 的 up 必须是 6 位股票代码列表")
            full["supply_chain_codes"] = up
        seen.add(idx)
        expanded.append(full)
    _normalize_sentiments(expanded, key="sentiment")
    if default is not None:
        if type(default) not in (int, float) or not 0 <= default <= 10:
            raise ValueError("default_score 必须是 0..10 的数字")
        if default > MAX_DEFAULT_SCORE:
            raise ValueError(f"default_score 不得高于 {MAX_DEFAULT_SCORE:g}（兜底分只能压低，不能把未逐条审阅的新闻抬为中/高价值）")
        for idx, src in enumerate(sources):
            if idx not in seen:
                expanded.append({"index": idx, "score": float(default),
                                 "brief": str(src.get("title") or "")[:40], "sentiment": "中性",
                                 "rule": "manual_default_score"})
    elif len(seen) != len(sources):
        raise ValueError(f"未提供 default_score 时必须覆盖全部 {len(sources)} 条，目前 {len(seen)} 条")
    out = {k: v for k, v in output.items() if k not in ("items", "default_score")}
    out["items"] = sorted(expanded, key=lambda r: r["index"])
    return out


def _normalize_sentiments(rows, key: str = "sentiment") -> None:
    """情绪规范化（共享 app.services.sentiment）：已知别名转规范值并保留原值，未知值直接拒绝。"""
    from app.services.sentiment import normalize
    for r in rows or []:
        if not isinstance(r, dict) or r.get(key) in (None, ""):
            continue
        raw = r[key]
        try:
            canon = normalize(raw, strict=True)
        except ValueError as e:
            raise ValueError(f"i={r.get('index', r.get('i'))} {e}") from None
        if canon != raw:
            r["sentiment_raw"] = raw
        r[key] = canon


def _norm_reason(text) -> str:
    return re.sub(r"[\s\W_0-9]+", "", str(text or ""))


def load_focus_stocks(db) -> List[Tuple[str, str]]:
    """持仓（未平仓）、自选（未归档）、待买池（未归档）股票 [(code, name)]。读取失败返回空表。"""
    from sqlalchemy import text
    out = set()
    sqls = [
        "select code, name from positions where coalesce(status,'') not in ('closed','archived','deleted')",
        "select code, name from watchlist where coalesce(status,'') not in ('closed','archived','removed','deleted','expired')",
        "select code, name from live_trigger_candidates where coalesce(status,'') not in ('archived','cancelled','expired','invalid','deleted')",
    ]
    for q in sqls:
        try:
            for code, name in db.execute(text(q)).fetchall():
                out.add((str(code or "").strip(), str(name or "").strip()))
        except Exception:
            continue
    return sorted(out)


def _policy_class_reason(src: Dict) -> Optional[str]:
    """Policy-class must_keep: prefilter hits contain 'policy', or lean k field does."""
    pref = src.get("_prefilter") if isinstance(src.get("_prefilter"), dict) else {}
    hits = pref.get("hits") or []
    if isinstance(hits, str):
        hits = [hits]
    k = str(src.get("k") or "")
    joined = ",".join(str(h) for h in hits) + "," + k
    if "policy" in joined.split(",") or any(str(h) == "policy" or str(h).startswith("policy") for h in hits) or re.search(r"(^|,)policy(,|$)", k):
        return "政策must_keep"
    # lean dump rows use k like "policy" or "policy,macro_shock"
    if "policy" in k:
        return "政策must_keep"
    return None


def must_score_indices(sources: List[Dict], focus: Optional[List[Tuple[str, str]]] = None) -> Dict[int, str]:
    """必须显式打分的条目 {index: 原因}：重要/利空关键词、政策类 must_keep、持仓/自选/待买池。

    这些条目绝不能静默落到 default_score（≤4/中性）；缺一条则 check 失败、submit 拒绝。
    """
    from app.services.news_prefilter import RESCUE_RE
    keys = []
    for code, name in focus or []:
        if code and re.fullmatch(r"\d{6}", code):
            keys.append(code)
        n = re.sub(r"^\*?ST", "", name or "")
        if len(n) >= 2:
            keys.append(n)
    out = {}
    for i, src in enumerate(sources or []):
        # lean rows use t; full raw_news uses title
        t = str(src.get("title") or src.get("t") or "")
        m = RESCUE_RE.search(t) or MUST_SCORE_EXTRA_RE.search(t)
        if m:
            out[i] = "关键词:" + m.group(0)
            continue
        hit = next((k for k in keys if k in t), None)
        if hit:
            out[i] = "关注股:" + hit
            continue
        pol = _policy_class_reason(src)
        if pol:
            out[i] = pol
    return out


def audit_scoring(output: Any, sources: List[Dict], focus: Optional[List[Tuple[str, str]]] = None) -> Dict:
    """p6 严格校验：真实覆盖率（显式打分条目/总数）、空理由、缺情绪、模板化理由、分数扎堆。
    返回 {"ok": bool, "problems": [...], "warnings": [...], 统计...}。不修改 output。"""
    import collections
    if isinstance(output, str):
        output = json.loads(output)
    total = len(sources or [])
    items = output.get("items") if isinstance(output, dict) else output
    items = [r for r in (items or []) if isinstance(r, dict)]
    rows = []
    for r in items:
        full = {COMPACT_KEYS.get(k, k): v for k, v in r.items()}
        if full.get("rule") == "manual_default_score":
            continue
        rows.append(full)
    idxs = {r.get("index") for r in rows if type(r.get("index")) is int}
    missing = [i for i in range(total) if i not in idxs]
    empty_reason = [r.get("index") for r in rows if not str(r.get("brief") or r.get("core_logic") or "").strip()]
    no_sent = [r.get("index") for r in rows if not str(r.get("sentiment") or "").strip()]
    reasons = collections.Counter(_norm_reason(r.get("brief") or r.get("core_logic")) for r in rows)
    boiler = {k: v for k, v in reasons.items() if k and v >= BOILERPLATE_MIN}
    title_copy = 0
    for r in rows:
        i = r.get("index")
        if type(i) is int and 0 <= i < total:
            t = _norm_reason(sources[i].get("title"))
            b = _norm_reason(r.get("brief"))
            if b and t and (b == t or (len(b) >= 10 and b in t)):
                title_copy += 1
    scores = [r.get("score") for r in rows if isinstance(r.get("score"), (int, float))]
    sc = collections.Counter(round(float(x), 1) for x in scores)
    top_score, top_n = (sc.most_common(1)[0] if sc else (None, 0))
    clump = bool(len(scores) >= 30 and top_n / len(scores) > CLUMP_SHARE)
    coverage = (len(idxs & set(range(total))) / total) if total else 1.0
    must = must_score_indices(sources, focus)
    must_missing = [i for i in sorted(must) if i not in idxs]
    problems, warnings = [], []
    if must_missing:
        problems.append(f"必须逐条打分的 {len(must_missing)}/{len(must)} 条未列出（重要/利空关键词、政策must_keep或关注股；禁止 default_score 静默兜底）："
                        + "，".join(f"{i}({must[i]})" for i in must_missing[:15]) + ("…" if len(must_missing) > 15 else ""))
    # If expand already stamped manual_default_score onto a must index, fail closed.
    defaulted_must = []
    for r in items:
        full = {COMPACT_KEYS.get(k, k): v for k, v in r.items()} if isinstance(r, dict) else {}
        if full.get("rule") == "manual_default_score" and type(full.get("index")) is int and full["index"] in must:
            defaulted_must.append(full["index"])
    if defaulted_must:
        problems.append(f"must_score 条目被 default_score 静默兜底：{defaulted_must[:20]}")
    if output.get("default_score") is not None if isinstance(output, dict) else False:
        try:
            if float(output["default_score"]) > MAX_DEFAULT_SCORE:
                problems.append(f"default_score {output['default_score']} 高于上限 {MAX_DEFAULT_SCORE:g}")
        except (TypeError, ValueError):
            problems.append("default_score 不是数字")
    elif missing:
        problems.append(f"未提供 default_score，且有 {len(missing)} 条未列出")
    if empty_reason:
        problems.append(f"{len(empty_reason)} 条缺理由 b：{empty_reason[:20]}")
    if no_sent:
        problems.append(f"{len(no_sent)} 条缺情绪 snt：{no_sent[:20]}")
    if boiler:
        top = sorted(boiler.items(), key=lambda kv: -kv[1])[:3]
        problems.append(f"模板化理由 {sum(boiler.values())} 条（同一理由重复≥{BOILERPLATE_MIN} 次）：" +
                        "；".join(f"{k[:20]}×{v}" for k, v in top))
    if clump:
        problems.append(f"分数扎堆：{top_score} 分占显式条目 {top_n}/{len(scores)}")
    if title_copy and rows and title_copy / len(rows) > 0.3:
        warnings.append(f"{title_copy}/{len(rows)} 条理由只是复制标题")
    sent = collections.Counter(str(r.get("sentiment") or "") for r in rows)
    return {"ok": not problems, "problems": problems, "warnings": warnings, "total": total,
            "explicit": len(idxs), "coverage": round(coverage, 4), "missing": missing,
            "must": len(must), "must_missing": must_missing, "defaulted": len(missing),
            "empty_reason": len(empty_reason), "missing_sentiment": len(no_sent),
            "boilerplate": sum(boiler.values()), "title_copy": title_copy,
            "score_hist": dict(sorted((str(k), v) for k, v in sc.items())), "sentiment_hist": dict(sent),
            "high": sum(1 for x in scores if x >= 8), "mid": sum(1 for x in scores if 6.5 <= x < 8)}
