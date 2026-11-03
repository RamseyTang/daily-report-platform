# 模拟实盘（paper）操作说明

更新：2026-11-03（Asia/Shanghai）

## 机制

| 层 | 作用 | 关键开关/文件 |
|---|---|---|
| 交易模式 | 阻断实盘自动下单与 live advice LLM | `system_config.trading.mode=paper`（`app/services/trading_mode.py`） |
| 实盘自动执行 | 双重保险，默认暂停 | `live_accounts.auto_execution_paused=1` |
| 策略模拟成交 | 待买池按规则成交、止损待卖 | `trigger_monitor` + `backend/legacy/data/positions.json` |
| 实盘模块账户 | 本金/现金/持仓账面（手动下单可用；paper 下自动执行仍阻断） | `live_accounts` id=1，`/api/live-trading/*` |
| 名义本金与目标 | 20 万起点与收益志向（非策略参数） | `paper.notional_capital` / `paper.goals` / `paper.sim_epoch` |
| 权益日记 | 每日权益快照 | `backend/legacy/data/paper_equity_journal.json` |
| 收盘复盘 | Phase B 后幂等排队 | `ensure_post_close_phase_c_task` |

## 当前纪元（2026-11-03 起）

- 起始本金：200,000 CNY
- 当前：空仓（open/watchlist/pending_sells = 0）；live holdings/trades = 0
- Holdout：自 2026-11-02 起约 30 笔模拟成交前 **不调整** strategy.* 入场/环境/离场参数
- 目标：起码赚回订阅费；最好年化约 20%（志向，不改参）

## Javis 每日操作

1. **盘前**：按既有 preopen 流程打分；达标才入观望/回撤待买（不追高、不放宽阈值）
2. **盘中**：确认 `runtime_flags.trigger_monitor=true`；成交写入 `positions.json`
3. **收盘后**：Phase B/`continue` 完成后应自动有 Phase C；用 `manual_ai.py dump <task_id>` 做复盘并提交
4. **日报**：报告 tracker 持仓/待买/待卖，并用名义 20 万换算大致权益；标注 account_scope=tracker vs live
5. **禁止**：未获明确同意不要把 `trading.mode` 改为 live；不要发测试钉钉；不要读/打印 .env
