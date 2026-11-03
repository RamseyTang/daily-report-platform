# 手动 AI 通道（manual_ai）

## 开关
- 项目永久只用手动分析：`ai_mode.*` 默认 `manual`，且付费 LLM 开关关闭时 `get_ai_mode` 一律返回 manual（数据库残留 api 也不生效）
- 不使用任何付费 LLM API，不换 key；`DRP_PAID_LLM_ENABLED` 不要设置
- 模拟盘（`trading.mode=paper`）下跳过实盘 AI 建议
- API：`GET/PUT /api/manual-ai/modes`
- `manual_ai.lean_scoring=on`：使用精简输入/输出（off 恢复旧的大包）
- `process.legacy_manual_gates=off`：哈希收据/交接/独立复核/上下文守卫不再阻断（代码保留，设 on 恢复）

## 任务类型
| 类型 | 何时产生 | 量化模式下 |
|---|---|---|
| pipeline_scoring | Phase A 新闻打分 | 主要人工任务 |
| pipeline_decision | B3 综合报告 | 不再产生（规则生成） |
| live_advice | 对应模式为 manual 且非 paper | paper 模式跳过 |
| phase_c | Phase B/`continue` 完成后自动；也可 UI/CLI 手动 | 每交易日下午应有 |
| stock_analysis / round_report / scoring_resolution | 对应模式为 manual 时 | 按需 |

## 流程（一次 run）
1. `python scripts/manual_ai.py new-run`（离线复用最新 run 的新闻缓存）或正常采集/`POST /api/pipeline/run`
   - 注意：/pipeline/run 会先清理当天数据
2. Phase A：采集 -> 预筛（基础 `news.prefilter_max_items`=300，必保留重大事件多时自动提高到最多 `news.prefilter_hard_cap`=500）-> 创建 pipeline_scoring 任务
   - run 变为 `paused`
   - 被筛掉的新闻存为缓存 `prefilter_dropped`（规则 2 分）
3. `list`，然后 `dump TASK_ID`，得到 `backend/manual_io/task_<id>_input.json`
4. 打分，写 result.json；`check TASK_ID result.json` 校验
5. `submit TASK_ID result.json`：校验，然后 submit + apply
   - 写入 analyzed_news（含被筛新闻）
   - 缓存 phase_a_done；run 状态 paused / after_news_scoring
   - 不推送钉钉
6. `continue RUN_ID`：执行 Phase B（行情、因子、quant_topn Top5、模拟盘待触发池）。2026-10-30 起为顺势回撤：先复核旧待买单（按最新 MA10 重算限价，趋势破坏/利空归档），再按 趋势+MACD+防追高+利空否决 选候选，买入价=MA10×1.01、有效 5 个交易日；行情不在上升趋势时可能 0 只入池，属正常。命令不变
   - 不调用 LLM，不发钉钉



## 收盘复盘 Phase C（下午分析后自动）

- 触发时机：每个交易日 **Phase B / `continue` 完成后**自动调用 `ensure_post_close_phase_c_task`（幂等）。
  - paper + quant_topn 路径：Phase B 直接 `completed` 后创建 `phase_c` 手动任务。
  - 若仍走手动 `live_advice`：在 `finalize_manual_pipeline_after_live_advice` 收尾时创建。
- 幂等规则：同日已有 `daily_retrospects`、或已有 pending/active `phase_c`、或数据质量不达标 → 跳过，**不阻断**空池日 Phase B。
- 手动补建：`python scripts/manual_ai.py phase-c [YYYY-MM-DD]`（等价 UI「推荐复盘」生成 / `POST /api/pipeline/phase-c`）。
- 模式：`ai_mode.phase_c=manual`；禁止付费 LLM。Javis 对任务 dump → 写结果 → submit/apply 后写入 `daily_retrospects`。
- 钉钉：复盘任务应用时按通知配置推送；演练请 `--no-push`。不要发测试推送。

API 等价：
- `GET /api/manual-ai/tasks`
- `GET /api/manual-ai/tasks/{id}/input-pack`
- `PUT /api/manual-ai/tasks/{id}/submit`，body `{"output":...}`
- `POST /api/manual-ai/tasks/{id}/apply?push_dingtalk=false`
- `POST /api/pipeline/continue`

## 输入格式（lean）
`{run_id, task_type, lean:true, count, prefilter:{raw,kept,dropped,reasons}, scoring_config, output_schema, news:[{i,t,c,s,p}]}`

| 字段 | 含义 |
|---|---|
| i | 序号 |
| t | 标题（≤120 字） |
| c | 正文（≤200 字） |
| s | 来源 |
| p | 时间 |

300 条约 100KB。

## 输出格式
```json
{"default_score": 3,
 "items": [{"i": 0, "s": 8.5, "sec": "半导体", "snt": "利好", "b": "某公司获大额订单"},
           {"i": 7, "s": 6.8}]}
```
- 只列值得关注的新闻；其余用 default_score
- `i` 唯一，范围 0..count-1；`s` 取 0..10
- 可选字段：sec 板块、snt 利好/利空/中性、b 摘要、op 操作建议、r 风险
- 阈值：≥8 高价值，≥6.5 中价值
- 旧完整格式（index/score/...，需全覆盖）仍兼容

## 校验与写回
`expand_lean_output` 先展开，再做旧校验（`normalize_items` 要求每个序号恰好一次），然后：
- `persist_blocks` 写入 analyzed_news
- 缓存 analyzed_news 与 phase_a_done
- run 状态改为 paused

失败时任务为 failed，可修正后重新 submit。

## 供应链卡点字段（可选，Serenity 思路）

精简格式每条可额外给出两个**可选**字段，旧格式/不填完全兼容：

| 字段 | 展开为 | 含义 |
|---|---|---|
| `ch` | `supply_chain` | 新闻冲击的产业链节点，`chain/node`，取自 `backend/data/supply_chain/chains.yaml`，如 `ai_compute/hbm`、`optical/optical_chip` |
| `up` | `supply_chain_codes` | 你判断的**真正受益的卡点供应商**，6 位代码列表，如 `["688347"]`（权重 0.8） |

不填时系统按地图自动传导：直接点名 1.0 ／ 同节点同行 0.5 ／ 上游卡点（choke≥3）0.7 ／ 其他上游 0.35 ／ 下游 0.4，每多隔一层 ×0.8；利空同样传导（用于否决与离场）。

**怎么找卡点（打分时 30 秒自问）**
1. 这条新闻的需求/供给冲击落在哪个节点？（如“某云厂商加大资本开支”→ `ai_compute/server` 或 `ai_compute/gpu`）
2. 往上游走：哪一层**供应商最少、扩产最难（设备/良率/资质）、认证周期最长、不可替代**？那一层就是卡点（地图里 choke 4-5）。
3. 卡点里是否有市场尚未充分定价的中小市值公司？有则写进 `up`。
4. 只是概念沾边、无实质订单/产能约束的，不要写 `up`；利空新闻同理写出受损卡点。

示例：`{"i": 3, "s": 8, "snt": "利好", "b": "北美云厂商上调资本开支", "ch": "ai_compute/gpu", "up": ["600183"]}`

> 截至 2026-10-30 回测：供应链传导在 OOS 未提升收益，`strategy.supply_chain` 默认 **off**；填写这两个字段只会被记录（scoring_metadata），不影响当前选股，直到开关打开。


## p6 严格打分流程（2026-10-31 起生效；与上文冲突处以本节为准）

### 打分要求（submit 会强制校验）
- **重点条目逐条打分（用户 10-31 确认，不要求全部逐条）**：`dump` 输出的 `must_score` 列表里的条目必须在 `items` 里显式列出，`s`、`snt`、`b` 必填。
  must_score = 标题/摘要命中重要或利空关键词（亏损、转亏、预减、减持、冻结、问询函、立案、重整、退市、质押、违约、处罚、诉讼、预增、大增、扭亏、增持、回购、中标、重大合同、重组、并购、收购、停牌、业绩预告、净利润、制裁、事故等），或提到持仓 / 自选 / 待买池股票（名称或代码）。
  其余例行新闻可以不列，统一用 `default_score`（不得高于 4，情绪自动记为 中性）。凡是列出的条目同样必须写 `snt` 和具体 `b`。
- **情绪标签只有四个**：`利好 / 利空 / 中性 / 风险`（英文 positive/negative、正面/负面、偏空 等已知别名会自动规范化并保留原值到 `sentiment_raw`；未知写法直接拒绝）。
  `利空` 与 `风险` 都会触发一票否决和离场；亏损、由盈转亏、减持、冻结、问询、立案、重整、退市风险等必须标 `利空` 或 `风险`。
- **评分规则（rubric，dump 时附在输入里）**：s = 10 × Σ(维度 0-1 × 权重)
  影响面 30%、确定性 25%、时效性 20%、可操作性 15%、稀缺性 10%；≥8 高价值，6.5–8 中价值。
  数据库 `scoring.*` 权重已同步为 0.30/0.25/0.20/0.15/0.10。
- **理由**：`b` 写具体原因（公司/板块 + 为什么），禁止同一句套话批量填写，禁止只复制标题。

### check 报告（`scripts/manual_ai.py check TASK RESULT.json`）
真实显式覆盖（显式打分条数/总数）、兜底条数、must_score 条数与缺失、缺理由、缺情绪、模板化理由（同一理由 ≥3 次）、复制标题、分数分布、情绪分布（只统计显式条目）。
以下任一项即不通过（退出码 2）：must_score 有条目未列出、显式条目缺理由或缺情绪、有模板化理由、同一分值占显式条目 >50%（≥30 条时）、default_score >4。
覆盖率本身低于 100% 不算问题，只是如实报告。

### submit / continue 守卫
- `submit` 不通过校验时拒绝；同一交易日提交与已提交过的**完全相同**的打分结果（不同 run）也拒绝。
- `continue` 在以下情况拒绝：同一交易日已用同一份打分结果跑过 Phase B；提交打分后 `strategy./scoring./admission./manual_ai./news.prefilter/trading.` 配置有改动。
- 确需放行：命令末尾加 `--force "原因"`；原因写入 `backend/manual_io/force_log.jsonl` 和日志；`run_guard` 表记录每个 run 的配置哈希与打分哈希。
- 测试或补跑时一律加 `--no-push`，不发钉钉。

### 预筛（召回优先）
- 被“低优先级 / 超上限 / 例行公告”丢弃、但标题命中重要词（亏损、由盈转亏、减持、冻结、问询函、立案、重整、退市、质押、违约、预增、大增、扭亏、增持、回购、中标、处罚、诉讼…）的新闻，以 R 层送去逐条打分，不再按 2 分兜底。
- 同一公司的业绩新闻只有同比数字一致时才合并；“第三季度 vs 前三季度”这类不同口径各自保留。
- 预筛前的全集保存在阶段缓存 `raw_news_full`，`new-run --from-run` 优先使用它。
- 以 run 170 的 3965 条为例（只读试算）：保留从 472 条增加到 575 条（召回兜底 92 条 + 不再误合并的业绩 11 条）。

### 模拟盘与回测口径（p6 对齐）
- 均线/ATR/涨幅/20 日高点使用前复权价（与回测同一算法 `app/services/price_adjust.py`）。
- 盘中 -8% 保险止损：触价即卖，不做连续确认；其他自动止损仍需确认。买入当日不卖（T+1），收盘离场判定也从买入次日开始。
- 收盘缺快照价时回退到持仓存储价，并写 WARNING 日志。
- 回测 `scripts/backtest_p6_honest.py`：挂单期间收盘<MA20 / MA20 拐头 / 新利空 取消；仓位槽位按“持仓 + 未成交挂单”计；持有满 5 个交易日（买入日后第 5 个交易日收盘）。结果：`backend/reports/backtest/p6_honest_backtest.json`。

### 干净留出期（holdout）
- 2026-04 至 10 月的新闻打分标准不一致（4/28–5/31 几乎全部 ≥6.5、run 151/152 模板化、158–162 情绪标签混乱），
  且 5/2 槽位、宽度 45%、盘中 -8% 是在看过 2026-07–10 结果后选定的，**这段不能再当样本外**。
- **从 2026-11-02（含）起**，只用本节严格流程打分的数据作为干净留出期；在留出期累计 ≥30 笔模拟交易之前，不再调整策略参数。

﻿## p8 补强（2026-11-03，新闻采集/打分流程；不改策略参数）

### 1) must_score / 政策 must_keep 禁止静默兜底
- `must_score` = 重要/利空关键词 ∪ **政策类 must_keep（prefilter hits 含 policy）** ∪ 持仓/自选/待买命中
- `check` 若缺任一 must 条目 → 退出码 2，并写 `task_logs` WARNING；`submit` 拒绝，除非 `--force "原因"`（记入 force_log）
- 不可用 `default_score`（≤4/中性）静默代替 must 条目

### 2) 采集窗口连续（根因修复）
- 根因：窗口曾锚定「上一 completed run 的 started_at」。166–170 为 `new-run` 复用早盘缓存（新闻止于 10-30 07:54）却在晚间 started_at，导致 171 从约 19:41 起采，漏掉 10-30 08:00–20:12
- 现：`news_collection_cursor` 持久化上次成功采集的 `window_end`；下次从该时刻减 30 分钟起采（重叠+去重）。无 cursor 时回退旧逻辑
- 仅真实 `collect` 推进 cursor；`new-run --from-run` 不推进

### 3) 政策 → 受益板块（默认仅报告）
- 透明关键词表：`app/services/policy_beneficiary.py`（互换便利/回购增持再贷款/座谈会+资本市场/平准/汇金/稳市/印花税/两融等 → 券商/证券/非银金融/保险/金融科技）
- `dump` 对命中条目加 `bsec` 提示；输出可带 `bsec`；写入 `scoring_metadata_json.beneficiary_sectors`
- 配置 `news.policy_beneficiary_affects_selection` 默认 off：不改 `AnalyzedNews.sector` 主值，不影响 Phase B 选股；on 时才把受益板块拼进 sector 供聚合/观察

### 4) 交易日 08:30 盘前政策打分 + 同规则推荐入库

命令序列（供定时助手/routine 照做；排练务必加 `--no-push`）：

1. `cd backend`
2. `.venv\Scripts\python.exe scripts\manual_ai.py preopen --no-push`
3. `.venv\Scripts\python.exe scripts\manual_ai.py dump TASK_ID`
4. 人工打分得到 RESULT.json
5. `.venv\Scripts\python.exe scripts\manual_ai.py check TASK_ID RESULT.json`
6. `.venv\Scripts\python.exe scripts\manual_ai.py submit TASK_ID RESULT.json --no-push`（正式推送时去掉 `--no-push`，且需 `DRP_NOTIFICATIONS_ENABLED=1`）

说明：
- `submit` 后：先记 `run_guard.phase=preopen_scored`，再跑 **Phase-B 同规则** 的观望/待买池更新（`preopen_recs`）
- 行情只用 **上一交易日收盘**（`pipeline_market_date`，盘前 <09:15 → 前一交易日 DB 快照）；**不追今日开盘缺口**，不调实时行情补历史
- 入场规则与收盘 Phase B 相同（holdout 期间不改参数）：regime slots、MA 过滤、MA10×1.01 限价、利空否决（含刚提交的分）；不发明更松规则
- 钉钉 + `manual_io/preopen_recs_RUN.json` + `preopen_push_preview_RUN.md` 列出新推荐：代码、买入限价、有效至、止损，并注明「基于上一交易日收盘」
- **不占**收盘 `run_guard` 的 `scored`/`phase_b`；盘前守卫是 `preopen_scored` / `preopen_recs`
- 收盘流程：同日 preopen 已打分标题去重保留原分；待买池按 code 去重，不会因盘前已入库而双重买入；收盘会 `refresh_pullback_watchlist` 按最新收盘重算限价
- 非交易日拒绝；策略参数仍处 2026-11-02 起 holdout，禁止 retune
