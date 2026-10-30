# AGENTS.md（维护者须知）

目标：用新闻+行情选出 1-10 日短线候选，模拟盘验证，追求稳定正超额。非投资建议。

## 每日流程
1. Phase A：采集新闻 -> 预筛（去重/降噪，≤300 条）-> 打分
   - `ai_mode.pipeline_main=manual`：生成精简 pipeline_scoring 任务，人工/助手打分后提交
   - `=api`：自动 LLM 打分（需 `DRP_PAID_LLM_ENABLED=1`）
2. Phase B：行情快照 -> 因子 -> `admission.mode=quant_topn` 每日 Top5（规则生成，不调 LLM）
3. 待触发池按回踩规则模拟成交；止损 -6%

## 手动通道
`backend/scripts/manual_ai.py list|dump|check|submit|new-run|continue`，详见 docs/MANUAL_AI.md

## 安全开关
- `trading.mode=paper`；实盘自动执行暂停
- 钉钉：`DRP_NOTIFICATIONS_ENABLED=1` 才发
- 付费 LLM：`DRP_PAID_LLM_ENABLED=1` 才调用
- 密钥只放 `backend/.env`，不进数据库和 git
- `process.legacy_manual_gates=off`，`data_gaps.mode=downweight`

## 规则
- 新增过滤/门禁前先用回测证明有效
- 小步提交；`pytest` 通过才合并
- 状态写 STATUS.md（≤1 页），旧文档在 docs/archive/
