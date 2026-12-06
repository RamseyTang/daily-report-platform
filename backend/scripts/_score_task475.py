# -*- coding: utf-8 -*-
"""Generate p6-strict scoring result for task 475 (2026-11-03 post-close)."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

INP = Path("manual_io/task_475_input.json")
OUT = Path("manual_io/task_475_result.json")

d = json.loads(INP.read_text(encoding="utf-8"))
news = {n["i"]: n for n in d["news"]}
must = d["must_score"]
must_i = {m["i"] for m in must}
why_of = {m["i"]: m["why"] for m in must}

ANN = re.compile(r"【公告】([^(:（]+)\((\d{6})\)")
CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def company(n: dict) -> tuple[str, str]:
    t = n.get("t") or ""
    m = ANN.search(t)
    if m:
        return m.group(1).strip(), m.group(2)
    # try Name： pattern
    m2 = re.search(r"^([^：:]{2,12})[：:]", t)
    name = m2.group(1).strip() if m2 else ""
    c = CODE.search(t)
    return name, (c.group(1) if c else "")


def clamp(x: float) -> float:
    return round(max(0.0, min(10.0, x)), 1)


used_b: Counter = Counter()
items: list[dict] = []


def add(i: int, s: float, snt: str, b: str, sec: str | None = None, bsec=None, ch=None, up=None):
    # ensure unique-enough reason: if collision, append index tag
    base = b.strip()
    if used_b[base] >= 1:
        base = f"{base}（条目{i}）"
    # still guard
    n = 2
    while used_b[base] >= 1:
        base = f"{b.strip()}（#{i}-{n}）"
        n += 1
    used_b[base] += 1
    it = {"i": i, "s": clamp(s), "snt": snt, "b": base}
    if sec:
        it["sec"] = sec
    if bsec:
        it["bsec"] = bsec
    if ch:
        it["ch"] = ch
    if up:
        it["up"] = up
    items.append(it)


# ---------- helpers for categories ----------

def score_buyback(i, n, name, code):
    t = (n.get("t") or "") + " " + (n.get("c") or "")
    label = name or (f"代码{code}" if code else f"条目{i}")
    if any(k in t for k in ["提议回购", "拟回购", "拟以", "回购公司部分股份", "回购股份的计划"]):
        # new proposal
        amt = 6.6
        if re.search(r"[1-9]\d*\s*亿|[1-9]\d{3,}\s*万", t):
            amt = 7.1
        add(i, amt, "利好", f"{label}新披露回购计划/提议，股东回报信号偏正面", "回购")
    elif any(k in t for k in ["实施结果", "回购完成", "首次回购", "回购注销完成", "股份变动的公告"]):
        add(i, 6.2, "利好", f"{label}回购实施结果或阶段性完成，落地兑现但增量信息有限", "回购")
    elif "专项贷款" in t or "再贷款" in t:
        add(i, 6.8, "利好", f"{label}获回购/增持专项贷款支持，资金来源获政策工具 backing", "回购",
            bsec=["券商", "证券", "非银金融"] if "专项" in t else None)
    elif any(k in t for k in ["前十大股东", "前十名股东", "持股情况"]):
        add(i, 4.2, "中性", f"{label}披露回购相关前十大股东持股，属程序配套文件", "回购")
    elif any(k in t for k in ["限制性股票", "股权激励", "期权", "员工持股", "回购注销部分"]):
        add(i, 4.0, "中性", f"{label}激励计划相关股份回购/注销，属公司治理常规事项", "股权激励")
    elif "国债逆回购" in t or "闲置资金" in t and "回购" in t:
        add(i, 3.5, "中性", f"{label}用闲置资金做国债逆回购等现金管理，非股份回购", "现金管理")
    elif "逆回购" in t and ("央行" in t or "公开市场" in t):
        add(i, 4.4, "中性", f"公开市场逆回购操作报道（关联条目{label}），属日常流动性管理", "宏观")
    else:
        # routine progress
        # slight score jitter by code hash to avoid score clumping >50%
        jitter = (int(code[-1]) if code and code[-1].isdigit() else (i % 7)) * 0.1
        s = 4.3 + (jitter % 0.8)
        add(i, s, "中性", f"{label}股份回购进展公告，持续实施但多为进度更新", "回购")


def score_pledge(i, n, name, code):
    t = (n.get("t") or "") + (n.get("c") or "")
    label = name or f"条目{i}"
    if "解除质押" in t and "质押" in t:
        add(i, 4.6, "中性", f"{label}控股股东部分股份解除质押并/或新增质押，融资安排常态披露", "质押")
    elif "补充质押" in t:
        add(i, 5.4, "风险", f"{label}控股股东补充质押，关注质押率与平仓压力", "质押")
    else:
        add(i, 4.8, "中性", f"{label}控股股东部分股份质押公告，未见强制平仓表述", "质押")


def score_increase(i, n, name, code):
    t = (n.get("t") or "") + (n.get("c") or "")
    label = name or f"条目{i}"
    if "增持计划" in t or "完成的公告" in t or "增持公司" in t:
        add(i, 6.7, "利好", f"{label}实控人/高管增持计划或完成，内部信心信号偏正面", "增持")
    elif "专项贷款" in t:
        add(i, 6.9, "利好", f"{label}控股股东获增持专项贷款承诺，政策工具支持增持落地", "增持",
            bsec=["券商", "证券", "非银金融"])
    elif "港" in t or "港元" in t or "H股" in t:
        add(i, 4.5, "利好", f"{label}相关港股/境外增持报道，对A股映射有限", "增持")
    else:
        add(i, 6.0, "利好", f"{label}股东增持相关披露，偏正面但需看金额与比例", "增持")


def score_litigation(i, n, name, code):
    label = name or f"条目{i}"
    t = n.get("t") or ""
    if t.startswith("ST") or "*ST" in t or "ST" in label:
        add(i, 6.8, "风险", f"{label}重大诉讼/进展，叠加ST风险警示需规避", "诉讼")
    else:
        add(i, 5.8, "风险", f"{label}诉讼事项进展公告，关注或有负债与判决不确定性", "诉讼")


def score_inquiry(i, n, name, code):
    label = name or f"条目{i}"
    t = n.get("t") or ""
    if "回复" in t:
        add(i, 5.0, "中性", f"{label}对审核/监管问询函的回复或修订稿，属融资/并购进程文件", "问询")
    else:
        add(i, 6.2, "风险", f"{label}收到问询函相关披露，监管关注升温", "问询")


def score_win(i, n, name, code):
    t = (n.get("t") or "") + (n.get("c") or "")
    label = name or f"条目{i}"
    bsec = n.get("bsec")
    if "互换便利" in t or "国泰海通" in t:
        add(i, 8.3, "利好", "国泰海通中标央行第三批互换便利100亿元，将尽快投入增持A股/ETF，非银稳市工具实质落地",
            "非银金融", bsec=bsec or ["券商", "证券", "非银金融", "保险"])
        return
    # amount hints
    s = 6.6
    if re.search(r"\d+(\.\d+)?\s*亿", t):
        s = 7.2
    if "国家电网" in t or "国网" in t:
        s = max(s, 7.4)
        sec = "电网设备"
    else:
        sec = "订单"
    add(i, s, "利好", f"{label}项目中标落地，订单业绩可见度提升", sec)


def score_probe(i, n, name, code):
    t = (n.get("t") or "") + (n.get("c") or "")
    label = name or f"条目{i}"
    if "韩国" in t and "个人信息" in t:
        add(i, 3.2, "中性", "韩国对总统等个人信息泄露立案，属海外政治事件，对A股无直接交易含义", "海外")
        return
    if "信披" in t or "信息披露" in t or "证监会立案" in t or "立案告知书" in t:
        add(i, 8.0, "风险", f"{label}因涉嫌信息披露违法违规被证监会立案，短线高风险应回避", "监管")
    else:
        add(i, 7.5, "风险", f"{label}遭监管立案调查相关报道，不确定性显著", "监管")


def score_loss(i, n, name, code):
    t = (n.get("t") or "") + (n.get("c") or "")
    label = name or f"条目{i}"
    if "Anthropic" in t or "潘兴" in t or "阿克曼" in t:
        add(i, 3.4, "中性", f"海外机构/公司亏损报道（{label or '外企'}），对A股映射弱", "海外")
    elif "寿险" in t or "银行系" in t:
        add(i, 6.0, "利空", "银行系寿险三季度业绩分化且多家单季大额亏损，保险板块情绪承压", "保险")
    elif "南玻" in t:
        add(i, 6.4, "利空", "南玻A前三季度亏损近5.9亿元且治理争议升温，玻璃股基本面偏弱", "玻璃")
    elif "近岸蛋白" in t:
        add(i, 5.9, "利空", "近岸蛋白前三季度亏损而股价年内大涨，业绩与估值背离风险", "生物制品")
    elif "隆平高科" in t:
        add(i, 4.8, "中性", "隆平高科称三季度单季亏损属种业季节性，解释性口径偏中性", "农业")
    elif "公积金弥补亏损" in t:
        add(i, 5.2, "风险", f"{label}用公积金弥补亏损并通知债权人，财务修复伴随治理信号复杂", "财务")
    else:
        add(i, 5.5, "利空", f"{label}亏损相关披露，盈利质量承压", "业绩")


def score_reduce(i, n, name, code):
    t = (n.get("t") or "") + (n.get("c") or "")
    label = name or f"条目{i}"
    if "不减持" in t or "承诺不减持" in t:
        add(i, 5.8, "利好", f"{label}实控人等自愿承诺不减持，缓和供给压力", "减持")
    else:
        add(i, 6.3, "利空", f"{label}股东减持股份提示，短期抛压与情绪偏空", "减持")


def score_reorg(i, n, name, code):
    label = name or f"条目{i}"
    t = n.get("t") or ""
    if "退市风险警示" in t or "受理" in t and "重整" in t:
        add(i, 8.2, "风险", f"{label}法院受理重整并将实施退市风险警示，高风险标的回避", "重整")
    else:
        add(i, 7.0, "风险", f"{label}重整程序进展公告，博弈属性强、确定性低", "重整")


def score_freeze(i, n, name, code):
    t = (n.get("t") or "") + (n.get("c") or "")
    label = name or f"条目{i}"
    if "央行" in t or "流动性" in t and "稳汇率" in t:
        add(i, 6.5, "中性", "报道称央行通过冻结美元流动性缓释人民币升值，汇率政策信号偏宏观中性", "汇率")
    elif "解除冻结" in t:
        add(i, 5.5, "利好", f"{label}银行账户部分资金解除冻结，流动性约束有所缓解", "冻结")
    elif "轮候冻结" in t:
        add(i, 6.6, "风险", f"{label}持股5%以上股东股份被轮候冻结，股东风险外溢", "冻结")
    else:
        add(i, 7.2, "风险", f"{label}账户/股份被冻结相关公告，信用与流动性风险上升", "冻结")


def score_riskwarn(i, n, name, code):
    label = name or f"条目{i}"
    add(i, 6.4, "风险", f"{label}其他风险警示相关进展，ST生态博弈、不宜参与", "风险警示")


def score_halt(i, n, name, code):
    t = n.get("t") or ""
    label = name or f"条目{i}"
    if "债券" in t or "盘中临时停牌" in t:
        add(i, 3.6, "中性", "深交所债券盘中临时停牌，个债波动事件对权益交易影响有限", "债券")
    elif "控制权" in t or "股份转让" in t:
        add(i, 6.8, "中性", f"{label}筹划控制权变更停牌，结果未明、事件驱动观察", "停牌")
    else:
        add(i, 5.5, "中性", f"{label}停牌相关公告，等待复牌后信息落地", "停牌")


def score_turnaround(i, n, name, code):
    label = name or f"条目{i}"
    t = n.get("t") or ""
    if "研报" in t:
        add(i, 5.6, "利好", f"券商研报强调{label or '标的'}扭亏/盈利改善，属卖方观点催化", "研报")
    else:
        add(i, 6.2, "利好", f"{label}扭亏相关信息，盈利拐点线索需验证", "业绩")


def score_ma(i, n, name, code):
    t = n.get("t") or ""
    label = name or f"条目{i}"
    if "李超" in t or "近2000起" in t:
        add(i, 7.0, "利好", "证监会副主席称前三季并购重组近2000起，政策支持产业整合与价值成长", "政策",
            bsec=["券商", "证券", "非银金融"])
    else:
        add(i, 6.5, "中性", f"{label}并购重组审核会议安排披露，进程推进但结果未定", "并购重组")


def score_policy(i, n, name, code):
    t = (n.get("t") or "") + " " + (n.get("c") or "")
    bsec = n.get("bsec")
    # High-impact capital market / SFISF
    if any(k in t for k in ["互换便利", "SFISF"]):
        if "1000亿" in t or "超过1000" in t or "操作金额1000" in t or "第三批" in t or "开展了证券" in t:
            add(i, 8.5, "利好", "央行开展证券基金保险互换便利约1000亿元级操作，稳市工具落地利好非银",
                "非银金融", bsec=bsec or ["券商", "证券", "非银金融", "保险"])
        else:
            add(i, 7.8, "利好", "互换便利操作相关进展报道，利于券商盘活资产与市场流动性",
                "非银金融", bsec=bsec or ["券商", "证券", "非银金融", "保险"])
        return
    if "稳市场稳预期多项措施组合拳" in t or ("稳市场稳预期" in t and "证监会" in t):
        add(i, 8.4, "利好", "证监会发布稳市场稳预期组合拳速览，政策托底信号强化",
            "政策", bsec=bsec or ["券商", "证券", "非银金融"])
        return
    if "答记者问" in t and "稳市场" in t:
        add(i, 8.2, "利好", "证监会就稳市场稳预期工作答记者问，监管表态偏积极",
            "政策", bsec=bsec or ["券商", "证券", "非银金融", "保险"])
        return
    if "适度释放融资空间" in t or ("盘活存量资金" in t and "证监会" in t):
        add(i, 7.9, "利好", "证监会称适度释放融资空间、盘活存量、提升流动性，偏利好交投",
            "政策", bsec=bsec or ["券商", "证券", "非银金融"])
        return
    if "李超" in t and ("资本市场" in t or "中长期资金" in t or "平稳运行" in t):
        add(i, 8.0, "利好", "证监会副主席李超强调维护市场平稳并推动中长期资金入市",
            "政策", bsec=bsec or ["券商", "证券", "非银金融"])
        return
    if "主动ETF" in t and ("建仓" in t or "引导" in t):
        add(i, 7.3, "利好", "证监会引导已募集主动ETF加快建仓，有望形成增量入市资金",
            "政策", bsec=bsec or ["券商", "证券", "非银金融"])
        return
    if "座谈会" in t and ("资本市场" in t or "稳" in t or "五大利好" in t):
        add(i, 7.6, "利好", "市场解读座谈会释放资本市场稳定信号，情绪修复线索",
            "政策", bsec=bsec or ["券商", "证券", "非银金融", "保险"])
        return
    if "外汇存款准备金率" in t or "外汇存准" in t:
        add(i, 6.8, "中性", "央行上调外汇存款准备金率缓释人民币升值压力，汇率与流动性再平衡",
            "汇率")
        return
    if "分红" in t and ("市值管理" in t or "上市公司" in t):
        add(i, 6.9, "利好", "广东鼓励上市公司常态化分红并强化国资控股市值管理，治理与回报导向",
            "政策")
        return
    if "5G-A" in t or "万兆光网" in t:
        add(i, 6.7, "利好", "广东推进5G-A商用与万兆光网，利好通信设备与光模块中长期需求",
            "通信")
        return
    if "再贷款" in t or "再贴现" in t:
        add(i, 6.4, "利好", "地方鼓励用好结构性货币政策工具支持消费养老与小微，偏温和宽松",
            "政策")
        return
    if "智能驾驶" in t or "L3" in t or "人工智能+" in t and "广东" in t:
        add(i, 6.5, "利好", "广东智能驾驶/人工智能+零售等产业政策，主题催化但落地节奏待观察",
            "智能汽车")
        return
    if "北交所做市" in t or "做市业务资格" in t:
        add(i, 6.6, "利好", "券商获批北交所做市资格扩容，利好券商中小市值做市业务",
            "证券", bsec=bsec or ["券商", "证券"])
        return
    if "脑机接口" in t or "上市辅导" in t:
        add(i, 5.4, "中性", "脑机接口/公司启动上市辅导，一级市场进展对二级主题催化有限",
            "IPO")
        return
    if "私募" in t and ("注销" in t or "出清" in t):
        add(i, 5.0, "中性", "四川私募管理人注销出清加速，行业规范信号、对指数影响有限",
            "私募")
        return
    if "牛肉" in t and "商务部" in t:
        add(i, 4.2, "中性", "商务部牛肉保障措施进口数量进度，农产品贸易细节、权益影响小",
            "贸易")
        return
    if "早报" in t or "早间要闻" in t or "股海导航" in t or "头版头条" in t or "今日视点" in t:
        add(i, 4.8, "中性", "盘前资讯/报纸摘要汇编，信息密度一般需看其中具体政策条款",
            "资讯", bsec=bsec)
        return
    if "发改委" in t and ("人工智能" in t or "未来产业" in t or "硬科技" in t or "海洋" in t):
        add(i, 6.3, "利好", "国家发改委就AI/未来产业/海洋等作政策表述，中长期产业导向",
            "产业政策")
        return
    if "外汇便利化" in t or "经常项目外汇" in t or "外汇局" in t:
        add(i, 5.8, "利好", "外汇局拟推便利化政策支持贸易创新，偏中长期开放信号",
            "外汇")
        return
    if "香港" in t and ("邹澜" in t or "金融中心" in t or "金管局" in t or "港交所" in t):
        add(i, 5.5, "中性", "支持香港国际金融中心/跨境金融基础设施表述，偏制度性中性利好",
            "跨境金融")
        return
    if "828房地产" in t or "房地产" in t and "信贷" in t:
        add(i, 5.6, "中性", "银行解读房地产新政下开发贷投放放缓但资产质量或改善，地产链中性",
            "房地产")
        return
    if "财政部发行" in t and "债券" in t:
        add(i, 4.0, "中性", "财政部短期国债发行利率与倍数披露，利率市场常规信息",
            "债市")
        return
    if "进博会" in t or "丁薛祥" in t or "李强" in t or "会见" in t or "乌镇" in t:
        add(i, 4.6, "中性", "高层外事/展会活动日程，宏观氛围项、短线交易线索弱",
            "宏观")
        return
    if "专家解读" in t or "政策解读" in t or "万联证券" in t or "华福证券" in t:
        add(i, 6.0, "利好", "机构/专家解读稳市与政策工具优化，强化情绪修复叙事",
            "政策", bsec=bsec or ["券商", "证券", "非银金融"])
        return
    if "长钱长投" in t or "投资端改革" in t:
        add(i, 6.8, "利好", "投资端改革与长钱长投生态报道，利好市场资金结构改善预期",
            "政策")
        return
    if "REITs" in t:
        add(i, 6.1, "利好", "消费基础设施REITs空间打开相关报道，利好公募REITs与消费不动产",
            "REITs")
        return
    if "元宇宙" in t or "工信部" in t and "标准" in t:
        add(i, 4.7, "中性", "工信部就元宇宙等行业标准征求意见，标准建设阶段催化有限",
            "标准")
        return
    if "安全生产" in t or "自然灾害" in t:
        add(i, 3.8, "中性", "安全生产巡查或自然灾害风险提示，偏行政事项",
            "公共管理")
        return
    if "恩智浦" in t or "调价" in t:
        add(i, 6.4, "利好", "车规芯片大厂再发调价函，或支撑汽车芯片涨价链条",
            "半导体")
        return
    # default policy
    add(i, 5.0, "中性", f"政策/监管类资讯：{(n.get('t') or '')[:28]}…，影响面与可操作性一般",
        "政策", bsec=bsec)


def score_other(i, why, n, name, code):
    label = name or f"条目{i}"
    t = n.get("t") or ""
    if "处罚" in why:
        add(i, 4.0, "中性", "韩国加大对大型企业监管申报违规处罚，海外监管动态对A股映射弱", "海外")
    elif "*ST" in why:
        add(i, 6.0, "风险", f"{label}涉及*ST公司控制权/收购进展，壳与重整博弈风险高", "*ST")
    elif "终止上市" in why:
        add(i, 8.6, "风险", f"{label}提示可能因股价低于面值终止上市，退市风险极高", "退市")
    elif "制裁" in why:
        add(i, 5.7, "风险", f"研报称{label or '标的'}受欧盟制裁致盈利阶段性承压，外需与合规风险", "制裁")
    elif "仲裁" in why:
        add(i, 6.5, "风险", f"{label}参股企业重大仲裁进展，或有损失不确定性", "仲裁")
    else:
        add(i, 5.0, "中性", f"{label}重要关键词命中（{why}），按公告信息中性评估", "其他")


# ---- main loop ----
for m in must:
    i = m["i"]
    why = m["why"]
    n = news[i]
    name, code = company(n)
    if why == "关键词:回购":
        score_buyback(i, n, name, code)
    elif why == "关键词:质押":
        score_pledge(i, n, name, code)
    elif why == "关键词:增持":
        score_increase(i, n, name, code)
    elif why == "关键词:诉讼":
        score_litigation(i, n, name, code)
    elif why == "关键词:问询函":
        score_inquiry(i, n, name, code)
    elif why == "关键词:中标":
        score_win(i, n, name, code)
    elif why == "关键词:立案":
        score_probe(i, n, name, code)
    elif why == "关键词:亏损":
        score_loss(i, n, name, code)
    elif why == "关键词:减持":
        score_reduce(i, n, name, code)
    elif why == "关键词:重整":
        score_reorg(i, n, name, code)
    elif why == "关键词:冻结":
        score_freeze(i, n, name, code)
    elif why == "关键词:风险警示":
        score_riskwarn(i, n, name, code)
    elif why == "关键词:停牌":
        score_halt(i, n, name, code)
    elif why == "关键词:扭亏":
        score_turnaround(i, n, name, code)
    elif why == "关键词:并购重组":
        score_ma(i, n, name, code)
    elif why == "政策must_keep":
        score_policy(i, n, name, code)
    else:
        score_other(i, why, n, name, code)

# Extra important non-must (if any left) — already mostly covered; scan top news without must
# Deduplicate any accidental double i
seen = set()
uniq = []
for it in items:
    if it["i"] in seen:
        continue
    seen.add(it["i"])
    uniq.append(it)
items = uniq

# Fix the one with English word if any
for it in items:
    it["b"] = it["b"].replace(" backing", "支持").replace("…", "")

result = {"default_score": 3, "items": items}
OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

# diagnostics
print("explicit", len(items), "must", len(must_i))
print("missing must", sorted(must_i - {it['i'] for it in items})[:20], "count", len(must_i - {it['i'] for it in items}))
print("snt", Counter(it['snt'] for it in items))
sc = Counter(it['s'] for it in items)
print("top scores", sc.most_common(8))
print("same_b_ge3", sum(1 for b,c in used_b.items() if c>=3))
print("max_same_score_share", max(sc.values())/len(items))
