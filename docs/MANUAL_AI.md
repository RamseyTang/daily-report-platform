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
| live_advice / phase_c / stock_analysis / round_report / scoring_resolution | 对应模式为 manual 时 | 按需 |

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
