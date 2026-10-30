# Three-Batch Implementation Closeout

Completed and deployed: 2026-10-04, approximately 04:54 Asia/Shanghai.
Baseline plan: `2026-10-01_runtime_token_strategy_review.md`.

## Delivered

### Batch 1: Audit and recovery

- Scoring submission audits are bound to run/date, raw news and analyzed output
  hashes. Continuation preserves matching evidence, recalculates threshold
  warnings, and fails closed on changed or tampered evidence. News invalidation
  also invalidates its scoring health. Historical records were not rewritten.
- Receipt batches validate the entire bundle at both boundaries rather than
  once per row. Individual index, quote, source identity and text hashes remain
  checked. Coverage/delta avoid repeated whole-bundle hashing.
- `research_workspace.py progress/resume` stores immutable receipt chunks,
  linked drafts and manifests, checks actual remote task state, and returns
  remaining work. Applied tasks are not automatically reapplied or renotified.
- Reused the existing `manual_task_read.py wait`; no second polling mechanism.
- Synthetic 300-row benchmark: individual receipt loop 3.025 seconds, batch
  0.022 seconds, about 139x faster. This is local validation time, NOT token,
  quota or billing savings. Complete title coverage remained true.

### Batch 2: Context and quality

- Added deterministic offline quality assertions, explicit protected facts and
  stage projections. Frozen-input/model/cutoff/tool-policy identity is required
  for paired comparisons; cached input is not double-counted.
- CLI defaults to content-addressed artifact paths and compact summaries.
  Full projections require `--full`; stage context can reference complete titles
  without repeatedly emitting them. Large explicitly selected fields still need
  bounded reading. Errors do not echo arbitrary source values.
- Added fixed synthetic cases for policy status changes, units/regions, stale
  facts, dates, missing data and paused-live constraints. Assertions do not prove
  human reading or validate facts absent from the labels.
- Updated AGENTS/workspace/token-efficiency guidance to actually use batch
  receipts and progressive checkpoints. Existing canonical rendering is reused.
- Semantic news filtering and automatic score propagation remain disabled.

### Batch 3: Strategy evaluation and forward observations

- Timing shadow now distinguishes generation-date and revision-time exclusions,
  reports independent 1/3/5/10-day coverage, and adds date-equal paired summaries.
  Its original full-path validity rules and no-promotion policy remain intact.
- Selection evaluation adds strict common-stock coverage auditing and paired
  date-level portfolio reference comparisons. Complete recorded selection sets
  are required on both sides; invalid/missing outcomes exclude the date. Shared
  stock returns are equal by construction and are not evidence of ranking skill.
- Added offline cost/feasibility scenarios with explicit snapshot availability,
  trading calendar, T+1, quantity/lot, budget, suspension, price-limit flags and
  fee/slippage assumptions. Lunch, auctions and after-hours are excluded from
  the supported continuous-session model. Modeled net is not actual account NAV.
- Added an independent compressed SQLite observation journal and background
  worker. Production tables/accounts are read-only. First observation times are
  recorded honestly; changed revisions append rather than backdate old decisions.
- Verified trading-day close collection uses provider timestamps for candidate
  stocks and indices, including when no candidate exists. Missing/invalid data
  remain visible. The worker uses no LLM and submits no business tasks.
- Journal export verifies payload identity, source times, required cohort fields
  and subsequent verified sessions. Reference paths do not invent tradability,
  costs or actual fills. Repeated code/date observations are flagged as correlated.

## Verification

- Final full backend suite: 1137 collected; 1136 passed, 0 failed, 0 errors,
  1 skipped for Windows symlink-creation privileges; 62.85 seconds.
- JUnit artifact: `.run/pytest-oct04-final.xml`.
- Earlier full run caught two test issues: holiday-sensitive calendar-day
  expiry assumption and an empty-database assumption in the new observer test.
  Both were fixed in tests only. A 32-test focused pass and the final full pass
  verified them. Production expiry rules were not changed.
- CarefulMai/Pascal independently reviewed integrity and deployment boundaries.
  Both concrete findings were fixed: no-candidate index capture and missing
  feature cohort acceptance. Final narrow review found no blocking issue.
- Windows startup script syntax passed. No frontend code changed; no frontend
  build was necessary or claimed.

## Deployment and live smoke checks

- Verified pipeline idle before restart: latest run145 completed; no new daily
  analysis, task submission, account operation or notification was initiated.
- Initial direct restart encountered a log handle held by the existing project
  supervisor. Restarted the verified existing scheduled task through the project
  stop script; did not terminate unrelated processes or create a new task.
- Existing supervisor `DailyReportPlatform-C218F1764A74` restored healthy, backend
  health OK, frontend `/positions` HTTP 200. Windows startup now enables the
  observer by default, honoring an explicit process-environment override.
- Authenticated observer status: enabled/running true, last_error null; first
  capture recorded 960 feature revisions, 605 distinct candidate codes, and a
  holiday status entry. No quotes requested on October4, no production writes.
- Journal size at initial verification: 1,122,304 bytes (about 1.1 MB).
- Deployed timing API: still zero qualified full-window pairs. In the bounded
  480-row sample, 240 were generated after their market date. For 1/3/5-day
  mature observations, 160 lacked final prices and 80 had invalid close times.
  These are distinct from the 10-day immature count, not additive across horizons.
- Deployed selection API exposes paired results with auto_promote=false.

## Remaining validation, not missing implementation claims

- Actual whole-workflow token savings still need 3-5 completed paired runs with
  all main/worker usage included. The 30% uncached-input target is not achieved
  evidence or a promise. Synthetic quality cases still need real reviewed labels.
- The journal currently contains newly observed historical features, NOT
  historical decisions. Future eligible closes and outcomes must accumulate.
- Source coverage, fees, dividends, liquidity and actual fills remain separate
  evidence requirements. No claim of strategy profitability or validated alpha.
- Existing CNInfo stock-list timeouts were present in the post-start background
  data-job log. Service health does not imply all upstream data are available.
- Old run143 still lacks its historical snapshot; it was not falsely completed.
- Live remains user-paused. Thresholds, stops, execution-price authority and
  account separation are unchanged.

## Ownership

DaMaiWang integrated scoring/workspace/observer changes, repaired the final cohort
gate after interruption, verified and deployed. Ramanujan implemented the bounded
quality tooling; Lagrange implemented strategy research comparisons and exporters;
Pascal independently audited. All three newly created agents used Astra low.

Operational entry points: `manual-analysis/RESEARCH_WORKSPACE.md`,
`RESEARCH_QUALITY.md`, `RESEARCH_OBSERVER.md`, and `STRATEGY_RESEARCH.md`.
