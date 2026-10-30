# October19 recovery safety trace

## October20 correction and conditional route

Fresh SimpleMai completed a guarded, read-only technical check of the Friday candidate. Immutable result: `.run/research_workspace/evaluations/e378d510416fa320c8c5eb752e2fd9a29db0080f9f32e9492b05f1437c4ee6cd.json`, checked October20 08:56:08 Shanghai. Real import and direct existing authority call for October16 passed:5440 trusted rows, minimum4896. All quote dates October16, all captures October17 17:47:32; raw hash unchanged.5375 final rows comprise5369 tradable/6 inactive;65 nonfinal rows are58 suspended/inactive and7 invalid/delisted, with09:00/09:10 quote times. Original fields are time_quality=upstream and quote_source=腾讯证券; source is absent and must not be invented. This proves the technical threshold, not full historical universe/candidate coverage, exact provider response lineage or prior run154 usage. Those remain to be verified by the business owner. No cache/DB/task/account mutation was performed by this checker.

CarefulMai's fresh October20 independent review (`careful_restore_plan`, requested Astra/low) conditionally accepts this explicit run155 service-level route. Required: normal433 applied/155paused; validate true original snapshot AND separate market/macro source/date; readable cache and consistent analyzed_news chain; backup and verify unrelated cache keys unchanged; acquire existing backend/data/pipeline.lock across restore/helpers/builder/create/mark; exclude other manual applying/finalizing writers and review account/candidate/outbox fingerprints. This file lock does not cover account monitor/manual apply. Helpers only insert missing same-date rows: existing DB conflicts must be resolved before claiming consistency. Builder factor data may be currently obtained, with actual as-of retained rather than asserted historical availability. Check active/failed stage tasks before creation and exact returned run/type/input hash before mark. Cache writes and independent factor commits do not offer an all-or-nothing rollback.

For latest155, the existing service GET pipeline/status reconciles DB state after an independent process marks waiting; verify service run/task/phase/progress65 after release, rather than assuming another process changed live memory. Preserve run_date, market_snapshot_date October19, original hashes/paths/counts and actual restoration time. For nonlatest154, never downgrade155 UI state: verify154 explicitly by task/run persistence. Friday originals passing authority could support a separately dated154 analysis task, but do not alone authorize application. Current tracker/live/watch/outbox must be independently verified; any open holding/watch requires individual historical-price side-effect analysis. Empty buy/action arrays are insufficient. Weekend PhaseC still must not overwrite81. Review performed no business writes; actual restoration/application remains to be verified by the sole writer.

The earlier claim below that a cached snapshot is persisted without authority revalidation was incomplete: `_ensure_snapshot_persisted` calls `_assert_snapshot_authority` at `pipeline_service.py:147`. The coordinator and first reviewer missed this transitive guard. Preserve the old review as history, but do not use that claim as the current code-path conclusion. Missing original `time_quality` remains a real reconstruction limitation; no labels may be invented.

SimpleMai's October20 read-only trace found a conditional service-level route for run155: normal application of433; validate original Monday market/macro and full snapshot hashes/source/date/coverage; explicit authority check; restore only validated market fields to155; existing persistence helpers; explicit `build_pipeline_decision_input(db,155)`; `create_task` with source references; correct manual-waiting state. This is a proposal, not completed restoration or application approval. The plain POST task-creation fallback does not perform the validation, builders or persistence. A further independent review is checking locks, state, partial commits and account side effects before execution.

Source mtime checks found pipeline_service October15 14:27:27 and manual_ai_service October15 14:20:40, earlier than candidate backend processes October18 11:24:48/49; this does not establish the exact bytes loaded in memory. SimpleMai identified a possible Friday raw snapshot file `backend/legacy/data/snapshot_20261017.json`, raw SHA256 `d1711c07c28d7d46689e92523b8d1969ea1c1bfbf1baF8fd388144d37de0f9d7` (case-insensitive digest), but did not yet validate its market date or authority. Filename is not evidence of market date.

Scope: read-only caller review in the fresh coordination chat. This is not a completed research report, historical market restoration, account audit, or independent investment review.

## Observed service state

The compact pipeline API returned run155/manual_waiting/task433/pipeline_scoring, progress25, news collection complete. It separately returned run154 paused after_news_scoring, run_date October18. No continue/run/resume call was made by the coordinator. Task433 manifest returned pending,2610 news, input_sha256 `46b147aa1b96874856d3bb77f882872ad6f4c37774e1b84c8316da299b2e5770` (server serialization hash, not bundle input_hash).

Compact diagnostics returned14ok/5warning. Warnings: news_sources, news_scoring, market_sources, kline_sync missing trusted denominator, trigger_execution_audit stale or unknown attribution. These compact results do not prove each detail belongs to run155/October19. Detail/date checks remain required.

Initial localhost calls failed with Windows socket permission error10013. The same compact reader succeeded with sandbox escalation. This did not establish a service outage; no restart was performed.

## Caller findings

- `backend/app/api/pipeline.py:442`: continue selects `find_paused_run(db)` without a requested run ID, commits running state and starts the pipeline thread. Verify the selected run before any recovery; do not assume it targets155 while154 is paused.
- `backend/app/services/pipeline_service.py:825`: pipeline startup checks news TTL before PhaseB; stale cache invalidation can recollect and rescore. Do not falsify collection timestamp or TTL.
- `backend/app/services/pipeline_service.py:998`: cached snapshot path persists its rows without repeating `_assert_snapshot_authority`; presence in a cache is not validation. Restored evidence requires explicit source/date/authority verification.
- `backend/app/services/pipeline_service.py:236`: DB snapshot reconstruction retains quote/capture timestamps, source, finality and market phase, but not `time_quality`. Do not invent the lost field or treat DB reconstruction as equivalent to the full original.
- `backend/app/services/pipeline_service.py:1739`: decision application derives `today_is_trading` from wall clock. Application also restores tracker positions, updates prices, may archive stale watchlist entries and apply lifecycle reviews. An empty buy list alone does not demonstrate absence of historical account side effects.
- `backend/app/services/manual_ai_service.py:2750`: live-advice application attempts a fresh snapshot even with an empty action list. Do not describe this as a frozen-evidence-only path.

## Operational disposition

ResearchMai is the sole designated business writer. Coordinator provides read-only tracing and final acceptance. All findings above were sent to the writer. Existing scoring431/Poly432 remain protected against duplicate application. Live remains paused; no trading or notifications are authorized. Historical recovery and complete decision/review stages remain unverified.

## Independent review

CarefulMai (requested gpt-6-astra/low, task `careful_recovery`) independently reviewed the bounded caller question and returned these findings. This is a recovery safety review, not an investment-original review.

- Normal application of433 records scoring and pauses after_news_scoring; it does not itself launch PhaseB. Notification must be disabled.
- Run155 PhaseB has a conditional route only after unambiguous run selection, real news freshness, validated frozen market/macro/snapshot restoration and manual mode checks. Existing continue cannot be blindly approved.
- `build_pipeline_decision_input(db, run_id)` is run-specific but has health/coverage/factor side effects and depends on cache. It cannot replace evidence restoration or validation.
- No safe run154 historical decision/application route has been established. Empty buy/action arrays do not remove tracker price, archive, lifecycle, account-snapshot and live quote retrieval side effects.
- `build_phase_c_input` rejects nontrading review dates. Substituting October16 is not an acceptable workaround: applying PhaseC looks up DailyRetrospect by date and would overwrite the existing Friday review81. Preserve81; use a separate dated weekend research artifact if appropriate.

Reviewer performed no business or source writes. Findings were delivered to the sole writer. Remaining formal stages are blocked until their actual prerequisites pass; an applied scoring stage is not a complete workflow.
