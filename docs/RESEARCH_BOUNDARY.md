# 研究 / 影子栈边界（p7，2026-10-31）

原则：研究栈只观察、不下单、不改选股/入场/离场。生产路径 = Phase A（采集→预筛→手动打分）→ Phase B（quant_topn → pullback_ma → regime slots）→ trigger_monitor → Phase C。

## 常驻（start.ps1 默认开启）
| 模块 | 写入 | 说明 |
|---|---|---|
| `research_observer.py` | `backend/data/research_observations.sqlite3`（observations） | 每 300 秒观察记录；holdout 期保持开启（D3），之后评估改为按需 |

## 被手动 AI 流程调用（随 manual_ai apply 运行，暂不能移除）
`candidate_feature_snapshot`、`candidate_research_ranking`、`candidate_shadow_experiments`、`research_admission`、`research_decision_contract`、`research_watch_daily`、`research_watch_store`（写 `backend/data/research_watch.sqlite3`）、`research_workbench`
写主库：`candidate_feature_batches/snapshots`、`candidate_shadow_scores`、`candidate_counterfactual_outcomes`、`factor_source_receipts`

## 按需（仅 API / CLI 调用）
- StrategyLab API（`/api/strategy-metrics/*`）：`strategy_experiments`、`strategy_reporting`、`strategy_recovery`、`timing_shadow_experiments`
- CLI：`research_session`、`research_preflight`、`research_quality`、`research_evidence`、`research_workspace`、`strategy_research_journal`、`strategy_research_eval`
- `research_handoff`：无 app 内引用，仅 `scripts/research_handoff.py` 使用 → 归档候选
- `historical_research_*` + `/api/historical-research/*`：admin/CLI 专用（D5），不做前端页

## 归档候选（holdout 后再处理，需先确认无引用）
`research_handoff`、`process_gates.py` 控制的旧 Codex 门禁（`process.legacy_manual_gates=off`）

## 前端
StrategyLab 页为「研究只读」：展示影子/实验结果，不影响模拟盘下单。