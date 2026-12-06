# AGENTS.md（维护者须知）

目标：用新闻+行情选出 1-10 日短线候选，模拟盘验证，追求稳定正超额。非投资建议。

## 每日流程
1. Phase A：采集新闻 -> 预筛（去重/降噪，≤300 条）-> 打分
   - 只用手动分析：生成精简 pipeline_scoring 任务，人工/助手打分后提交
   - 不使用任何付费 LLM API（项目永久决定，2026-10-30）
2. Phase B：行情快照 -> 因子 -> `admission.mode=quant_topn` 每日 Top5（规则生成，不调 LLM）
3. 待触发池按顺势回撤规则模拟成交（strategy.entry_mode=pullback_ma）：MA10×1.01 限价、有效5个交易日；单票10%、最多5只、同行业≤2；环境不利最多2槽（持仓+待买）。离场：每日收盘评估收盘止损、MA20与利空等非时间条件；纯 holding_days 条款不触发退出，无新增强制时间上限，S5 的 15 日上限不适用于正式持仓。收盘只排队，按下一交易日官方开盘价补记；盘中保险与队列互斥。移动止盈关闭。实际参数以 system_config 的 strategy.* 为准。
4. 回测：`backend/scripts/backtest_walkforward.py`、`backtest_limit_entry.py`，输出 backend/reports/backtest/（不进 git）

## 手动通道
`backend/scripts/manual_ai.py list|dump|check|submit|new-run|continue`，详见 docs/MANUAL_AI.md

## 安全开关
- `trading.mode=paper`；实盘自动执行暂停
- 钉钉：`DRP_NOTIFICATIONS_ENABLED=1` 才发
- 付费 LLM：永久停用。所有 ai_mode 默认且强制 manual；不要设置 `DRP_PAID_LLM_ENABLED`，不要换 key
- 模拟盘模式下不生成实盘 AI 建议（不建任务、不调 LLM）
- 密钥只放 `backend/.env`，不进数据库和 git
- `process.legacy_manual_gates=off`，`data_gaps.mode=downweight`

## 数据真源（2026-10-31 p7）
- 持仓/待买池/待卖：`backend/legacy/data/positions.json` 是唯一真源；DB `positions` 仅为镜像；DB `watchlist` 表已退役（0 行，不删表）。一致性检查：`backend\\.venv\\Scripts\\python.exe backend\\scripts\\audit_positions_consistency.py`（只读）
- 新闻源开关：以 `system_config` 的 `news.*` 为准；`legacy/config.py` 与 `config_service` 默认值只是兜底
- 归因：新写入的手动 outcome 记为 `manual/grok`；历史 `manual/codex` 行保持原样
- CLI（`scripts/manual_ai.py`）运行的 pipeline 现在也写 `task_logs`

## 规则
- 新增过滤/门禁前先用回测证明有效
- 小步提交；`pytest` 通过才合并
- 状态写 STATUS.md（≤1 页），旧文档在 docs/archive/
