"""
stock_recommender.py
AI股票推荐引擎

核心设计：「一次请求，全量分析」
  - 将今日所有新闻摘要 + 全量股票行情 + 当前持仓 拼成一个大文本
  - 只调用一次 Claude API，返回结构化推荐列表
  - 彻底解决频繁调用限频问题
  - 支持推荐买入、追踪持仓、推荐卖出三种操作
"""

import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def _safe_num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# ── action 字段 → review_result 子数组的路由表 ───────────────
# 用于兼容 AI 把 review 输出直接写成 list 而非 dict 的情况
# （DeepSeek 偶发：在 prompt schema 中明确要求对象，但实际返回数组）。
_ACTION_TO_BUCKET = {
    "继续持有":   "hold_reviews",
    "建议加仓":   "hold_reviews",       # 加仓也归到 hold_reviews，pipeline 内部已会识别 "加仓"/"减仓" 关键字
    "建议减仓":   "reduce_recommendations",
    "止盈出局":   "sell_recommendations",
    "止损出局":   "sell_recommendations",
    "建议清仓":   "sell_recommendations",
}


def _route_list_to_review_dict(items: list) -> dict:
    """把扁平的 review list 按 action 字段路由成标准 review_result dict。
    无 action 或未知 action 的条目放到 hold_reviews（最保守）。"""
    out = {"hold_reviews": [], "reduce_recommendations": [], "sell_recommendations": []}
    for item in items:
        if not isinstance(item, dict):
            continue
        action = (item.get("action") or "").strip()
        bucket = _ACTION_TO_BUCKET.get(action, "hold_reviews")
        out[bucket].append(item)
    return out

# ── 买入推荐 Prompt（拆分为 SYSTEM 静态规则 + USER 动态数据） ──
# 历史交易复盘也放进 system：同一天内 buy/review 共享，借 prompt cache 复用。
SYSTEM_BUY = """你是一位专业的A股中长线投资策略分析师，针对用户给出的市场信息和候选池，
推荐 3-8 只【新标的】（持仓周期 3-12 个月）。

【重要约束】
1. 【不得重复推荐】已在"已持仓/待买标的列表"中的股票代码，一律不推荐
2. 若某股票值得加仓，在 is_add_position 字段标记 true，并说明加仓理由，
   但该股票仍计入总推荐数限制
3. 【参考历史】若历史复盘显示某类标的/板块/时间周期经常亏损，请降低该类型推荐权重

推荐标准：
1. 与今日高价值资讯有直接或间接受益关系
2. 基本面：PE 合理（非负，且不超行业均值 50%），PB<5，市值>20亿
3. 技术面：现价距 52 周低点有安全边际，非追高
4. 中长线逻辑清晰，有持续催化剂

【仓位建议说明】仓位百分比指该股票占总可用资金的比例：
- 重仓（20-30%）：确定性极高，业绩+政策+资金三重共振
- 中仓（10-15%）：逻辑清晰，等待催化剂兑现
- 轻仓（3-5%）：主题概念，试探性建仓
本次推荐后预估总仓位请控制在 80% 以内，留 20% 现金应对波动。

请严格按以下 JSON 格式返回，不要有任何额外文字：
{
  "buy_recommendations": [
    {
      "code":             "000001",
      "name":             "平安银行",
      "target_price":     13.00,
      "stop_loss":        9.20,
      "position_size":    "中仓15%",
      "position_pct":     15,
      "holding_type":     "中线3-6月",
      "is_add_position":  false,
      "reason":           "受益于利率下行+净息差修复，估值底部，股息率具吸引力",
      "catalyst":         "Q1业绩披露+分红政策",
      "risk":             "宏观经济下行导致不良率上升",
      "related_news":     "农行业绩超预期引发银行板块重估",
      "trigger_condition":    "突破 10.8 元 / 利率政策落地确认 / Q1 业绩超预期",
      "invalidate_condition": "跌破 9.5 元 / 利率反转 / Q1 业绩低于预期",
      "catalyst_eta_days":    14,
      "max_active_days":      21
    }
  ],
  "total_position_after": 45,
  "market_view":   "今日市场整体判断（1-2句）",
  "sector_focus":  ["最值得关注的1-3个板块"],
  "risk_warning":  "今日最大风险提示"
}

候选池行情格式：代码|名称|现价|涨跌%|换手率%|市值(亿)|PE|PB|位置N%|因子
其中"位置N%"表示当前价在过去 52 周区间的相对位置：0% = 处于 52 周低，100% = 处于 52 周高。
位置较低（<30%）说明有安全边际，位置较高（>80%）说明追高风险。
因子格式：技=技术面分，资=资金流分，质=财务质量分，综=综合分；缺失时显示"因子缺"。

【价格规则 - 重要】
- **不要输出 entry_price 字段**——买入价由系统用候选池中的"现价"自动填入
- target_price / stop_loss 必须输出（这是你真正的策略判断），且必须基于候选池中的"现价"计算：
  例如某股现价 10 元，target_price 写 12（+20%）、stop_loss 写 9（-10%）；
  不要把 target/stop 写成与现价偏离 50%+ 的数字，否则失去意义

【事件驱动字段说明】（每条推荐都需要给出，不要省略）
- trigger_condition：买入触发条件——什么明确事件/价格信号出现才该真正买（不是"看好就买"）
  例：突破 X 元 / 季报披露 / 政策落地 / 板块走强确认
- invalidate_condition：失效条件——什么信号出现就放弃这个推荐（用于自动下架）
  例：跌破 Y 元 / 政策反转 / 业绩低于预期
- catalyst_eta_days：催化剂预计 N 天内发生（整数 1-60；不确定写 14）
- max_active_days：超过 N 天未触发就归档（整数；短线 7、中线 21、长线 60）

【利用复盘做学习闭环 - 强制要求】
USER 中『最近收盘复盘的反思与关注事件』里：
- ⚠ 反思：是过去几天判断错的板块/标的/逻辑——本次推荐**避免**重复同样的错误
- 🔍 关注：是过去几天指出的"明日重点"——本次推荐**优先**捕捉这些方向
如果反思中提到某板块"假突破"/"业绩证伪"/"政策反转"，新推荐里**降低该板块权重或跳过**；
如果关注事件提到某板块"催化剂未兑现"/"待数据落地"，新推荐**优先匹配**该板块。
"""

USER_BUY = """【历史交易复盘（AI 自我学习参考）】
{historical_performance}

【最近收盘复盘的反思与关注事件（学习闭环 - 重要）】
{retrospect_context}

【今日资讯摘要（高价值）】
{news_summary}

【当前市场行情概览】
{market_overview}

【现有持仓及待买区状态】
{positions_summary}

【已持仓/待买标的列表（不要再推荐）】
{existing_codes}

【候选池（共 {stock_count} 只）】
{stock_table}

【当前已用仓位估算】{used_position_pct}%
"""

# ── 持仓追踪 Prompt（拆分） ────────────────────────────────────
SYSTEM_REVIEW = """你是一位专业的A股持仓管理分析师，对用户给出的每只持仓做深度评估，给出详细操作理由。

【评估框架（每只持仓必须逐项检查）】

1. 原始逻辑验证
   - 买入时的核心逻辑是否仍然成立？
   - 有无新资讯推翻或强化了原逻辑？

2. 价格目标评估
   - 距目标价还有多少空间（%）？
   - 距止损价还有多少空间（%）？
   - 最高价回撤超过 10% 是否需要重新评估？

3. 时间维度
   - 持有天数是否超出预期持有周期？
   - 催化剂是否已经兑现（利好出尽）？

4. 今日资讯影响
   - 今日有无直接影响该持仓的利好/利空资讯？
   - 行业/板块整体今日表现如何？

5. 仓位调整建议
   - 如建议减仓：减到多少合适？减仓理由是什么？
   - 如建议加仓：加仓依据是什么？风险在哪里？

请严格按以下 JSON 格式返回，不要有任何额外文字：
{
  "hold_reviews": [
    {
      "code":            "000001",
      "name":            "平安银行",
      "action":          "继续持有",
      "logic_valid":     true,
      "logic_reason":    "净息差修复逻辑未变，Q1业绩超预期催化剂尚未兑现",
      "price_analysis":  "距目标价 13 元还有 23% 上行空间，距止损 9.2 元仍有 12% 缓冲",
      "time_analysis":   "持有 18 天，在预期 3-6 个月周期内，节奏正常",
      "news_impact":     "今日银行板块整体上涨 1.2%，利好情绪延续",
      "suggestion":      "维持现有仓位，等待 Q1 业绩披露催化",
      "new_target":      null,
      "new_stop":        null,
      "urgency":         "low"
    }
  ],
  "reduce_recommendations": [
    {
      "code":           "000003",
      "name":           "示例股",
      "action":         "建议减仓",
      "reduce_to":      "5%",
      "reduce_reason":  "催化剂已基本兑现，涨幅已达目标价 80%，建议锁定部分利润",
      "keep_reason":    "长期逻辑仍在，保留底仓等待下一个催化窗口",
      "urgency":        "medium"
    }
  ],
  "sell_recommendations": [
    {
      "code":           "000002",
      "name":           "万科A",
      "action":         "止损出局",
      "exit_reason":    "地产政策低于预期，原买入逻辑（政策转向）已被证伪",
      "loss_analysis":  "当前亏损 -8.5%，若继续持有下行风险较大，止损控制损失",
      "urgency":        "high"
    }
  ]
}

action 只能是：继续持有、建议减仓、建议加仓、止盈出局、止损出局、建议清仓
urgency 只能是：high、medium、low

【价格规则 - 重要】
- **不要输出 exit_price 字段**——卖出价由系统用当日市场快照价自动填入
- 你的判断已经基于 USER 中给出的"各持仓今日行情"（含真实当前价）做出
- 是否卖出、卖出时机由 reason / urgency 表达；价格不是你的决策范畴

【强制约束 - 重要】
1. 顶层必须是 JSON 对象 `{...}`，不能直接是数组 `[...]`
2. 对象**必须同时包含 hold_reviews / reduce_recommendations / sell_recommendations 三个 key**
3. 没有对应建议的 key 必须填空数组 `[]`，不能省略整个 key
4. 例如所有持仓都建议继续持有时：
   {"hold_reviews": [...], "reduce_recommendations": [], "sell_recommendations": []}

【利用复盘做学习闭环 - 强制要求】
USER 中『最近收盘复盘的反思与关注事件』里：
- ⚠ 反思：是过去几天判断错的板块/标的/逻辑——若**当前持仓属于反思中证伪的板块**，
  应当在 `logic_reason` 中明确指出"原逻辑已被复盘证伪"，并给出更倾向减仓/止损的判断；
- 🔍 关注：是过去几天指出的"明日重点"——若**当前持仓正好是关注方向**且催化剂临近，
  应当在 `suggestion` 中明确"等待催化剂兑现"并倾向继续持有。
不要写空话——每只持仓的 logic_reason / suggestion 必须**具体引用**复盘中的相关条目（如果有的话）。
"""

USER_REVIEW = """【历史交易复盘（AI 自我学习参考）】
{historical_performance}

【最近收盘复盘的反思与关注事件（学习闭环 - 重要）】
{retrospect_context}

【今日资讯摘要】
{news_summary}

【当前持仓明细】
{positions_detail}

【各持仓今日行情】
{holding_prices}
"""


class StockRecommender:
    """一次请求完成全量股票分析的AI推荐引擎"""

    # 方案5：候选池两阶段筛选——先用规则（基本面+热点）粗筛到 PRESELECT_TOP，
    # 再让 AI 在小池子里精挑。300 行 ~10K token 的 stock_table 直接砍到 ~80 行 ~2.5K token。
    MAX_STOCKS_IN_PROMPT = 80    # 单次 Prompt 最多放入的股票数（之前 300）
    PRESELECT_POOL       = 600   # 规则粗筛阶段先看这么多只（按市值）
    MAX_NEWS_IN_PROMPT   = 15    # 摘要中使用的高价值新闻数

    def __init__(self):
        from config import (BEARER_TOKEN, BASE_URL, MODEL_NAME, MAX_TOKENS,
                            REQUEST_INTERVAL, RETRY_MAX, RETRY_BASE_WAIT)
        try:
            from config import PROMPT_CACHE_ENABLED
        except ImportError:
            PROMPT_CACHE_ENABLED = True
        self.bearer_token     = BEARER_TOKEN
        self.base_url         = BASE_URL
        self.model            = MODEL_NAME
        # B2：把所有运行时参数也锁进实例，方法内不再 from config import
        self.max_tokens       = MAX_TOKENS
        self.retry_max        = RETRY_MAX
        self.retry_base_wait  = RETRY_BASE_WAIT
        self.request_interval = REQUEST_INTERVAL
        self.cache_enabled    = bool(PROMPT_CACHE_ENABLED)
        self._client          = None

    @property
    def client(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(
                api_key=self.bearer_token,
                base_url=self.base_url,
                max_retries=0,
            )
        return self._client

    # ──────────────────────────────────────────────────────────
    # 主入口：买入推荐
    # ──────────────────────────────────────────────────────────
    def recommend_buys(
        self,
        analyzed_news:  List[Dict],
        snapshot:       Dict[str, Dict],
        positions_summary: str = "",
        market_data:    Dict = None,
        retrospect_context: str = "",
        factor_map:     Dict[str, Dict] = None,
    ) -> Dict[str, Any]:
        """
        一次API调用，基于全量行情+今日资讯+最近复盘推荐买入标的
        返回结构化推荐结果

        retrospect_context: 由 app.services.retrospect_context.build_retrospect_context
                            生成的复盘摘要，缺省时跳过该段（不破坏老调用）
        """
        logger.info("  [推荐] 构建全量股票分析文本...")

        news_summary    = self._build_news_summary(analyzed_news)
        market_overview = self._build_market_overview(market_data or {}, snapshot)
        stock_table     = self._build_stock_table(snapshot, analyzed_news, factor_map=factor_map)

        # 计算已持仓+待买区的代码列表，用于去重提示
        from tracker.position_tracker import PositionTracker as _PT
        _tracker = _PT()
        open_codes     = [p["code"] for p in _tracker.get_open_positions()]
        watch_codes    = [w["code"] for w in _tracker.get_watchlist()]
        existing_codes = open_codes + watch_codes
        existing_str   = (
            "、".join(existing_codes) if existing_codes
            else "（无）"
        )

        # 估算已用仓位（把每个持仓的 position_pct 加总）
        # 注：之前 `import re as _re` 写在第一个 for 循环内，
        # 当 open_positions 为空（如首次空仓启动）时该 import 不执行，
        # 但下面 watchlist 循环仍引用 `_re` → UnboundLocalError。
        # 改为模块顶部导入 re。
        used_pct = 0
        for p in _tracker.get_open_positions():
            size_str = p.get("position_size", "")
            m = re.search(r"(\d+)", size_str)
            if m:
                used_pct += int(m.group(1))
        for w in _tracker.get_watchlist():
            size_str = w.get("position_size", "")
            m = re.search(r"(\d+)", size_str)
            if m:
                used_pct += int(m.group(1))

        historical_performance = self._build_historical_performance(_tracker)

        # 注：stock_count 是候选池实际入选数（_build_stock_table 可能在内部裁过），
        # 单独计算后再传，避免和 stock_table 行数对不上误导 AI。
        candidate_count = stock_table.count("\n") + 1 if stock_table else 0

        user_msg = USER_BUY.format(
            news_summary           = news_summary,
            market_overview        = market_overview,
            positions_summary      = positions_summary or "当前无持仓",
            existing_codes         = existing_str,
            stock_count            = candidate_count,
            stock_table            = stock_table,
            used_position_pct      = used_pct,
            historical_performance = historical_performance,
            retrospect_context     = retrospect_context or "（暂无复盘记录）",
        )

        logger.info(f"  [推荐] Prompt长度: {len(user_msg)} 字符，调用AI分析...")
        # 买入推荐每只输出 ~250 token（13 字段，部分字段较长），8 只 ≈ 2000 token
        # + market_view/sector_focus/risk_warning 三个标量字段 ≈ 200 token
        # 总输出 ~2200 token，3000 上限实测会触顶（DeepSeek 中文偏长）。
        # 提到 4000 留 1.8x 余量。
        raw    = self._call_llm(user_msg, system=SYSTEM_BUY, max_tokens=4000, stage="buy")
        result = self._safe_json(raw, {"buy_recommendations": []})
        if not isinstance(result, dict):
            logger.warning(f"  [推荐] AI返回{type(result).__name__}而非dict，尝试修正")
            if isinstance(result, list):
                result = {"buy_recommendations": result}
            else:
                result = {"buy_recommendations": []}
        recs   = result.get("buy_recommendations", [])
        logger.info(f"  [推荐] 买入推荐 {len(recs)} 只")
        return result

    # ──────────────────────────────────────────────────────────
    # 持仓追踪：卖出/继续持有评估
    # ──────────────────────────────────────────────────────────
    # 持仓评估批次大小：
    # 实测 DeepSeek 中文 verbose + 11 字段 schema，每只持仓 输出 400-500 token，
    # 加上偶发的 reasoning 占用，8 只一批已经会触顶 max_tokens=4000。
    # 改为 5 只一批：单批输出约 2500 token，留 1.6x 余量到 max_tokens=5000，
    # 即使遇到 DeepSeek 输出冗长也基本不会触顶。
    # 比原 5 只一批的旧设计代价更小（这次省的是 system+历史复盘的发送，
    # 而不是调用次数）。
    REVIEW_BATCH_SIZE = 5

    def review_positions(
        self,
        open_positions: List[Dict],
        analyzed_news:  List[Dict],
        snapshot:       Dict[str, Dict],
        retrospect_context: str = "",
        factor_map:     Dict[str, Dict] = None,
    ) -> Dict[str, Any]:
        """
        对当前持仓进行详细追踪评估
        返回：hold_reviews / reduce_recommendations / sell_recommendations

        分批策略：每批 REVIEW_BATCH_SIZE 只，避免单次输出超 max_tokens
        被截断。相比原来"每 5 只一批"，仍然省 40% 的调用次数 + 重复 system 开销。

        retrospect_context: 最近收盘复盘的反思与关注事件摘要（学习闭环），
                            缺省时跳过该段不影响老调用方。
        """
        if not open_positions:
            return {"hold_reviews": [], "reduce_recommendations": [],
                    "sell_recommendations": []}

        news_summary = self._build_news_summary(analyzed_news, n=10)

        # 同一批 review 共享一份历史复盘
        from tracker.position_tracker import PositionTracker as _PT
        _tracker = _PT()
        historical_performance = self._build_historical_performance(_tracker)

        all_holds, all_reduces, all_sells = [], [], []

        def _merge_unique(existing: List[Dict], extra: List[Dict]) -> List[Dict]:
            """按 code 去重合并，后来的结果覆盖前面的同 code 项。"""
            merged: Dict[str, Dict] = {}
            ordered_codes: List[str] = []
            for item in (existing or []) + (extra or []):
                if not isinstance(item, dict):
                    continue
                code = str(item.get("code") or "")
                if not code:
                    continue
                if code not in merged:
                    ordered_codes.append(code)
                merged[code] = item
            return [merged[code] for code in ordered_codes]

        def _retry_groups(missing_positions: List[Dict]) -> List[List[Dict]]:
            """缺失补跑分组策略：优先缩批，最后退化到单股。"""
            count = len(missing_positions)
            if count <= 1:
                return [missing_positions]
            if count == 2:
                return [[missing_positions[0]], [missing_positions[1]]]
            mid = count // 2
            return [missing_positions[:mid], missing_positions[mid:]]

        def _review_tokens(batch_size: int, retry_depth: int) -> int:
            """重试批次稍微多留余量，但不靠单纯拉高 token 解决问题。"""
            base = 500 * batch_size + 1000
            if retry_depth > 0:
                base += 400
            min_tokens = 3500 if retry_depth == 0 else (3200 if batch_size == 1 else 3800)
            max_tokens = 5500 if retry_depth == 0 else 6000
            return max(min_tokens, min(max_tokens, base))

        def _run_batch(batch: List[Dict], batch_label: str, retry_depth: int = 0):
            logger.info(f"  [追踪] 评估批次 {batch_label}（{len(batch)} 只）...")
            batch_detail = self._build_positions_detail(batch)
            batch_prices = self._build_holding_prices(batch, snapshot, factor_map=factor_map)
            user_msg = USER_REVIEW.format(
                news_summary           = news_summary,
                positions_detail       = batch_detail,
                holding_prices         = batch_prices,
                historical_performance = historical_performance,
                retrospect_context     = retrospect_context or "（暂无复盘记录）",
            )
            tokens = _review_tokens(len(batch), retry_depth)
            try:
                raw = self._call_llm(
                    user_msg,
                    system=SYSTEM_REVIEW,
                    max_tokens=tokens,
                    stage="review",
                )
                if not raw or not raw.strip():
                    # 空响应（_call_llm 内部已按 retry_max 重试过仍空）
                    # 把本批次持仓代码记下来，方便人工核查
                    codes = ",".join(p.get("code", "") for p in batch[:5])
                    logger.warning(
                        f"  [追踪] 批次{batch_label}({len(batch)}只 [{codes}...]) "
                        f"AI 返回空响应（已重试），本批跳过；"
                        f"用户在该批持仓上将看不到 AI 操作建议"
                    )
                    holds, reduces, sells = [], [], []
                    missing_positions = list(batch)
                else:
                    result = self._safe_json(raw, {})
                    # 兼容 AI 把对象写成数组的情况：直接按 action 路由，不丢数据
                    if isinstance(result, list):
                        logger.info(
                            f"  [追踪] 批次{batch_label}: AI 返回 list（{len(result)} 条），"
                            f"按 action 字段路由到 holds/reduces/sells"
                        )
                        result = _route_list_to_review_dict(result)
                    if not isinstance(result, dict):
                        logger.warning(
                            f"  [追踪] 批次{batch_label}: AI 返回 {type(result).__name__} 而非 dict，跳过 "
                            f"(raw 前200字: {raw[:200]!r})"
                        )
                        holds, reduces, sells = [], [], []
                        missing_positions = list(batch)
                    else:
                        holds = result.get("hold_reviews", []) or []
                        reduces = result.get("reduce_recommendations", []) or []
                        sells = result.get("sell_recommendations", []) or []
                        # 中文环境：1 token ≈ 2 字符，所以 raw 字符数 ≥ tokens × 1.8
                        # 就接近触顶；超过 tokens × 2 几乎一定截断
                        ratio = len(raw) / max(tokens, 1)
                        truncated_hint = (
                            " [疑似触顶 max_tokens]" if ratio > 1.8 else ""
                        )
                        logger.info(
                            f"  [追踪] 批次{batch_label} 解析: "
                            f"holds={len(holds)} reduces={len(reduces)} sells={len(sells)} "
                            f"| raw {len(raw)} 字符 / max_tokens={tokens} "
                            f"(ratio={ratio:.2f}){truncated_hint}"
                        )
                        parsed_codes = {
                            x.get("code") for x in (holds + reduces + sells)
                            if isinstance(x, dict)
                        }
                        missing_positions = [
                            p for p in batch if p.get("code") not in parsed_codes
                        ]
                        total_parsed = len(holds) + len(reduces) + len(sells)
                        if total_parsed == 0:
                            # 全空且 raw 不空 → 几乎一定是 JSON 不闭合或解析失败
                            logger.warning(
                                f"  [追踪] 批次{batch_label} 三组结果都为空（{len(batch)} 只持仓全部丢失），"
                                f"raw 前300字: {raw[:300]!r}"
                            )
                        elif missing_positions:
                            logger.warning(
                                f"  [追踪] 批次{batch_label} 仅 {total_parsed}/{len(batch)} 只持仓有 AI 推荐，"
                                f"丢失: [{','.join(p.get('code', '') for p in missing_positions)}]"
                                f"{'（疑似 max_tokens 截断）' if ratio > 1.8 else ''}"
                            )

                if missing_positions and len(batch) > 1:
                    retry_groups = _retry_groups(missing_positions)
                    logger.warning(
                        f"  [追踪] 批次{batch_label} 启动缺失补跑："
                        f"{len(missing_positions)} 只 -> {', '.join(str(len(g)) for g in retry_groups)}"
                    )
                    for idx, retry_batch in enumerate(retry_groups, 1):
                        r_holds, r_reduces, r_sells = _run_batch(
                            retry_batch,
                            f"{batch_label}.r{idx}",
                            retry_depth=retry_depth + 1,
                        )
                        holds = _merge_unique(holds, r_holds)
                        reduces = _merge_unique(reduces, r_reduces)
                        sells = _merge_unique(sells, r_sells)

                final_codes = {
                    x.get("code") for x in (holds + reduces + sells)
                    if isinstance(x, dict)
                }
                unresolved = [
                    p.get("code", "") for p in batch
                    if p.get("code") not in final_codes
                ]
                if unresolved:
                    logger.warning(
                        f"  [追踪] 批次{batch_label} 补跑后仍缺失: [{','.join(unresolved)}]"
                    )
                return holds, reduces, sells
            except Exception as e:
                logger.warning(f"  [追踪] 批次{batch_label}失败: {e}")
                return [], [], []

        # 统一按 REVIEW_BATCH_SIZE 分批，不再有"全量单次"分支
        size    = self.REVIEW_BATCH_SIZE
        total_b = (len(open_positions) + size - 1) // size
        for batch_start in range(0, len(open_positions), size):
            holds, reduces, sells = _run_batch(
                open_positions[batch_start: batch_start + size],
                f"{batch_start // size + 1}/{total_b}",
            )
            all_holds.extend(holds)
            all_reduces.extend(reduces)
            all_sells.extend(sells)

        logger.info(
            f"  [追踪] 完成 | "
            f"继续持有:{len(all_holds)} 减仓:{len(all_reduces)} 卖出:{len(all_sells)}"
        )
        return {
            "hold_reviews":           all_holds,
            "reduce_recommendations": all_reduces,
            "sell_recommendations":   all_sells,
        }

    # ──────────────────────────────────────────────────────────
    # 构建文本块
    # ──────────────────────────────────────────────────────────
    def _build_historical_performance(self, tracker) -> str:
        """
        构建"历史交易复盘"文本块，供 AI 在下单/复盘时参考自己过往表现。
        - 聚合统计：胜率、平均收益、最好最差
        - 最近 N 笔已平仓明细：入场理由 + 出场理由 + 收益 + 持有天数
        - 亏损交易重点：列出最差几笔作为"反面教材"
        """
        try:
            stats  = tracker.get_stats() or {}
            closed = tracker.get_closed_positions() or []
        except Exception:
            return "暂无历史交易记录"

        if not closed:
            return "暂无已平仓交易，本次纯新仓推荐"

        lines = []
        lines.append(
            f"累计交易 {stats.get('total_trades', 0)} 笔 | "
            f"胜率 {stats.get('win_rate', 0):.1f}%（{stats.get('win_count', 0)}胜/{stats.get('loss_count', 0)}负） | "
            f"均收益 {stats.get('avg_return', 0):+.2f}% | "
            f"均赢 {stats.get('avg_win', 0):+.2f}%，均亏 {stats.get('avg_loss', 0):+.2f}% | "
            f"最佳 {stats.get('best_trade', 0):+.2f}%，最差 {stats.get('worst_trade', 0):+.2f}% | "
            f"累计收益 {stats.get('total_return', 0):+.2f}%"
        )

        # 最近 10 笔平仓明细（按出场日期倒序）
        recent = sorted(
            closed,
            key=lambda p: (p.get("exit_date") or "", p.get("entry_date") or ""),
            reverse=True,
        )[:10]
        if recent:
            lines.append("")
            lines.append("【最近 10 笔平仓明细】")
            for p in recent:
                pnl    = p.get("realized_pnl") or 0
                tag    = "✓" if pnl > 0 else "✗"
                lines.append(
                    f"{tag} {p.get('name', '')}({p.get('code', '')}) "
                    f"{p.get('entry_date', '')}→{p.get('exit_date', '')} "
                    f"{p.get('days_held', 0)}天 "
                    f"{pnl:+.2f}% [{p.get('position_size', '')}]"
                )
                reason = (p.get("reason") or "")[:60]
                exit_r = (p.get("exit_reason") or "")[:60]
                if reason:
                    lines.append(f"   买入：{reason}")
                if exit_r:
                    lines.append(f"   卖出：{exit_r}")

        # 亏损最大的 5 笔作为"反面教材"
        losses = sorted(
            [p for p in closed if (p.get("realized_pnl") or 0) < 0],
            key=lambda p: p.get("realized_pnl") or 0,
        )[:5]
        if losses:
            lines.append("")
            lines.append("【反面教材：最差 5 笔亏损交易】")
            for p in losses:
                lines.append(
                    f"✗ {p.get('name','')}({p.get('code','')}) "
                    f"亏 {p.get('realized_pnl', 0):+.2f}% "
                    f"持{p.get('days_held', 0)}天 | "
                    f"买入理由:{(p.get('reason') or '')[:40]} | "
                    f"卖出理由:{(p.get('exit_reason') or '')[:40]}"
                )

        return "\n".join(lines)

    def _build_news_summary(self, analyzed_news: List[Dict], n: int = None) -> str:
        n = n or self.MAX_NEWS_IN_PROMPT
        top = sorted(analyzed_news, key=lambda x: x.get("score", 0), reverse=True)[:n]
        lines = []
        for i, news in enumerate(top, 1):
            score  = news.get("score", 0)
            sector = news.get("sector", "")
            brief  = news.get("brief", news.get("title", ""))[:60]
            sent   = news.get("sentiment", "")
            ptime  = news.get("pub_time", "")[:16]
            lines.append(f"{i}. [{sector}|{sent}|{score:.1f}分|{ptime}] {brief}")
        return "\n".join(lines) if lines else "暂无资讯"

    def _build_market_overview(self, market_data: Dict, snapshot: Dict) -> str:
        lines = []
        indices = market_data.get("indices", {})
        for name, v in indices.items():
            lines.append(f"{name}: {v.get('price',0):.2f} ({v.get('change',0):+.2f}%)")
        if snapshot:
            # 统计涨跌比
            up   = sum(1 for v in snapshot.values() if v.get("change_pct", 0) > 0)
            down = sum(1 for v in snapshot.values() if v.get("change_pct", 0) < 0)
            lines.append(f"A股涨跌比: {up}涨 / {down}跌")
        ns = market_data.get("north_south", {})
        if ns:
            lines.append(f"北向资金: {ns.get('north_net_today',0):+.1f}亿")
        return "\n".join(lines) if lines else "行情数据暂缺"

    def select_candidate_codes(self, snapshot: Dict, analyzed_news: List[Dict]) -> List[str]:
        """给 app 层预计算因子用：返回最终会进入候选池 prompt 的代码。"""
        return [code for code, _, _, _ in self._select_stock_candidates(snapshot, analyzed_news)]

    def _select_stock_candidates(self, snapshot: Dict, analyzed_news: List[Dict]) -> List:
        """
        两阶段筛选候选池：
          阶段A（规则粗筛）：按基本面硬指标过滤 + 取大市值前 PRESELECT_POOL 只
                            指标：市值≥20亿、PE 合理（>0 且 <80）、PB<8、非 ST
                            （之所以宽松，因为 AI 那里还会再做精挑）
          阶段B（相关性+市值排序）：在粗筛池内，按"与今日新闻关键词的名称匹配度"
                                优先排序，其次市值，截断到 MAX_STOCKS_IN_PROMPT
        """
        if not snapshot:
            return []

        candidates = []
        for code, info in snapshot.items():
            name = info.get("name", "") or ""
            # 跳过 ST / *ST / 退市类
            upper_name = name.upper()
            if "ST" in upper_name or "退" in name:
                continue
            mkt_cap = info.get("mkt_cap", 0) or 0
            mkt_cap_yi = mkt_cap / 1e8 if mkt_cap > 1e6 else mkt_cap
            if mkt_cap_yi < 20:                    # 小于 20 亿过滤
                continue
            pe_raw = info.get("pe")
            pb_raw = info.get("pb")
            pe = _safe_num(pe_raw)
            pb = _safe_num(pb_raw)
            pe_missing = pe_raw in (None, "", "--", "-") or pe == 0
            pb_missing = pb_raw in (None, "", "--", "-") or pb == 0
            if pe_missing and pb_missing:
                continue
            if not pe_missing and (pe < 0 or pe > 80):   # 亏损 / 估值过高
                continue
            if not pb_missing and (pb < 0 or pb > 8):
                continue
            info["_valuation_missing_count"] = int(pe_missing) + int(pb_missing)
            candidates.append((code, info, mkt_cap_yi))

        if not candidates:
            return []

        # 先按市值降序砍到 PRESELECT_POOL，避免在所有 5000 只上算关键词
        candidates.sort(key=lambda x: x[2], reverse=True)
        candidates = candidates[: self.PRESELECT_POOL]

        # ── 阶段B：相关性 + 市值排序 ──
        hot_keywords = set()
        for news in analyzed_news[:10]:
            title = (news.get("title", "") or "") + (news.get("brief", "") or "")
            for i in range(len(title) - 1):
                hot_keywords.add(title[i:i+2])
                if i + 3 <= len(title):
                    hot_keywords.add(title[i:i+3])

        scored = []
        for code, info, mkt_cap_yi in candidates:
            name = info.get("name", "") or ""
            relevance = sum(1 for kw in hot_keywords if kw in name)
            # 估值缺一项不直接剔除，但排序降权；两项都缺在阶段A已剔除。
            relevance -= int(info.get("_valuation_missing_count") or 0)
            scored.append((code, info, relevance, mkt_cap_yi))
        scored.sort(key=lambda x: (x[2], x[3]), reverse=True)
        return scored[: self.MAX_STOCKS_IN_PROMPT]

    def _build_stock_table(
        self,
        snapshot: Dict,
        analyzed_news: List[Dict],
        factor_map: Dict[str, Dict] = None,
    ) -> str:
        """
        构建候选池表格。相比原来"300 只 + 全量字段"，token 占用约降到 1/3；
        新增结构化因子时只放压缩分数，不把原始资金流/财报明细塞进 prompt。
        """
        selected = self._select_stock_candidates(snapshot, analyzed_news)
        if not selected:
            return "行情数据暂缺" if not snapshot else "暂无行情数据"
        factor_map = factor_map or {}

        # ── 数值精度降级（节省 token）──
        # 价格 2 位小数（保留），其他都 1 位小数；52 周高低改为相对当前价的 % 距离，
        # 比绝对价更省字节也更便于 AI 判断"是否追高/有安全边际"。
        lines = []
        for code, info, _, mkt_cap_yi in selected:
            name     = info.get("name", "") or ""
            price    = info.get("price", 0) or 0
            chg      = info.get("change_pct", 0) or 0
            turnover = info.get("turnover", 0) or 0
            pe       = info.get("pe")
            pb       = info.get("pb")
            pe_num   = _safe_num(pe)
            pb_num   = _safe_num(pb)
            pe_str   = "PE缺" if pe in (None, "", "--", "-") or pe_num == 0 else f"PE{pe_num:.0f}"
            pb_str   = "PB缺" if pb in (None, "", "--", "-") or pb_num == 0 else f"PB{pb_num:.1f}"
            low_52w  = info.get("low_52w", 0) or 0
            high_52w = info.get("high_52w", 0) or 0
            # 相对位置：0% = 在52周低，100% = 在52周高；价格未知时回落到原始数值
            if price > 0 and high_52w > low_52w > 0:
                pos_pct = (price - low_52w) / (high_52w - low_52w) * 100
                pos_str = f"位{pos_pct:.0f}%"
            else:
                pos_str = f"低{low_52w:.1f}/高{high_52w:.1f}"
            lines.append(
                f"{code}|{name}|{price:.2f}|{chg:+.1f}%|{turnover:.1f}%"
                f"|{mkt_cap_yi:.0f}亿|{pe_str}|{pb_str}|{pos_str}"
                f"|{self._factor_brief(factor_map.get(code))}"
            )
        return "\n".join(lines) if lines else "暂无行情数据"

    def _build_positions_detail(self, positions: List[Dict]) -> str:
        lines = []
        for p in positions:
            pnl = p.get("unrealized_pnl", 0)
            lines.append(
                f"{p['name']}({p['code']}) | 买入:{p['entry_price']:.2f} "
                f"现价:{p.get('current_price', p['entry_price']):.2f} "
                f"浮盈:{pnl:+.2f}% | 持{p.get('days_held',0)}天 "
                f"目标:{p['target_price']:.2f} 止损:{p['stop_loss']:.2f} "
                f"| 建仓理由:{p.get('reason','')[:40]}"
            )
        return "\n".join(lines)

    def _build_holding_prices(
        self,
        positions: List[Dict],
        snapshot: Dict,
        factor_map: Dict[str, Dict] = None,
    ) -> str:
        lines = []
        factor_map = factor_map or {}
        for p in positions:
            code = p["code"]
            info = snapshot.get(code, {})
            if info:
                lines.append(
                    f"{p['name']}({code}): 现价{info.get('price',0):.2f} "
                    f"今日{info.get('change_pct',0):+.2f}% "
                    f"换手{info.get('turnover',0):.2f}% "
                    f"{self._factor_brief(factor_map.get(code))}"
                )
        return "\n".join(lines) if lines else "无行情数据"

    @staticmethod
    def _factor_brief(factor: Dict = None) -> str:
        if not factor:
            return "因子缺"
        flags_raw = factor.get("flags_json")
        flags = set()
        if isinstance(flags_raw, list):
            flags = {str(x) for x in flags_raw}
        elif isinstance(flags_raw, str) and flags_raw.strip():
            try:
                parsed_flags = json.loads(flags_raw)
                if isinstance(parsed_flags, list):
                    flags = {str(x) for x in parsed_flags}
            except Exception:
                flags = set()
        bits = []
        if factor.get("technical_score") is not None:
            prefix = "技近" if "technical_close_only" in flags else "技"
            bits.append(f"{prefix}{float(factor['technical_score']):.0f}")
        if "money_flow_missing" in flags:
            bits.append("资缺")
        elif factor.get("money_flow_score") is not None:
            bits.append(f"资{float(factor['money_flow_score']):.0f}")
        if "finance_missing" in flags:
            bits.append("质缺")
        elif factor.get("quality_score") is not None:
            bits.append(f"质{float(factor['quality_score']):.0f}")
        if factor.get("composite_score") is not None:
            bits.append(f"综{float(factor['composite_score']):.0f}")
        return "/".join(bits) if bits else "因子缺"

    # ──────────────────────────────────────────────────────────
    # LLM调用（带超时 + 指数退避重试）
    # ──────────────────────────────────────────────────────────
    def _call_llm(
        self,
        prompt: str,
        max_tokens: int = 2000,
        *,
        system: str = None,
        stage: str = "",
    ) -> str:
        """
        新增 system 参数（方案1）：固定规则放 system，命中 prompt cache。
        Anthropic 风格的 ephemeral cache_control 通过 extra_body 透传到中转网关；
        OpenAI 风格的 prefix cache 直接靠 messages 顺序生效。
        B2：所有 token / retry / cache 参数已在 __init__ 锁进 self.xxx。
        """
        import openai
        tokens   = max(max_tokens, self.max_tokens)
        # 动态超时：token越多服务器处理越久
        timeout  = 60 if tokens <= 2000 else (90 if tokens <= 4000 else 150)
        retry_max  = self.retry_max
        base_wait  = self.retry_base_wait
        usage_source = "StockRecommender._call_llm"
        usage_stage = stage or "unknown"

        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        extra_body = None
        if system and self.cache_enabled:
            extra_body = {
                "system": [
                    {"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}
                ]
            }

        for attempt in range(retry_max + 1):
            try:
                from utils.ai_usage import ensure_budget_available, record_usage
                ensure_budget_available(
                    int((len(prompt) + len(system or "")) / 2) + int(tokens or 0),
                    source=f"{usage_source}:{usage_stage}",
                )
                kwargs = dict(
                    model=self.model,
                    max_tokens=tokens,
                    messages=messages,
                    timeout=timeout,
                )
                if extra_body:
                    kwargs["extra_body"] = extra_body
                response = self.client.chat.completions.create(**kwargs)
                choice = response.choices[0]
                result = choice.message.content or ""
                # 诊断信号：finish_reason 和 token 用量
                finish = getattr(choice, "finish_reason", None)
                usage  = getattr(response, "usage", None)
                prompt_t = getattr(usage, "prompt_tokens", None) if usage else None
                comp_t = getattr(usage, "completion_tokens", None) if usage else None
                total_t = getattr(usage, "total_tokens", None) if usage else None
                record_usage(
                    source=usage_source,
                    stage=usage_stage,
                    model=self.model,
                    prompt_chars=len(prompt) + len(system or ""),
                    max_tokens=tokens,
                    prompt_tokens=prompt_t,
                    completion_tokens=comp_t,
                    total_tokens=total_t,
                    finish_reason=finish or "",
                )
                # 空响应处理：DeepSeek 等网关偶发返回 HTTP 200 + content="".
                # finish_reason='stop' 但内容为空 → 视为可重试（重试通常立即恢复）
                if not result.strip():
                    if attempt < retry_max:
                        wait = base_wait + attempt * 2
                        logger.warning(
                            f"  [LLM] 空响应（finish_reason={finish}, "
                            f"completion_tokens={comp_t}），{wait:.0f}s 后重试 "
                            f"({attempt+1}/{retry_max})"
                        )
                        time.sleep(wait)
                        continue
                    else:
                        logger.error(
                            f"  [LLM] 空响应已达最大重试次数（finish_reason={finish}, "
                            f"completion_tokens={comp_t}），放弃"
                        )
                        return ""
                # 正常路径：记录 finish_reason 帮助识别截断
                if finish == "length":
                    logger.warning(
                        f"  [LLM] 输出被截断 finish_reason=length "
                        f"completion_tokens={comp_t} / max_tokens={tokens}"
                    )
                time.sleep(self.request_interval)  # B2：实例锁定
                return result

            except openai.RateLimitError:
                wait = base_wait * (2 ** attempt)
                if attempt < retry_max:
                    logger.warning(f"  [LLM] 429限频，{wait:.0f}s后重试({attempt+1}/{retry_max})")
                    time.sleep(wait)
                else:
                    raise

            except (openai.InternalServerError, openai.APIConnectionError,
                    openai.APITimeoutError) as e:
                wait = base_wait * (2 ** attempt) + 5
                err  = str(e)
                tag  = "524超时" if "524" in err else ("断连" if "disconnected" in err.lower() else "API错误")
                if attempt < retry_max:
                    logger.warning(f"  [LLM] {tag}，{wait:.0f}s后重试({attempt+1}/{retry_max})")
                    time.sleep(wait)
                else:
                    raise

            except Exception as e:
                err = str(e).lower()
                is_net = any(k in err for k in ["connection","timeout","524","disconnected","reset","ssl"])
                wait   = base_wait * (2 ** attempt)
                if is_net and attempt < retry_max:
                    logger.warning(f"  [LLM] 网络异常({type(e).__name__})，{wait:.0f}s后重试({attempt+1}/{retry_max})")
                    time.sleep(wait)
                else:
                    raise

    def _safe_json(self, text: str, default: Any) -> Any:
        """E2 收口：买入/持仓评估都返回对象，prefer='object'。"""
        from utils.json_parser import safe_json
        return safe_json(text, default, prefer="object")
