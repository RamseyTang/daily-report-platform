# Project State

Updated: 2026-08-17

## Current Baseline

- Stabilized functional baseline: `687addb` (market data and source health), `f338527` (trigger evidence and audit lifecycle), and `0bb9f6f` (manual task state and diagnostics).
- The July reliability work and August review closure are committed in auditable themes; runtime data and ignored recovery backups remain outside Git.
- Backend full regression passes after the 2026-08-15 source, factor, trigger-audit, diagnostics, and schema changes.
- Frontend production build passes; the remaining Sass legacy API and bundle-size messages are non-blocking warnings.
- The run#88 cross-process progress mismatch is closed. Pipeline status now reconciles against the newest persisted run/task state, uses a host-level single-flight lock, and requires explicit resume when a database `pending/running` row has no live worker lock.

## Current Data Health

- CNInfo is the canonical A-share announcement source. Retired CLS/SSE/SZSE direct endpoints and AlphaVantage are disabled by default.
- CPI, PPI, PMI, and LPR use the current AKShare contracts. Historical runs select only observations whose conservative release time is on or before that run's cutoff.
- Candidate factors use local K-line/quote data first. Remote money/finance factors join ranking only when the whole candidate set is complete; otherwise ranking uniformly falls back to local factors.
- Money flow uses Sina's per-stock main-flow data. Batch finance uses Sina's five-period lightweight JSON response with hard per-call timeouts; report period and publish date must both be on or before the target date. AData remains explicit opt-in outside the hard-deadline batch path.
- Same-day valid remote factors are reused. Quarterly finance cache is reusable for at most seven days and stays labeled `finance_cache`; money flow must match the exact target trading date.
- Remote candidate enrichment has a 90-second batch budget and at most eight concurrent workers. Concurrent coverage relies on the hard deadline instead of an order-dependent cross-stock circuit breaker.
- After the daily K-line sync completes, a bounded factor warmup reuses the same 90-second enrichment budget for tracker symbols and the latest candidate pool. Success is idempotent by target date; failure stays visible and retries without changing the K-line completion result.
- Candidate diagnostics split money-flow and finance coverage, source distribution, budget, upstream-empty, unsupported-market, and missing-report-date reasons. Under partial remote coverage every candidate keeps the same local-factor basis; complete remote rows may change only the top-level composite score by at most +/-3 points, while remote details remain nested evidence.
- WallstreetCN live items use per-item `uri/id`; the fixed channel URL no longer collapses hundreds of messages into one cache row.
- Industry and concept fund-flow data use Eastmoney where available and independently fall back to THS. THS uses HTTP internally and is explicitly labeled `secondary_low_transport`; missing data remains visible.
- The executable full-market snapshot path uses Tencent quotes with upstream timestamps. Non-tradable rows remain visible but cannot become new recommendations; suspended rows still count in the expected coverage denominator, and a partial active-list cache cannot shrink that denominator.
- TradingEasy health distinguishes no report in the collection window from authentication, network, and parser failures. A report page that exists but yields no sections is a parser warning, not a healthy empty result.
- Manual scoring freezes threshold and company-industry evidence in the task. Explicit single-company news is checked against complete local stock master data, while a title that explicitly names a legitimate cross-industry theme remains allowed.

## 2026-08-15 Reliability Closure

- Tracker buy and sell terminal transitions retain one exact execution timestamp across archive, position, and outbox state. The trigger audit schema is v3 and separates next-day eligibility from evidence gaps.
- A candidate created after the close is normally `not_eligible_today`; if exact execution evidence exists on that date, audit, diagnostics, and Phase C all report `executed_outside_eligible_window` as an error.
- Historical terminal candidates omitted by older tracker files can be recovered from exact execution-outbox evidence without inventing a minute trigger.
- Daily K-line status is resolved for the requested review date. A next-day sync state cannot overwrite the previous trading day's complete or incomplete Phase C evidence.
- Snapshot source attempts, exclusions, factor degradation, TradingEasy parser health, and current versus terminal blocked candidates remain visible in diagnostics.
- Schema head is v43. Two redundant single-column K-line indexes are removed only when present; the composite/unique query indexes remain. SQLite query plans were checked on a copy of the current database before removal.

## 2026-08-17 Runtime Acceptance

- The long-running service was restarted after the reliability changes. Runtime schema head/current is v43 and the live trigger audit reports schema v3.
- The run#113 replay classifies New Beiyang as `triggered_and_executed`, Satellite Chemical as `not_eligible_today` because it was created after the close, and reports zero proven `triggered_but_not_executed` buys or sells.
- Fuwei, Satellite Chemical, and Huace Testing retain their original structured entry conditions. Zhejiang Communications Construction's 3.45 hard stop and China Railway Construction Heavy Industry's 4.08 hard stop were not reached by their latest accepted quotes; no trade was manufactured during validation.
- Two implementation/audit rounds closed thirteen P1/P2 boundary defects covering target-date K-line evidence, partial factor ranking, historical outbox recovery, quote timestamps, manual-task fingerprints, non-tradable symbols, industry master health, TradingEasy state propagation, and active-dataset coverage. The final independent audit reports no P0/P1/P2 finding.
- The complete backend regression passes after the final fixes. Python compilation and `git diff --check` pass. No frontend source changed in this closure.
- Live diagnostics currently report no error. Pre-market stale snapshot/news, low-trust market flow, partial factors, unavailable current-day K-line denominator, blocked candidates, and live-account concentration remain visible warnings rather than being converted into healthy or neutral data.

## Metric Definition Freeze

- Tracker evaluation is labeled `tracker-v2` with return convention `gross-v1`, cost treatment `fees_slippage_excluded`, and benchmark convention `matched_board_index_v1`.
- The frozen forward cohort currently has zero qualified closed lifecycles, so `success_metric_ready` is false. This state cannot support a new win-rate, net-return, or profitability-confidence claim.
- Historical recommendation/outcome data is not rewritten to satisfy the new contract. Costs and slippage remain explicitly excluded until a justified, forward-only net-return version is introduced with reproducible assumptions.

## Operating Model

- Daily investment analysis is manual-first and follows `manual-analysis/README.md` with Serenity research rules.
- Team names are stable across tasks: 大麦王 (project manager), 研究麦 (daily analysis), 闲麦 (frontend), 忙麦 (backend), 严谨麦 (audit), and 简单麦 (read-only code search).
- Source-code work is delegated by area, then independently audited before acceptance.
- Completed subagent token usage is measured from local Codex rollout deltas; reports omit unavailable token values instead of printing placeholders.
- This file is the compact cross-task handoff. Keep history in Git and `HANDOFF.md`, not here.

## Tracker Strategy Success Contract

- Starting point on 2026-07-20: 17 closed tracker lifecycles, 35.3% lifecycle win rate, 1.43% average lifecycle return, and 1.31 trade-level profit factor. One low-confidence legacy trade still lacks complete account-contribution data, so current account return is not a reliable profitability claim.
- This contract evaluates the tracker model portfolio only. Live-account holdings, user-directed trades, live advice, and live PnL do not enter any target or pass/fail decision.
- Raw win rate is not the primary objective. The strategy may remain a lower-win-rate trend/event system if gains remain materially larger than losses. The expected sustainable win-rate band is 40-50%; 35-40% is acceptable only when profit factor, drawdown, and benchmark-relative return pass.
- A successful 12-month result requires at least 100 closed, auditable tracker lifecycles and 12 months of forward data: tracker model-portfolio net annualized return 15-25% after estimated fees/slippage, annual excess return at least 6 percentage points versus the matched benchmark portfolio, profit factor at least 1.5, and maximum tracker drawdown no worse than 12%. A 25%+ return, 10-point excess return, and 1.8+ profit factor is a stretch result, not a quota.
- A merely qualified result is net annualized return 10-15%, positive excess return of at least 3 points, profit factor at least 1.25, and maximum drawdown no worse than 15%. Below 1.0 profit factor or non-positive benchmark excess after sufficient samples means the strategy has not succeeded, regardless of UI win rate.
- Success is judged only from tracker candidates that actually triggered into positions, using lifecycle- and position-weighted results with benchmark attribution. Untriggered recommendations and recommendation-time signal returns are diagnostic evidence only. Individual trade returns must never be simply added and presented as model-portfolio return.

### Milestones

- By 2026-08-19 (30 days): freeze metric definitions and strategy versioning; include fees/slippage assumptions and matched benchmarks; reach at least 95% high/medium-confidence lifecycle coverage; collect forward samples without forcing trades. This phase has no profit target.
- By 2026-10-18 (90 days): target at least 40 total closed lifecycles, profit factor at least 1.2, non-negative benchmark excess, and drawdown within 15%. Diagnose rather than tune if the gate fails.
- By 2027-01-16 (180 days): target at least 70 closed lifecycles, 38-50% win rate, profit factor at least 1.35, annualized net return at least 10%, benchmark excess at least 3 points, and drawdown within 15%.
- By 2027-07-20 (365 days): evaluate the 12-month success standard above. Do not move the deadline or redefine historical metrics because results are weak.

### Operating Discipline

- Every daily manual run starts with source, K-line, quote, factor, trading-calendar, and tracker-state health checks. Missing/stale evidence stays visible and may block the affected tracker action; no-trade is a valid outcome.
- Research records evidence level, A-share mapping, thesis, trigger, invalidation, horizon, and tracker position budget. Tracker execution uses server-owned snapshot prices and records costs, slippage assumptions, partial exits, rejected triggers, and non-execution reasons.
- Each close updates lifecycle PnL, benchmark excess, drawdown/equity-curve inputs, post-exit tracking, and failure attribution across news understanding, mapping, timing, execution, market regime, and data quality.
- Weekly reviews inspect rolling performance and issue patterns. Correctness and data-integrity bugs are fixed immediately; strategy rules change only with comparable evidence, a new strategy version, and forward-only evaluation. Monthly reviews compare versions, costs, drawdown, benchmark excess, and sample quality.
- If profit factor falls below 1.0 after 40 auditable tracker trades, pause strategy expansion and run a root-cause review. At 12% tracker drawdown reduce new tracker position budgets; at 15% drawdown pause new tracker entries until audited.
- Never delete losing tracker trades or rejected signals to improve metrics, backdate prices, rewrite trigger/position status without an audit trail, count untriggered recommendations as tracker profit, replace missing data with neutral values, or change frontend wording/display to manufacture success. Historical corrections must retain reason, before/after values, source, and correction time.

## Active Review Gate

The 2026-08-09 market-data integrity and trigger-audit closure has completed implementation, real-data validation, full regression, frontend build, and live startup verification.

- Schema v41 adds the active K-line lookup index `(is_active, code, date DESC)`. Schema v42 persists independently verified short-history evidence (`short_history_verified`, `verified_listing_date`, and `verification_source`) and deactivates legacy short datasets that lack it. The production query plan uses the active lookup index, and application SQLite connections use WAL auto-checkpoint plus a bounded journal-size limit.
- Tencent and Sina fallback histories calculate `change_pct` from the prior close; each dataset's first row remains `NULL`. The idempotent backfill corrected 2,109,164 rows across 4,995 datasets after creating `backend/data/archive/pre_kline_change_pct_20260809_173125.db`.
- CNInfo uses one canonical full-market stock request, removes B shares from the A-share universe, preserves BSE legacy-code identities, and classifies Shanghai, Shenzhen, and Beijing explicitly. BSE quotes use the `bj` prefix.
- BSE history prefers unadjusted Tushare daily bars under the same dataset version used by the close-time incremental updater and merges current/legacy BSE aliases only within one provider. A short dataset can activate or remain active only when Tushare `stock_basic` or `new_share` metadata verifies its listing date and that evidence is persisted; K-line history alone is not accepted as independent listing proof.
- The prior 54 short active datasets were deliberately deactivated by v42 because their one-off audit was not durable machine evidence. The listing metadata loader is cache-first and atomic, but the shared Tushare endpoint quota remained unavailable during final validation; affected codes stay excluded and visible instead of being guessed as new listings.
- The latest real snapshot contains 5,399 of 5,409 expected codes: Shanghai 99.87%, Shenzhen 99.89%, Beijing 98.80%, with zero unexpected codes counted toward coverage. Coverage is calculated from the expected-code intersection and must pass per market.
- Daily K-line coverage is 5,275/5,370 (98.2%) under the stricter v42 rule. The remaining 95 codes have insufficient history without independently available listing metadata and remain a visible `partial` warning; the system skips them instead of fabricating bars or treating observed rows as their own coverage denominator. An unavailable trusted denominator produces `coverage_unknown`, never `completed`, and follows the same one-hour retry throttle as other incomplete states.
- CNInfo stock-list admission requires a full-market size and exchange mix, uses explicit code priority instead of response order, and never replaces a healthy cache with a partial response. Stock-list refresh is process-single-flight and atomically written, preventing concurrent K-line workers from reading or producing truncated JSON. Historical fallback is limited to a healthy pool no more than seven calendar days old and remains a diagnostics warning; a disk-write failure preserves the healthy remote result in memory and exposes the cache degradation.
- Trigger execution events now retain microseconds. Legacy second-only evidence in the same second is `evidence_insufficient`, not a proven miss. Trigger audit schema v2 forces stale records to replay; live startup reconciled the latest audit to `ok`.
- Full backend regression passes 691 tests and the frontend production build passes. Real snapshot validation reports 5,399/5,409 expected codes with zero unexpected codes counted toward coverage. Live diagnostics report database/WAL/pipeline/live prices/trigger monitor/trigger audit/DingTalk health explicitly; source, factor, K-line, candidate, and account-concentration degradations remain visible rather than neutral-filled.

The 2026-08-02 snapshot-persistence and daily-review health closure has completed implementation and full regression.

- Full-market snapshot persistence now uses chunked SQLite conditional upserts in one transaction instead of issuing one query per stock. It preserves row identity, rejects older quotes, prevents an intraday quote from downgrading a final close, and repairs trustworthy updates over legacy rows whose quote time is missing. A 5,100-row temporary SQLite calibration completed insert/update passes in 4.63/5.17 seconds; the previous production symptom was roughly eleven minutes.
- Trigger/execution replay has one shared run-and-record entry and reads one immutable tracker-state snapshot for candidates, buy evidence, and sell evidence. Every real pipeline completion path records the audit after `completed_at`, with the exact `run_id` and market snapshot date; `manual_waiting` remains excluded. Completed/schema markers distinguish a valid evidence-warning from an audit runtime failure. Startup retries missing, failed, structurally incomplete, stale, future-dated, or pre-completion latest-run audits in a single-flight background thread, so API readiness is not delayed and diagnostics GET remains read-only.
- Operational-health timestamps retain microseconds, while historical second-precision records remain readable. The current `run#99` audit is bound to market date 2026-07-31 with no triggered-but-not-executed tracker buy or sell; evidence-insufficient rows remain a visible warning.
- Workday Phase C now carries run-scoped source health for news, industry funds, macro, candidate money-flow/finance factors, and daily K-line coverage. Source arrays are validated as structured rows, so malformed non-empty payloads cannot masquerade as healthy data. Old-run, missing, partial, stale, malformed, or low-trust evidence is visible in automatic prompts, manual task input, persisted retrospect metrics, diagnostics, and the manual-analysis runbook; missing evidence is never filled with a neutral value.
- Backend full regression collects and passes 657 tests, including a cross-midnight test run. Focused snapshot, trigger-audit, Phase C, startup-reconciliation, and diagnostics checks pass; the 2026-08-02 real `run#99` reconciliation is current, schema-complete, and reports no proven missed tracker execution. Compilation and diff whitespace checks pass, and the final independent re-audit reports no P0/P1/P2 finding.

The 2026-08-01 full-system reliability audit closure has completed implementation, real-database migration rehearsal, full regression, frontend build, and remediation of every independent-audit finding.

- Startup is fail-fast and paired: backend dependency/startup failures stop the launcher, stale PID files are validated, frontend/backend terminate together, production startup no longer enables reload, and the first large schema upgrade has a visible 30-minute readiness window instead of a false 30-second failure.
- Pipeline reruns preserve completed historical runs, snapshots, recommendations, outcomes, and reports. Only unfinished work is superseded, deleted runs cancel their manual tasks, and task submit/apply paths reject missing or terminal runs.
- Recommendation and execution prices require a trusted timestamped market snapshot. Provider, memory, and file caches without a trustworthy `quote_at` are rejected; full-market pipeline snapshots require at least 90% trusted timestamps; stale holdings cannot overwrite fresher prices; trade-hour actions use one fresh-quote path and one shared position-cap rule.
- Schema v38 adds a durable per-webhook live-notification outbox. Each target is retried independently and committed independently with a stable event ID under explicit at-least-once delivery semantics; notification configuration or delivery failure cannot roll back a completed trade. Diagnostics expose pending, failed, and delivered target state.
- Schema v39 rebuilds K-line storage around explicit adjustment basis, provider-specific dataset version, and active-dataset state. Legacy rows remain preserved but inactive until a validated full adjusted series replaces them. Short fallback responses, mixed/unknown sources, duplicate dates, incomplete coverage, and invalid OHLC cannot become the active backtest dataset.
- Pattern backtests resume from durable checkpoints, preserve completed work, and are labeled as independent theoretical signal statistics with survivorship-bias and execution-limit caveats rather than account-realized returns.
- Schema v40 freezes scoring thresholds on each analysis run. Dashboard classification, manual tasks, live advice, and downstream review use the run snapshot instead of mutable current configuration.
- External news with missing/unparseable timestamps is excluded from a bounded analysis window and remains visible in diagnostics. TradingEasy follows the caller's last-analysis cutoff instead of imposing a second inconsistent window.
- Runtime logs persist only warnings/errors plus a small milestone allowlist. SQLite maintenance creates an online backup before write-heavy backfills and applies retention only after backup verification.
- The production database was backed up to `backend/data/archive/pre_schema_v39_v40_20260801_181809.db`, upgraded to schema v40, and passed `PRAGMA quick_check` plus `foreign_key_check`. Its 2,323,173 legacy K-line rows are intentionally inactive pending validated source-specific refresh.
- Backend full regression passes 629 tests. Frontend production build, Python compilation, shell syntax, dependency-locality, and diff whitespace checks pass. The independent audit's four primary findings and three follow-up boundary findings are fixed; its requested third verification pass could not run because the auditor exhausted its tool quota, so final acceptance relies on the complete regression plus live startup/diagnostics verification. The only backend warning is the unchanged third-party `py_mini_racer` Python 3.14 deprecation; frontend warnings remain the existing Sass legacy API and bundle-size notices.

The 2026-08-01 monthly-plan closure has completed implementation, real-data calibration, full regression, and frontend build.

- Pending-sell text normalizes equivalent comparison phrases such as “达到或高于” before conjunction parsing. New reductions require one parseable target below the current position, and reductions to the same remaining percentage update one rule instead of creating competing actions.
- The historical招商轮船 rule without `reduce_to` was cancelled through the tracker API and archived as invalid without changing any open/closed position or fabricating a 2026-07-31 trade. The valid 16.80 rule remains subject to its existing two-session early-exit confirmation.
- Trigger/execution replay now has separate `tracker_buy` and `tracker_sell` scopes. Pending sells, archived sells, exact outbox execution evidence, auto-stop confirmations, early-exit guards, and invalid reductions are reported independently.
- Snapshot persistence rejects missing, stale, future, or target-date-mismatched quote timestamps instead of relabeling them as target-day 15:00. Outcome entry prices are snapshot-only; missing evidence remains missing and existing unsupported PnL is cleared by backfill.
- Tracker measurement is frozen as `gross-v1`: lifecycle- and position-weighted gross return, fees/slippage explicitly excluded, and matched-board benchmark attribution. This is honest about the historical schema; a future net-cost model must use a new version rather than rewriting v1.
- Schema v36 persists live core quantity, T-sleeve limit, economic break-even, known fees/slippage, strategy bucket, T-matched quantity, and cycle ID. Schema v37 binds that boundary to one strategy stock. Deterministic bidirectional lot matching isolates code and cycle, reports known partial costs and open lots, and returns net PnL only when every matched cost is known.
- The current live account is calibrated to strategy code 600048, a 60,000-share core, 7,900-share maximum T sleeve, and 6.888 economic break-even. The verified 3,200-share T loop has a 1,000 yuan gross spread and 19.91 yuan known partial costs; incomplete slippage/fee evidence keeps net PnL explicitly unknown.
- Diagnostics now expose post-close factor warmup, single-stock concentration, cash buffer, core/T boundary, tracker sell replay, and tracker recovery state. Current live concentration remains a real warning, not an automatic trade instruction.
- Backend full regression passes 615 tests; frontend production build, Python compilation, `bash -n start.sh`, and `git diff --check` pass. Final independent audit reports no residual P0/P1/P2. Remaining dependency/build warnings are non-blocking and unchanged.

The 2026-07-30 broker-operation reconciliation and core/T-strategy closure has completed implementation, full regression, and independent re-audit.

- The live account was reconciled from its audited 2026-07-09 baseline instead of being reset. Four screenshot-confirmed Poly Developments trades were appended with source `broker_screenshot`: buy 1,200 at 4.87, buy 2,000 at 4.95, sell 1,800 at 5.18, and sell 2,000 at 5.30. Tracker state and historical live rows were not changed.
- The resulting live holding is 67,900 shares. The application's remaining-position weighted cost is 6.801, cash is 12,823.50 under the existing fee-exclusive simulation convention, and the 2026-07-30 14:53 user-broker quote is persisted as a non-final 5.28 snapshot with explicit provenance.
- Cost accounting now stays explicit in the account strategy: 6.801 is the remaining-position weighted cost, while the cumulative economic break-even carried forward from the 6.889 correction baseline is about 6.888 before all later fees. Neither value may be substituted for the other in advice or retrospect.
- Schema v35 adds a persistent `LiveAccount.strategy_profile`. Live advice receives it as an account-level constraint, manual task state exposes it, and Phase C live review receives both the profile and authoritative same-day `LiveTrade` rows. The policy separates a provisional 60,000-share long-term core from a maximum 7,900-share T sleeve and counts only fee/slippage-adjusted closed spreads as effective T profit.
- The matched 3,200-share July T loop produced a gross spread of about 1,000 yuan. The additional 600-share net reduction below economic cost offset almost all per-share break-even improvement, so the lower displayed weighted cost is not claimed as equivalent economic profit.
- Phase C retains account strategy and same-day real trades even when no run-scoped LiveAdvice exists. A real v34 temporary database exercises the v35 migration twice, covering both upgrade and idempotence.
- Backend full regression collects and passes 558 tests after adding prompt, schema, actual-trade, no-advice, and old-database migration coverage. `compileall` and `git diff --check` pass; the final independent audit reports no P0/P1/P2 finding. The only suite warning remains the existing `py_mini_racer` Python 3.19 deprecation.

The 2026-07-29 tracker-state and manual-stock-context reliability closure has completed implementation, full regression, and independent re-audit.

- Tracker runtime state is no longer allowed to disappear into a synthetic empty account. Every successful primary save refreshes a validated `last-good` copy; a missing primary may recover only from that copy while `PositionTracker` holds the existing cross-process lock.
- If both tracker files are unavailable while relational tracker positions exist, pipeline decisions, minute monitoring, live-advice tracker context, position-pool APIs, Phase C trigger replay, and diagnostics fail closed. No live account table participates in tracker recovery.
- A committed primary tracker mutation remains a business success even when the recovery-copy refresh fails. The backup degradation is logged and shown as a diagnostics warning, preventing duplicate retries of an already-committed trade or candidate action.
- Manual stock-analysis tasks are DB-only and point-in-time. They read the newest persisted snapshot no later than the target trading day and task cutoff, require a same-day non-future factor row, and include only news/history persisted by the task cutoff. Missing or stale evidence remains explicit.
- The removed eight-second worker no longer continues remote factor writes after an API timeout. SQLite initializes in WAL mode and every application connection has a five-second busy timeout.
- The prior 2026-07-29 baseline collected and passed 554 tests. Focused recovery/context regression, `compileall`, and `git diff --check` passed; the final independent audit reported no P0/P1/P2 finding.

The 2026-07-28 manual-task idempotency and quote-provenance closure has completed implementation, repeated full regression, frontend build, and independent re-audit.

- Manual task apply is serialized in-process and fenced by a renewable database lease. Applying and finalizing are durable states; stale workers cannot update task state, and a crashed request can resume without regenerating persisted LiveAdvice or StockAnalysis rows.
- Pipeline decision, live advice, and Phase C notifications use a recoverable finalizing stage. Notification state is recorded before delivery; unknown or partial delivery is visible and never automatically resent, while database/cache/process-state finalization still completes.
- DingTalk reports expose expected, delivered, and failed message-target counts. A task is marked sent only when every generated message reaches every configured webhook.
- Schema v33 links manual tasks uniquely to LiveAdvice and StockAnalysis. Schema v34 preserves the most advanced active task per run/stage, cancels superseded rows without deleting audit history, and enforces one active task per run/stage.
- Automatic API live advice is idempotent by pipeline decision task ID, so a crash between advice persistence and task finalizing does not repeat the model call or create another advice row.
- Pending task input is immutable: identical context reuses the task; changed context cancels the pending version and creates a new task. Failed tasks with a replacement cannot be resubmitted or applied.
- Tracker price, observation time, and source move as one tuple. Timezone-aware timestamps are converted to Asia/Shanghai before comparison, and pipeline synchronization cannot overwrite a newer minute-monitor quote.
- Backend full regression collects and passes 539 tests. Frontend production build passes; only existing dependency deprecation and bundle-size warnings remain. The final independent audit reports no P0/P1/P2 finding.

The 2026-07-26 pipeline-state and historical-trigger audit closure has completed implementation, real dry-run validation, full regression, and independent re-audit.

- Persisted `completed`, `paused`, `manual_waiting`, failed, and orphaned `pending/running` states repair stale process-local progress. Completed runs with unfinished core manual tasks cannot display 100%, cancelled tasks do not block completion, and delayed updates from an older run cannot overwrite a newer run.
- Pipeline trigger/continue/resume use both a process lock and host-level file lock. An active worker in another process remains visible as running; an orphaned database run is exposed as recovery-required and blocks new runs/cache deletion until explicit resume.
- Daily tracker replay now limits execution evidence, technical factors, and minute samples to the time actually available. Future executions cannot wash out an earlier missed trigger, same-day post-close factors cannot enter intraday replay, and candidates created or archived that day require auditable timestamps.
- Historical correction idempotence requires an exact correction source, trigger time, trigger price, archive record, and position match. Ordinary positions sharing a source item are conflicts and cannot rewrite outcomes.
- The one-off backfill defaults to a read-only SQLite connection and a plain read-only tracker JSON loader. Trigger time/price come from persisted minute samples and the post-trigger high comes from persisted samples/K-lines rather than case constants.
- A real no-apply replay kept the database and tracker SHA-256 hashes unchanged and still returned all five corrected cases as ready. Existing five tracker corrections and the live account were not modified.
- The final bounded independent audit found no P0/P1/P2 issue. Backend 516-test regression and frontend production build pass; only existing dependency deprecation warnings remain.

The 2026-07-24 tracker missed-trigger closure has completed implementation, historical correction, and full regression.

- Every trading-day Phase C run, including manual Phase C, replays persisted tracker minute samples with point-in-time volume and technical-factor data. Results are stored in `DailyRetrospect.metrics_json` and `operational_health`.
- The audit separates `triggered_and_executed`, `condition_not_met`, `triggered_but_not_executed`, and `evidence_insufficient`. Only proven missed execution is an error and DingTalk alert; missing evidence never becomes a synthetic trade.
- Historical replay cannot read future snapshots, factors, or quote samples. Normal early-session minute warmup does not make the whole day inconclusive, and legacy archives without an auditable archive date are excluded from daily scope.
- Five proven missed tracker executions were corrected from their first valid minute trigger: TCL科技 3% at 5.18, 北方稀土 2% at 39.02, 思源电气 2% at 161.50, 招商轮船 2% at 14.98, and 许继电气 1.5% at 22.65.
- Each correction retains the original archived record and reason, source watchlist item, minute trigger time/price, replay evidence, correction time, current final snapshot, and historical high. Tracker JSON, relational Position, RecommendationOutcome, hard-stop pending sell, and execution outbox are synchronized; no live holding or live trade was created.
- As of the 2026-07-24 final snapshot, none of the five had reached its original target or hard stop. They remain open tracker positions with a combined planned weight of 10.5%; their position-weighted account contribution was approximately flat before fees and slippage.
- The 2026-07-24 post-correction audit is `ok`: zero proven missed executions and zero evidence-insufficient candidates.

The 2026-07-24 trigger-comparison semantic closure has completed implementation and independent audit.

- Chinese and symbolic numeric comparisons now use one explicit minimum/maximum/unsupported parser across MACD, KDJ, RSI, percentage-change, and volume-ratio conditions. Negated lower bounds such as `不低于` cannot collide with the contained `低于`.
- Common upper/lower synonyms and `< <= ≤ > >= ≥` are supported. Mixed ranges, approximate wording, unknown negation, and unsupported comparison prose fail closed instead of defaulting to a trade direction.
- Missing, non-numeric, NaN, and infinite percentage-change or technical-factor values cannot trigger an automatic decision.
- Persisted minute samples for TCL科技、北方稀土、思源电气、招商轮船、许继电气 replay as `trigger` after the fix. These five records were later corrected through the auditable historical replay path described above.
- Focused trigger tests, the full backend suite, `git diff --check`, and the final independent audit pass with no P0/P1/P2 finding.

The 2026-07-24 source-resilience change has completed implementation, real-endpoint validation, full regression, and independent audit.

- WallstreetCN returned 499 live items with 499 unique article URLs in validation.
- With Eastmoney deliberately bypassed, THS returned 10 industry-flow and 10 concept-flow rows with explicit low-trust source metadata.
- An uncached 80-stock remote-factor validation completed in 23.24 seconds: 79 money-flow, 80 finance, and 79 fully enriched; the single gap was an upstream-empty money-flow response rather than budget exhaustion.
- BSE money-flow requests use the `bj` prefix. Sina's unsupported BSE finance contract is reported as `unsupported_market` rather than ordinary upstream emptiness.
- Diagnostics map fully degraded factor coverage to warning, expose factor source counts, and keep market-source trust visible.
- No independent online finance provider is added to the synchronous 90-second path. A future backup should be a bounded post-close prewarm job; it must not weaken the main deadline or introduce unbounded AData calls.

The 2026-07-22 machine-rule admission closure has completed implementation and independent audit.

- Minute-hold phrases are normalized only when duration, threshold, direction, and reclaim semantics can be represented by the structured rule; unknown or contradictory wording blocks instead of degrading to a one-tick price check.
- Market, sector, industry, policy, order, and other external evidence remains thesis context and cannot be an automatic execution gate unless a reliable machine data field exists. This fail-closed rule applies to top-level, confirmation, volume, trigger, invalidation, `all_of`, and `any_of` branches.
- Pipeline, manual-AI, tracker, live, and legacy candidate admission all use snapshot-owned prices. Missing snapshot coverage skips or blocks the candidate; model text and client reference prices cannot become execution prices.
- Existing invalid pending live candidates are blocked before quote retrieval, and lifecycle reviews preserve execution-critical fields so a review cannot silently strip the safety gate.
- The focused admission/trigger regression set, full backend test suite, and final diff audit pass with no P0/P1/P2 finding.

The 2026-07-17/18 factor-source change has completed implementation and read-only audit.

- Remote network calls run outside SQLite write transactions; final factor persistence uses a short transaction.
- Annual ROE has an independent `roe_as_of`; interim cumulative ROE is not scored as annual ROE.
- Partial remote coverage uses `local_uniform_fallback` for the full candidate set.
- Retired news sources are disabled in migration, backend configuration writes, and the frontend.
- Backend tests and frontend production build pass. The remaining `py_mini_racer` Python 3.19 deprecation and frontend Sass/chunk-size messages are non-blocking dependency/build warnings.

The 2026-07-20 decision-to-live factor consistency fix has completed implementation and independent audit.

- Live advice receives factor evidence only from the exact pipeline-decision task and candidates actually accepted into the same run's tracker watchlist.
- Decision factor evidence never supplies execution prices; live and simulated execution prices remain snapshot-owned and server-validated.
- Post-close candidates described as waiting for the next trading-day refresh no longer trigger false missing-price warnings; genuine missing-current-price statements still do.
- System diagnostics show separate money-flow and finance coverage, ranking mode, and counted degradation reasons.

The 2026-07-21 intraday trigger integrity fix has completed implementation.

- Minute confirmations use boundary samples plus continuity checks, tolerate normal polling jitter, and reject lunch/service gaps.
- Breakout chase protection anchors to `breakout_price`, pullback to `price_max`; explicit incompatible anchors are blocked before automation.
- Volume confirmation is a conservative same-time intraday estimate; market/sector conditions without reliable real-time context require manual confirmation.
- One polling round persists one quote sample per code, and samples remain available for at least 10 natural days of audit.
- Pullback/reclaim rules are two-stage: the observed window must touch the pullback zone without breaking its floor, then price may reclaim above the zone within the chase guard. Exact one-tick equality is not required.
- Automatic candidates require a complete structured rule, fully machine-evaluable invalidation, and satisfiable stop/entry/target geometry. Market breadth, sector strength, policy, announcements, orders, and other thesis evidence cannot be automatic hard gates.
- Automatic buy and pending-sell conditions use the same fail-closed semantic checks. Implicit natural-language conjunctions, event/fundamental clauses, mixed indicator/price text, non-positive protection prices, false-like strings, and impossible per-branch price ranges cannot execute.
- Pullback confirmation cannot be disabled. Above-zone reclaim requires an auditable minute-track reclaim branch; `any_of` branches cannot borrow reclaim permission from another branch.
- Candidate reviews that change execution fields require a complete replacement rule; the service regenerates the displayed trigger summary from that rule so UI text cannot diverge from execution.
- Tracker and live execution use independent outcome state machines. Schema v27 rebuilds live status from candidate/trade records without changing tracker execution fields.
- The trigger monitor uses both a process-local lock and a host-level `flock`; duplicate provider timestamps cannot advance stop-loss confirmation.
- Tracker JSON mutations now use a shared cross-process lock, reload-before-write, one atomic outer save, and a persisted execution outbox. A crash or SQLite commit failure leaves a replayable event instead of silently splitting tracker and relational state.
- Tracker mutation depth is thread-local, corrupt JSON fails closed without overwriting the source file, and same-day reopen/repeated reduction records use unique lifecycle IDs.
- Tracker and live account semantics remain independent: a tracker add-position signal cannot silently become a first-entry live buy when the live account does not hold that symbol.
- Schema v28 persists add-position semantics in the live trigger pool. Schema v29 marks pre-v28 candidate semantics unknown until the original tracker item confirms them; unresolved legacy rows block instead of being guessed as first entries.
- Schema v30 enforces one live candidate per account/tracker-item chain and rewires outcomes when cleaning any historical duplicate rows.
- Schema v31 validates candidate/trade links by account and code, repairs orphaned live outcome links, merges duplicate live holdings with weighted cost, and enforces one holding per account/code.
- Schema v32 adds an account-reset epoch fence. Candidates from an older or unknown account epoch cannot execute until the current tracker explicitly resynchronizes them.
- Manual trades, account resets, and minute-triggered live buys share one cross-process account write lock. Live trade IDs use a persisted monotonic sequence, and account reset clears candidate/outcome links before deleting current live history.
- Automatic technical conditions reject stale factors, missing indicator fields, signed-threshold parse loss, ambiguous RSI wording, and simultaneous `all_of`/`any_of` definitions.
- Blocked candidates are persisted as blocked in both tracker and live pools from creation, but remain explicitly archivable and eligible for normal expiry; diagnostics count blocked tracker/live rows and unsynced execution outbox events.
- Invalid or non-positive position sizes block instead of becoming default trades. Corrupt tracker JSON is never presented as an empty account and appears as a diagnostics error.
- Tracker JSON readers share one structural validator. Pending execution-outbox rows require the full item/code/position/result contract and remain pending if replay cannot validate them. Automatic candidate expiry synchronizes tracker JSON, live candidates, and tracker/live outcome audit states in the same pipeline transaction.
- Legacy bulk activation and direct tracker-state writes are disabled; opening, adding, reducing, closing, DB restoration, and old-lot merging all pass through the same locked PositionTracker API.
- Diagnostics now expose blocked rules, stale monitor heartbeat, per-symbol quote rejection reasons, quote source, and orphaned live audit rows.
- Historical live links without a code-matched surviving `live_trades` row remain truthfully non-executed/orphaned; v31 removes unsafe IDs, and date/price are never reconstructed without an authoritative trade.
