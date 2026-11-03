# A股每日资讯 · 短线候选平台（模拟盘）

用新闻 + 行情选出 1–10 日短线候选，在**模拟盘**验证，目标是稳定正超额。非投资建议。
现状与参数以 `STATUS.md` 为准，维护规则见 `AGENTS.md`，手动打分流程见 `docs/MANUAL_AI.md`。旧版（付费 LLM 时代）README 已归档到 `docs/archive/2026-10-legacy-readme/`。

## 安全开关（不要改）
- `trading.mode=paper`；实盘自动执行暂停（`live_accounts.auto_execution_paused=1`）
- 付费 LLM 永久停用：所有 `ai_mode.*` 强制 manual（`app/services/llm_guard.py`）；不要设置 `DRP_PAID_LLM_ENABLED`
- 钉钉仅在 `DRP_NOTIFICATIONS_ENABLED=1` 时发送；CLI 加 `--no-push` 可临时关闭

## 每日流程
1. **Phase A**：新闻采集（开关以 `system_config` 的 `news.*` 为准）→ 规则预筛/去重（≤300 条，`app/services/news_prefilter.py`）→ 生成精简手动打分任务 → 人工/助手打分后提交（`backend/scripts/manual_ai.py`）
2. **Phase B**：行情快照与因子 → `admission.mode=quant_topn` 每日 Top5（同行业≤2）→ 顺势回撤入场 `strategy.entry_mode=pullback_ma`（MA10×1.01 限价，5 个交易日有效）→ 大盘环境 `strategy.regime_filter=slots`（有利 5 仓 / 不利 2 仓）
3. **盘中**：`trigger_monitor` 按待买池模拟成交；离场为收盘 -6% 止损、盘中 -8% 保险止损、破 MA20/MA20 拐头、新利空、持有 5 日到期
4. **Phase C**：收盘复盘（Phase B/`continue` 后自动创建手动任务，也可 UI/CLI），写 `daily_retrospects`

## 目录
- `backend/app`：FastAPI（api / services / models）；`backend/legacy`：采集器、持仓 tracker（`legacy/data/positions.json` 为持仓唯一真源）、钉钉
- `backend/scripts`：手动 AI CLI、回测（`backtest_*.py`）、审计脚本
- `frontend`：Vue3 + Element Plus 控制台
- `windows/`：`setup.ps1` / `start.ps1` / `stop.ps1` / `supervise.ps1`（计划任务常驻）
- `docs/`：`MANUAL_AI.md`、`RESEARCH_BOUNDARY.md`、`archive/`

## 启动（Windows）
```powershell
.\windows\setup.ps1      # 首次
.\windows\start.ps1      # 前端 http://127.0.0.1:5173 ，后端 http://127.0.0.1:8000/api/health
```
`start.ps1` 默认开启 trigger monitor、日K 同步、因子预热、research observer；当前生效值见 `/api/health` 的 `runtime_flags`。

## 配置
- 密钥只放 `backend/.env`（不进 git、不进数据库）；`ADMIN_TOKEN` 保护写类接口，前端用 `localStorage.admin_token` 携带
- 策略参数在 `system_config` 的 `strategy.*`；改动前先回测证明有效，并用 `backend/scripts/takeover/rollback_config.py --tag <tag>` 保留回滚

## 回测
`backend/scripts/backtest_multihorizon.py`、`backtest_walkforward.py`（输出到 `backend/reports/backtest/`，不进 git）
