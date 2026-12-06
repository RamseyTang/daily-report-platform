# 机器可判定交易条件语法（fail-closed）

本文档只描述条件文本的机器可读范围与尚未开放执行的类别，**不改变**任何 `strategy.*` 参数、数值阈值、holdout 或选股门槛。

单一真源：`backend/app/services/condition_grammar.py`。解析器（`trigger_monitor` / `short_strategy.apply_exit_rules`）和生成器（`quant_topn` / `pullback_plan` / AI 提示词）都必须从该模块导入模式、规范化、拆分和 builder，避免两端漂移。

原则：任何子句只要不符合受支持语法，整条规则都不执行。解析失败写入 `backend/data/trigger_parse_failures.jsonl`（记录本身不发通知，也不改规则语义）。`thesis_invalidation` 永远只给人看，不进入自动执行，也不与 `invalidate_condition` 混用。

## Tier 1（当前可执行）

### 收盘执行（仅 `short_strategy.apply_exit_rules` 在收盘判定）

| 受支持写法 | 内部 kind | 判定（已有语义，不新增阈值） | 所需已有特征 |
| --- | --- | --- | --- |
| 收盘跌破MA20 / 收盘低于MA20 / 收盘价跌破MA20 | `ma20_break` | `close < ma20`；仍受 `strategy.exit_on_ma20_break` 开关约束 | `ma20` |
| 收盘跌破MA10 | `ma10_break` | `close < ma10`；特征缺失则不触发 | `ma10`（已有） |
| 收盘跌破MA60 | `ma60_break` | `close < ma60`；特征缺失则不触发 | `ma60`（已有） |
| MA20拐头 / MA20拐头向下 | `ma20_turn` | `ma20 < ma20_prev5`；仍受 `exit_on_ma20_break` 约束 | `ma20`, `ma20_prev5` |
| 出现利空（≥N）即取消（可用 ≥ 或 >=，括号全角/半角，N 后可加“分”） | `negative_news` | 使用子句里写明的 N；无数字的「出现利空即取消」不受理 | 已有新闻评分 |
| 持有满N个交易日 / 持有满N日 / 最长持有N个交易日 | `holding_days` | `days_held >= N`（N 为正整数，必须写明） | 已有持仓天数 |
| 收盘跌破N元 / 收盘跌破N元止损 / 收盘价≤N元 / 收盘价<=N元 / 收盘价低于N元 | `close_price` | **严格** `close < N`（保持既有比较严格性，即使文本是 ≤） | 收盘价 |

`MA10拐头` 不受理：`price_features` 没有与 `ma20_prev5` 对等的 MA10 前值特征，不发明新特征。

### 盘中执行（只拓宽文本形式，沿用既有 `_condition_hit` 语义）

跌破N元、现价跌破/低于/≤/<=N元、`price<=N`、`price>=N`、价格<=N、现价高于N元、站上N元、突破N元、涨幅超过N%、跌幅超过N%、量比低于/高于N、MACD金叉/转强/翻红、MACD死叉、KDJ金叉、KDJ死叉、RSI超买/超卖/健康区间/高于N/低于N、连续N分钟不破/站稳N元。

死叉是金叉的精确镜像，使用同一因子字段、同一缺失行为（`parsed=True, hit=False`，理由为因子缺失）：

- MACD死叉：`macd < signal` 且 `hist < 0`
- KDJ死叉：`k < d` 且 `j <= k`

### 比较同义语（不是逻辑或）

在按「或 / 或者」拆分子句之前，先把两侧比较动词共用同一个数字的「或」当作同义语：低于或跌破N元、高于或达到N元、达到或高于N元、低于或等于N元、高于或等于N元、站上或高于N元。两个完整子句之间的真正逻辑或，以及失效条件下的「、」「；」「;」拆分，保持不变。

## Tier 2（只做规范归类与清单，不接线执行）

下列类别可以识别并计入报表/dry-run，但保持 fail-closed，**不会**自动触发：

- 相对成本/高点的百分比：亏损超过N%、较买入价下跌N%、从最高点回撤N%
- 涨停 / 跌停 / 涨停打开
- 跌破前低
- 成交额放大、放量下跌、放量跌破N元（混合条件）
- 连续N日、N日内
- 次日低开 / 次日开盘…
- 收盘不能收复N元
- 跌破N日线（仅当另行批准时才可映射到均线）
- 把「收盘价低于N元」改成盘中即时判定（当前已按收盘 `close_price` 处理；若改回盘中需单独批准）
- 出现利空即取消（没有数字；不得悄悄套用默认阈值）

具体出现次数与例子以只读 dry-run（`backend/scripts/dryrun_condition_reeval.py`）在本次修复报告中的统计为准。

## Tier 3（设计上保持人工）

市场 / 板块 / 指数 / 商品条件，以及事件/基本面叙事（公告、政策、订单、业绩、催化、证伪等）。`thesis_invalidation` 是给人复核的自由文本，不得解析执行，也不得在 `invalidate_condition` 为空时被 `apply_exit_rules` 悄悄拿来当退出条件（只会记一条审计日志并跳过）。

## 生成与准入

- `quant_topn` / `short_strategy.pullback_plan` 必须用共享 builder 生成 `invalidate_condition`，并在构建时做 `generated_condition_issue(text) == ""` 自检；失败则记日志并跳过该候选，不向生产循环抛异常。
- AI 路径在准入（`manual_ai_preopen`、`pipeline_service`）沿用 `candidate_automation_issue`；失败原因会附带上述受支持语法提示，仍然 fail-closed 并记日志。
- 提示词（`manual_ai_service.invalidation_rule`、`stock_recommender`）中的语法说明由 `supported_grammar_prompt_block()` 生成，避免与解析器漂移。
- 可选结构化字段 `invalidate_rules`（`[{type, params}, ...]`）可由 builder 渲染为展示文本；历史纯文本仍然有效，不做数据迁移，不改写已存记录。

## 不要在未单独批准时做的事

- 让 `blocked` 不再粘性，或自动重评 blocked 候选（即使 `retryable=True`）。当前监控只处理 `watching` / `price_deviated`。被阻塞项的合规恢复路径仍是 Phase-B `candidate_reviews` 的 keep/upgrade（`pipeline_service` 约 637–720 行）。
- 为 Tier 2 接上执行语义。
- 给「出现利空即取消」填一个默认阈值。
- 改任何数值阈值、`strategy.*`、holdout、最大百分比卖出规则、账本对账，或 11 月 6 日盘前失败相关逻辑。

## 只读核对

```text
python backend/scripts/dryrun_condition_reeval.py backend/legacy/data/positions.json --since 2026-10-20 --no-audit
```

脚本以只读方式打开 `positions.json`（`rb`），在内存深拷贝上工作，不调用任何会写回 tracker 的方法，不导入/打开生产数据库，不发通知。横幅为：`READ-ONLY: no positions.json write, no DB, no notification`。
