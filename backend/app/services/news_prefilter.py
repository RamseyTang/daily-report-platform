"""打分前的规则预筛（召回优先）。

处理顺序：
1. 去重：标题去掉【公告】【研报】等前缀后完全相同视为重复；同一主体（公司名/代码）内字符二元组
   Jaccard ≥ 0.6、无主体新闻之间 ≥ 0.7 视为近似重复。保留信息更全（更长）的一条。
2. 明确噪声：巨潮例行公告（股东会通知、董事会/监事会决议、法律意见书、制度/章程、核查意见、
   独立董事声明等）、行情播报、直播/抽奖/合集等。
3. 分层：
   - A 必保留（重大事件）：监管处罚/问询/退市风险、并购重组/控制权/停复牌、中标/重大合同、
     回购方案/大股东增减持/解禁/定增、国内政策部门、涨价/供给冲击、获批/临床、
     业绩大幅变动（同比 ≥30% 或扭亏/转亏/预增预减）
   - B 有信息量：点名公司的其他新闻（含一般业绩）、券商研报、国内宏观数据
   - C 其他（海外宏观、泛评论等）
   A 全部保留；A 超过基础上限（默认 300）时上限自动提高到 hard_cap（默认 500），并记录原因；
   A 仍超出时按重要度排序截断。剩余名额依次给 B、C。
未入选的新闻以 2 分入库（rule=prefilter:<原因>），仍可查询。
配置：news.prefilter_max_items（默认 300，<=0 关闭）、news.prefilter_hard_cap（默认 500）。
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

PREFIX_RE = re.compile(r"^\s*【(公告|研报|快讯|独家|重磅|突发)】\s*")
CNINFO_RE = re.compile(r"^\s*【公告】\s*([^()（）:：]{2,12})[（(](\d{6})[)）]\s*[:：]\s*")
ENTITY_RE = re.compile(r"^\s*([\u4e00-\u9fa5A-Za-z*]{2,10}(?:[A-Z]|股份)?)\s*[:：]")
CODE_RE = re.compile(r"(?<![0-9])([036][0-9]{5}|920[0-9]{3}|8[0-9]{5}|4[0-9]{5})(?![0-9])")
YOY_RE = re.compile(r"同比(?:增长|增|上升|大增|下降|降|减少|下滑)\s*([0-9][0-9,]*\.?[0-9]*)\s*%")
FOREIGN_RE = re.compile(r"美国|欧洲|欧洲央行|欧央行|拉加德|美联储|日本央行|英国央行|英国9月央行|埃及央行|乌克兰央行|巴西|欧元区|"
                        r"美国财政部|美股|道指|标普|纳指|德国|法国|日本|英国|韩国|印度|俄罗斯|伊朗|以色列|智利|"
                        r"特朗普|彭博|路透")

ROUTINE_CNINFO = re.compile(
    r"股东(大)?会.{0,6}(通知|决议|材料|会议资料)|董事会.{0,12}决议|监事会.{0,12}决议|法律意见|独立董事|"
    r"章程|制度|管理办法|工作细则|议事规则|核查意见|保荐|鉴证报告|审计报告|内部控制|提名|候选人|"
    r"征集投票权|投资者关系|业绩说明会|募集资金.{0,12}(置换|存放|使用情况|专户)|套期保值|担保|"
    r"会计政策|会计估计|聘任|聘请|选举|换届|辞职|权益分派实施|可行性分析|ESG|社会责任|摘要|英文版|"
    r"更正|补充公告|进展公告(?!.*(重组|收购|资产购买))|理财|闲置")
NOISE_TITLE = re.compile(r"盘前必读|操盘必读|早餐|午评|收评|早盘|龙虎榜|融资融券余额|今日涨停|快讯合集|直播|抽奖|"
                         r"股海导航|日内请重点关注|提醒：|一周.{0,4}(回顾|前瞻)|看点前瞻")
QUOTE_FLASH = re.compile(r"(指数|股指|三大|期货|国债收益率|美元|欧元|日元|黄金|原油).{0,20}(收涨|收跌|低开|高开|涨超|跌超|"
                         r"报\d|日内|拉升|跳水|走低|走高)")

MATERIAL = [
    ("regulatory", 9, re.compile(r"立案|行政处罚|处罚决定|被罚|问询函|监管函|警示函|关注函|纪律处分|退市|风险警示|"
                                 r"终止上市|违规|冻结|留置|被查|重整|破产|清算|监管措施|违约")),
    ("restructure", 9, re.compile(r"重大资产|重组|并购|收购(?!价)|吸收合并|控制权|实际控制人变更|实控人变更|要约|"
                                  r"出售.{0,8}(股权|资产)|购买.{0,6}资产|资产购买|借壳|停牌|复牌")),
    ("macro_shock", 7, re.compile(r"霍尔木兹|油轮|袭击|空袭|制裁|加征|关税|禁令|出口管制|政策性银行|专项债|特别国债|"
                                  r"[0-9]+万亿|降准|降息|LPR|社融|M2|CPI|PPI|PMI")),
    ("investment", 6, re.compile(r"(成立|设立).{0,10}(基金|子公司|合资)|投建|扩产|募资.{0,4}亿")),
    ("order", 8, re.compile(r"中标|重大合同|大额合同|经营合同|签订.{0,12}(合同|协议|订单)|订单.{0,6}(亿元|万元|大增|高增|创新高)|"
                            r"战略合作协议")),
    ("capital", 7, re.compile(r"(拟|提议|计划).{0,10}回购|回购.{0,8}(方案|预案)|回购.{0,6}(亿元|实施完成)|(控股股东|实控人|实际控制人|"
                              r"董事长|大股东|一致行动人|集团|大基金|产业投资基金|股东|董事|高级管理人员|高管|投资).{0,12}(增持|减持)|减持.{0,8}(计划|预披露)|增持.{0,8}计划|"
                              r"解禁|解除限售|限售股.{0,6}上市流通|定增|向特定对象发行.{0,10}(预案|获|通过|注册)|非公开发行|配股")),
    ("policy", 8, re.compile(r"国务院|国常会|发改委|人民银行|证监会|工信部|财政部|商务部|国资委|金融监管总局|住建部|"
                             r"网信办|国家能源局|海关总署|统计局|新闻出版署|[一二三四五六七八]部门|出台|印发|"
                             r"(发布|公布).{0,8}(意见|方案|规划|新规|办法|通知)|条例|征求意见|专项行动|新规")),
    ("price", 7, re.compile(r"涨价|提价|上调.{0,6}价|价格.{0,6}(上涨|暴涨|大涨|狂飙|翻倍|新高)|狂飙|减产|限产|停产|"
                            r"供应(紧张|受限|短缺)|断供|缺货")),
    ("approval", 7, re.compile(r"获批|批准上市|临床|注册证|FDA|NMPA|首例给药|新药|版号|获得.{0,6}认证|量产")),
]
EARN_RE = re.compile(r"净利润|归母|营收|营业收入|业绩|净亏损|亏损")
EARN_FLIP = re.compile(r"扭亏|转亏|由盈转亏|首亏|预增|预减|预亏|大增|暴增|骤降|腰斩|业绩预告|业绩快报")
CNINFO_KEY = re.compile(r"预案|报告书|问询函(?!.{0,6}回复)|立案|处罚|终止上市|退市|风险警示|中标|重大.{0,4}合同|回购(股份)?方案|"
                        r"减持计划|增持计划|增持.{0,4}(结果|完成)|解除限售|上市流通|停牌|复牌|业绩预告|业绩快报|获得.{0,8}(批|证)|"
                        r"临床|重大资产|控制权|吸收合并|收购报告")
# p6 召回兜底：被“低优先级/超上限/例行公告”丢弃、但命中这些重要词的新闻必须送去逐条打分
RESCUE_RE = re.compile(r"亏损|由盈转亏|转亏|首亏|预亏|预减|减持|冻结|问询函|立案|重整|退市|终止上市|风险警示|质押|违约|"
                       r"处罚|被查|留置|破产|诉讼|仲裁|业绩大增|大增|预增|扭亏|(?<!评级)增持|回购|中标|重大合同")
RESCUABLE = ("low_priority_", "over_hard_cap", "routine_announcement")
CNINFO_WEAK = re.compile(r"法律意见|核查意见|律师|独立财务顾问|摘要|英文|修订稿|说明|声明|承诺|专户|注销完成")
_NAMES_RX = None
_NAMES_KEY = None


def set_company_names(names) -> None:
    """注入上市公司简称（来自最新行情快照），用于判断新闻是否点名 A 股公司。"""
    global _NAMES_RX, _NAMES_KEY
    import unicodedata
    clean = set()
    for raw in names or []:
        n = unicodedata.normalize("NFKC", str(raw or "")).replace(" ", "")
        n = re.sub(r"[(（].*?[)）]$|-[A-Z]{1,3}$", "", n)
        n = re.sub(r"^(\*?ST|XD|XR|DR|N|C(?=[\u4e00-\u9fa5]))", "", n)
        if len(n) >= 2:
            clean.add(n)
    clean = sorted(clean, key=len, reverse=True)
    if len(clean) == _NAMES_KEY:
        return
    _NAMES_KEY = len(clean)
    _NAMES_RX = re.compile("|".join(map(re.escape, clean))) if clean else None


def _norm(title: str) -> str:
    return re.sub(r"[\s\W_]+", "", PREFIX_RE.sub("", title or ""), flags=re.UNICODE).lower()


RESEARCH_RE = re.compile(r"^\s*【研报】.{2,10}?对(.{2,10}?)评级")


def _listed(title: str, text: str) -> str:
    m = CNINFO_RE.match(title)
    if m:
        return m.group(1).replace(" ", "")
    m = RESEARCH_RE.match(title)
    if m:
        return m.group(1)
    if _NAMES_RX is not None:
        mm = _NAMES_RX.search(PREFIX_RE.sub("", title))
        if mm:
            return mm.group(0)
    m = CODE_RE.search(text)
    return m.group(1) if m else ""


def _entity(news: Dict) -> str:
    title = str(news.get("title") or "")
    lst = _listed(title, _text(news))
    if lst:
        return lst
    m = ENTITY_RE.match(PREFIX_RE.sub("", title).lstrip("【"))
    return m.group(1) if m else ""


def _bigrams(s: str) -> set:
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def _jac(a: set, b: set) -> float:
    return len(a & b) / max(1, len(a | b))


def _text(news: Dict) -> str:
    return str(news.get("title") or "") + " " + str(news.get("content") or "")[:300]


def _same_figures(a: set, b: set) -> bool:
    return not a or not b or a == b


def _yoy(s: str) -> List[float]:
    out = []
    for x in YOY_RE.findall(s):
        try:
            out.append(float(x.replace(",", "")))
        except ValueError:
            pass
    return out


def classify(news: Dict) -> Tuple[str, float, List[str], str]:
    """返回 (层级 A/B/C/noise, 重要度, 命中类别, 噪声原因)。"""
    title = str(news.get("title") or "")
    source = str(news.get("source") or "")
    text = _text(news)
    is_cninfo = "巨潮" in source or "cninfo" in source.lower()
    listed = _listed(title, text)
    body_title = CNINFO_RE.sub("", title)
    if listed:
        body_title = body_title.replace(listed, "")
    body_title = re.sub(r"\*?ST", "", body_title)
    body = body_title + " " + (str(news.get("content") or "")[:300] if not is_cninfo else "")
    domestic = not FOREIGN_RE.search(title)
    if is_cninfo:
        if CNINFO_WEAK.search(body_title) or (ROUTINE_CNINFO.search(body_title) and not CNINFO_KEY.search(body_title)):
            return "noise", 0.0, [], "routine_announcement"
    hits, weight = [], 0.0
    for name, w, rx in MATERIAL:
        if name == "policy" and not domestic:
            continue
        if rx.search(body):
            hits.append(name)
            weight = max(weight, w)
    if EARN_RE.search(body) and (listed or ENTITY_RE.match(title)):
        yoy = _yoy(title) or _yoy(body)
        big_loss = re.search(r"亏损?\s*[0-9.]+\s*亿", body_title)
        if EARN_FLIP.search(body) or (yoy and max(yoy) >= 30) or big_loss:
            hits.append("earnings_big")
            weight = max(weight, 6 + min(3.0, (max(yoy) if yoy else 100) / 100))
        else:
            hits.append("earnings")
    if is_cninfo and re.search(r"(季度|年度|半年度)报告", title) and set(hits) <= {"earnings"}:
        return "C", 1.0, hits, ""          # 只有标题的定期报告，数据由快讯覆盖
    if NOISE_TITLE.search(title) and not (set(hits) - {"policy"}):
        return "noise", 0.0, [], "noise"
    if QUOTE_FLASH.search(title) and not listed and not hits:
        return "noise", 0.0, [], "quote_flash"
    strong = [h for h in hits if h != "earnings"]
    cn_entity = bool(ENTITY_RE.match(title)) and domestic and bool(re.match(r"\s*[\u4e00-\u9fa5*]", title))
    if strong and (listed or cn_entity or (domestic and set(strong) & {"policy", "price"})):
        return "A", weight + (1.0 if listed else 0.0) + (0.5 if is_cninfo else 0.0), hits, ""
    if listed or "研报" in source or strong:
        w = 3.0 + (1.0 if "earnings" in hits else 0.0) + ((1.0 if domestic else 0.3) if strong else 0.0) \
            + (0.8 if "买入" in title else 0.0) + (0.5 if listed else 0.0)
        return "B", w, hits, ""
    return "C", 1.0 + (0.5 if domestic else 0.0), hits, ""


def prefilter_with_stats(raw_news: List[Dict], max_items: int = 300, hard_cap: int = 500, reserve: int = 60):
    if max_items is None or max_items <= 0 or len(raw_news) <= max_items:
        return list(raw_news), [], {"cap": len(raw_news), "raised": False}
    hard_cap = max(hard_cap or max_items, max_items)
    seen_exact: Dict[str, int] = {}
    groups: Dict[str, List[Tuple[set, int]]] = {}
    rows: List[Dict] = []
    dropped: List[Tuple[Dict, str]] = []
    for idx, news in enumerate(raw_news):
        norm = _norm(str(news.get("title") or ""))
        if not norm:
            dropped.append((news, "empty_title"))
            continue
        if norm in seen_exact:
            dropped.append((news, "dup"))
            continue
        tier, weight, hits, why = classify(news)
        if tier == "noise":
            dropped.append((news, why))
            continue
        ent = _entity(news)
        bg = _bigrams(norm)
        bucket = groups.setdefault(ent or "_", [])
        threshold = 0.6 if ent else 0.8
        earn = "earnings" in hits or "earnings_big" in hits
        fuzzy_ok = bool(ent) or len(norm) >= 12   # 无主体的短标题只做精确去重，避免误合并
        # p6：同主体业绩新闻只有在同比数字一致（或一方无数字）时才合并；口径不同（Q3 vs 前三季度）各自保留
        yoy_t = set(_yoy(str(news.get("title") or "")))
        dup_of = next((ri for b, ri in bucket if (fuzzy_ok and _jac(bg, b) >= threshold)
                       or (ent and earn and ("earnings" in rows[ri]["hits"] or "earnings_big" in rows[ri]["hits"])
                           and not (set(hits) - {"earnings", "earnings_big"})
                           and _same_figures(yoy_t, set(_yoy(str(rows[ri]["news"].get("title") or "")))))), None)
        if dup_of is not None:
            prev = rows[dup_of]
            # 同一事件保留信息更多的一条，层级取较高
            if len(_text(news)) > len(_text(prev["news"])):
                dropped.append((prev["news"], "near_dup"))
                prev.update(news=news, idx=idx)
            else:
                dropped.append((news, "near_dup"))
            if tier < prev["tier"] or (tier == prev["tier"] and weight > prev["weight"]):
                prev.update(tier=tier, weight=weight, hits=hits)
            continue
        seen_exact[norm] = idx
        bucket.append((bg, len(rows)))
        rows.append(dict(idx=idx, news=news, tier=tier, weight=weight, hits=hits))
    a = sorted([r for r in rows if r["tier"] == "A"], key=lambda r: (-r["weight"], r["idx"]))
    rest = sorted([r for r in rows if r["tier"] != "A"], key=lambda r: (r["tier"], -r["weight"], r["idx"]))
    cap = max_items
    raised = False
    if len(a) + reserve > max_items:
        cap = min(len(a) + reserve, hard_cap)
        raised = True
    top = a[:max(cap - reserve, min(len(a), cap - reserve))] if raised else a[:cap]
    for r in a[cap:]:
        dropped.append((r["news"], "over_hard_cap"))
    room = cap - len(top)
    top += rest[:room]
    for r in rest[room:]:
        dropped.append((r["news"], f"low_priority_{r['tier']}"))
    rescued = []
    keep_drop = []
    pos_of = {id(n): i for i, n in enumerate(raw_news)}
    for news, why in dropped:
        if why.startswith(RESCUABLE) and RESCUE_RE.search(str(news.get("title") or "")):
            rescued.append(dict(idx=pos_of.get(id(news), 10 ** 9), news=news, tier="R",
                                weight=0.0, hits=["rescue:" + why]))
        else:
            keep_drop.append((news, why))
    dropped[:] = keep_drop
    top += rescued
    top.sort(key=lambda r: r["idx"])
    stats = {
        "cap": cap, "raised": raised, "must_keep": len(a), "unique": len(rows),
        "kept_by_tier": {t: sum(1 for r in top if r["tier"] == t) for t in "ABCR"},
        "rescued": len(rescued),
        "reason": (f"必保留重大事件 {len(a)} 条超过基础上限 {max_items}，上限提高到 {cap}" if raised else ""),
    }
    for r in top:
        r["news"]["_prefilter"] = {"tier": r["tier"], "hits": r["hits"]}
    return [r["news"] for r in top], dropped, stats


def prefilter(raw_news: List[Dict], max_items: int = 300, hard_cap: int = 500) -> Tuple[List[Dict], List[Tuple[Dict, str]]]:
    kept, dropped, _ = prefilter_with_stats(raw_news, max_items, hard_cap)
    return kept, dropped


def priority(news: Dict) -> float:  # 兼容旧调用
    tier, weight, _, _ = classify(news)
    return {"A": 10.0, "B": 5.0, "C": 1.0}.get(tier, 0.0) + weight


def dropped_as_scored(dropped: List[Tuple[Dict, str]]) -> List[Dict]:
    out = []
    for news, why in dropped:
        item = dict(news)
        item.update({
            "score": 2.0,
            "sector": item.get("sector") or "其他",
            "sentiment": item.get("sentiment") or "中性",
            "brief": str(item.get("title") or "")[:40],
            "market_direction": "",
            "rule": f"prefilter:{why}",
        })
        out.append(item)
    return out


def load_company_names(db) -> int:
    """从最新行情快照载入 A 股简称；失败时静默（退化为只靠代码/冒号主体识别）。"""
    try:
        from sqlalchemy import func
        from app.models.snapshot import StockSnapshot
        latest = db.query(func.max(StockSnapshot.date)).scalar()
        if not latest:
            return 0
        names = [r[0] for r in db.query(StockSnapshot.name).filter(StockSnapshot.date == latest).all()]
        set_company_names(names)
        return len(names)
    except Exception:
        return 0


def prefilter_limits(db) -> Tuple[int, int]:
    from app.services.config_service import get_config
    def _int(key, default):
        try:
            v = get_config(db, key)
            return int(v) if v not in (None, "") else default
        except (TypeError, ValueError):
            return default
    return _int("news.prefilter_max_items", 300), _int("news.prefilter_hard_cap", 500)
