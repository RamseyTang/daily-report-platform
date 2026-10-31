"""
config.py - 全局配置
所有 API Key、数据源、打分参数集中管理
"""

import os

# 优先加载 .env 文件（无论从哪个入口启动都生效）
# 查找顺序（按优先级）：
#   1) backend/.env  ← 当前唯一的真值来源（与 app/config.py 共用）
#   2) backend/legacy/.env  ← 兼容历史位置
try:
    from dotenv import load_dotenv
    _here = os.path.dirname(os.path.abspath(__file__))      # backend/legacy
    _backend_env = os.path.join(os.path.dirname(_here), ".env")  # backend/.env
    _legacy_env  = os.path.join(_here, ".env")                   # backend/legacy/.env
    for _p in (_backend_env, _legacy_env):
        if os.path.exists(_p):
            load_dotenv(_p, override=False)
except ImportError:
    pass  # python-dotenv 未安装时跳过，依赖系统环境变量

# ── OpenAI 兼容中转接口（Bearer Token 认证）─────────────────
# 所有请求头统一为：Authorization: Bearer <BEARER_TOKEN>
# 所有密钥/URL/模型名都必须由 .env 提供，不在源码里留默认值。
# BASE_URL / MODEL_NAME 兼容旧名 AI_BASE_URL / AI_MODEL_NAME（app/config.py 用的命名）。
BEARER_TOKEN  = os.getenv("BEARER_TOKEN", "")
BASE_URL      = os.getenv("BASE_URL")     or os.getenv("AI_BASE_URL", "")
MODEL_NAME    = os.getenv("MODEL_NAME")   or os.getenv("AI_MODEL_NAME", "")
# 轻量模型（用于评分这种简单分类任务，省钱）。未配置时回落到 MODEL_NAME。
MODEL_NAME_LIGHT = os.getenv("MODEL_NAME_LIGHT") or os.getenv("AI_MODEL_NAME_LIGHT", "")
# Prompt caching：1=用 Anthropic ephemeral cache_control 标记 system 部分；
# 0=只靠 OpenAI 风格 prefix cache（仍有效）。出问题可关闭。
PROMPT_CACHE_ENABLED = os.getenv("PROMPT_CACHE_ENABLED", "1") not in ("0", "false", "False", "")
# AData 会在一次调用内发起多段请求，默认关闭；只有显式配置才参与财务补源。
ADATA_ENABLED = os.getenv("ADATA_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
try:
    MAX_TOKENS = int(os.getenv("MAX_TOKENS") or os.getenv("AI_MAX_TOKENS") or "2000")
except ValueError:
    MAX_TOKENS = 2000

# 单日 token 预算护栏；0=不限制，仅记录用量到 legacy/data/ai_usage_YYYYMMDD.json
try:
    AI_DAILY_TOKEN_BUDGET = int(os.getenv("AI_DAILY_TOKEN_BUDGET", "0") or "0")
except ValueError:
    AI_DAILY_TOKEN_BUDGET = 0

# ── 请求频率控制 ──────────────────────────────────────────────
REQUEST_INTERVAL   = 3.0   # 每次请求后基础间隔（秒）
RETRY_MAX          = 5     # 最大重试次数（524/连接错误需要多几次）
RETRY_BASE_WAIT    = 8.0   # 首次重试等待（秒），指数增长：8->16->32->64->128

# ── 打分体系权重（总和=1.0）────────────────────────────────────
SCORE_WEIGHTS = {
    "market_impact":  0.30,   # 市场影响面
    "certainty":      0.25,   # 信号确定性
    "timeliness":     0.20,   # 时效性
    "actionability":  0.15,   # 可操作性
    "scarcity":       0.10,   # 信息稀缺性
}

# 分档阈值
HIGH_VALUE_THRESHOLD = 8.0
MID_VALUE_THRESHOLD  = 6.5

# ── 新闻采集配置 ─────────────────────────────────────────────
# 东方财富财经新闻（AkShare）
# p7：兜底默认值，已与 system_config news.* 实际值同步（2026-10-31）；运行时以 system_config 为准（legacy_bridge 覆盖）
NEWS_SOURCES = {
    "eastmoney_news":        False,   # 东方财富主题/个股快讯
    "eastmoney_global_news": False,   # 东方财富7x24全局快讯
    "eastmoney_breakfast":   False,   # 东方财富财经早餐
    "ths_news":              True ,   # 同花顺快讯
    "cninfo_news":           True ,   # 巨潮资讯快讯/公告
    "cls_telegraph":         False,  # 旧直连接口已失效，默认停用
    "announcement":          False,   # 上市公司公告
    "research_report":       True ,   # 研报摘要
    "tradingeasy_report":    True ,   # TradingEasy 登录后短线挖掘研报
    "sina_rss":              True ,   # 新浪财经RSS
    "sina_global_news":      False,   # 新浪7x24全局快讯
    "futu_news":             False,   # 富途快讯
    "wallstreetcn":          True ,   # 华尔街见闻
    "sse_announcements":     False,  # 旧接口已失效，已由巨潮公告覆盖
    "szse_announcements":    False,  # 旧接口已失效，已由巨潮公告覆盖
    "tushare_news":          False,  # Tushare新闻（需 Token 且开通 news 权限）
    # ── 国际财经API（需填写对应 API Key 才会生效）──
    "alpha_vantage_news": False,  # Alpha Vantage 全球财经新闻+情感分析
    "finnhub_news":       True ,  # Finnhub 全球市场新闻
}

# ── 外部新闻 API 密钥 ─────────────────────────────────────────
# 免费注册地址：
#   Alpha Vantage : https://www.alphavantage.co/support/#api-key  (25次/天)
#   Finnhub       : https://finnhub.io/register                   (60次/分钟)
ALPHA_VANTAGE_KEY = os.getenv("ALPHA_VANTAGE_KEY", "")    # Alpha Vantage API Key
FINNHUB_KEY       = os.getenv("FINNHUB_KEY", "")          # Finnhub API Key

# 新浪财经 RSS 订阅地址
SINA_RSS_FEEDS = [
    "https://feed.mix.sina.com.cn/api/roll/get?pageid=153&lid=2509&num=50&page=1&r=0.5",
    "https://feed.mix.sina.com.cn/api/roll/get?pageid=153&lid=2516&num=50&page=1",  # 股市
]

# 每次采集最大新闻条数（0=不限制，只做时效性过滤）
MAX_NEWS_COUNT = 0        # 不强制截断，由时效性过滤控制
# 仅保留旧配置兼容；主流程现按“上次启动时间 → 本次采集时间”的增量窗口过滤。
NEWS_MAX_AGE_HOURS = 24
try:
    # 新闻源文件缓存：默认 -1 表示当天缓存不过期（文件名按日期隔日自然换新），
    # 避免一次 AI 分析耗时超过 900s 后，继续流程又触发整批新闻重采。
    # 0 表示禁用读取缓存（每次都拉远端），正数才按秒做 TTL。
    NEWS_CACHE_TTL_SECONDS = int(os.getenv("NEWS_CACHE_TTL_SECONDS", "-1"))
except ValueError:
    NEWS_CACHE_TTL_SECONDS = -1

try:
    # Phase A 暂停后继续 Phase B 时是否按年龄刷新阶段 raw_news。
    # 默认 -1 关闭该判定，避免分析刚结束就因耗时较长被判定过期；正数才按秒刷新。
    NEWS_STAGE_CACHE_TTL_SECONDS = int(os.getenv("NEWS_STAGE_CACHE_TTL_SECONDS", "-1"))
except ValueError:
    NEWS_STAGE_CACHE_TTL_SECONDS = -1

# ── AkShare 行情配置 ──────────────────────────────────────────
MARKET_INDICES = ["sh000001", "sz399001", "sz399006"]   # 上证、深证、创业板
INDEX_NAMES    = {"sh000001": "上证指数", "sz399001": "深证成指", "sz399006": "创业板指"}

# 融资融券：取最近N天
MARGIN_DAYS = 14

# 板块资金流向：Top N
SECTOR_FLOW_TOP_N = 10

# ── 板块映射关键词（扩充版）────────────────────────────────
SECTOR_KEYWORDS = {
    "军工/卫星通信": [
        "军工", "卫星", "导弹", "防务", "国防", "军事", "雷达",
        "无人机", "无人艇", "反导", "航天", "战斗机", "军舰",
        "火箭", "制导", "军用", "国产替代军工", "北斗",
    ],
    "AI/科技": [
        "人工智能", "AI", "算力", "大模型", "芯片", "GPU",
        "算法", "智能", "机器人", "自动驾驶", "AGI", "LLM",
        "数据中心", "算法模型", "光模块", "智算", "AI服务器",
        "国产GPU", "训练推理", "具身智能",
    ],
    "新能源/光伏": [
        "光伏", "风电", "储能", "新能源", "锂电", "EPC", "绿电",
        "电池", "充电桩", "氢能", "钙钛矿", "碳中和", "双碳",
        "特高压", "装机", "风机", "逆变器", "组件", "硅料",
    ],
    "银行/金融": [
        "银行", "净息差", "存款", "贷款", "券商", "基金",
        "保险", "金融", "信贷", "不良率", "拨备", "LPR",
        "降准", "降息", "央行", "货币政策", "理财", "股息率",
        "定增", "再融资", "IPO", "北交所",
    ],
    "能源化工": [
        "原油", "石油", "天然气", "化工", "炼油", "煤炭", "LNG",
        "霍尔木兹", "OPEC", "成品油", "乙烯", "甲醇", "聚乙烯",
        "尿素", "PVC", "油价", "天然气价格", "煤价",
    ],
    "房地产/建筑": [
        "房地产", "地产", "楼市", "房价", "住宅", "商业地产",
        "开发商", "恒大", "碧桂园", "万科", "保利", "销售额",
        "土地", "二手房", "租赁", "REITs", "建材", "水泥",
        "玻璃", "建筑央企", "基建", "EPC工程",
    ],
    "医药/生物": [
        "创新药", "医药", "生物", "FDA", "临床", "IND", "医疗",
        "仿制药", "器械", "疫苗", "CRO", "CDMO", "集采",
        "医保", "基因", "细胞治疗", "抗体", "NDA", "BLA",
        "出海", "License-out",
    ],
    "大宗商品/有色": [
        "铁矿石", "铜", "铝", "锂", "钢铁", "有色", "黄金",
        "镍", "钴", "稀土", "钨", "钼", "锡", "铅", "锌",
        "螺纹钢", "热卷", "矿石", "力拓", "必和必拓",
    ],
    "消费/零售": [
        "消费", "零售", "乳业", "食品", "餐饮", "家电",
        "白酒", "啤酒", "饮料", "服装", "奢侈品", "电商",
        "直播", "出行", "旅游", "酒店", "航空", "免税",
        "宠物", "美妆", "超市",
    ],
    "汽车/新能源车": [
        "汽车", "新能源车", "电动车", "混动", "智能汽车",
        "造车", "比亚迪", "特斯拉", "问界", "理想", "蔚来",
        "小鹏", "零部件", "车规芯片", "激光雷达", "座舱",
        "出口", "价格战", "销量",
    ],
    "宏观/外汇/地缘": [
        "美元", "人民币", "汇率", "美联储", "通胀", "利率",
        "宏观", "贸易战", "关税", "美债", "欧元", "日元",
        "避险", "地缘", "制裁", "停火", "战争", "冲突",
        "WTO", "RCEP", "一带一路",
    ],
    "其他": [],
}

# ── Tushare Pro 配置（需申请Token：https://tushare.pro/）────
TUSHARE_TOKEN = os.getenv("TUSHARE_TOKEN", "")  # 留空则跳过Tushare渠道

# ── 钉钉 Webhook 推送配置 ────────────────────────────────
# 在钉钉群 → 智能群助手 → 添加机器人 → 自定义机器人 → 获取 Webhook
DINGTALK_WEBHOOK = os.getenv("DINGTALK_WEBHOOK", "")   # 留空则不推送
DINGTALK_SECRET  = os.getenv("DINGTALK_SECRET", "")    # 开启加签时填写
