# Project State

Updated: 2026-07-26

## Current Baseline

- Stabilized baseline commit: `1b0c8cb`.
- The working tree contains an active, uncommitted data-source and factor-coverage change. Do not discard it.
- Backend full regression suite passes.
- Frontend production build passes; the remaining Sass legacy API and bundle-size messages are non-blocking warnings.
- The run#88 cross-process progress mismatch is closed. Pipeline status now reconciles against the newest persisted run/task state, uses a host-level single-flight lock, and requires explicit resume when a database `pending/running` row has no live worker lock.

## Current Data Health

- CNInfo is the canonical A-share announcement source. Retired CLS/SSE/SZSE direct endpoints and AlphaVantage are disabled by default.
- CPI, PPI, PMI, and LPR use the current AKShare contracts and select the newest reported period.
- Candidate factors use local K-line/quote data first. Remote money/finance factors join ranking only when the whole candidate set is complete; otherwise ranking uniformly falls back to local factors.
- Money flow uses Sina's per-stock main-flow data. Batch finance uses Sina's five-period lightweight JSON response with hard per-call timeouts; report period and publish date must both be on or before the target date. AData remains explicit opt-in outside the hard-deadline batch path.
- Same-day valid remote factors are reused. Quarterly finance cache is reusable for at most seven days and stays labeled `finance_cache`; money flow must match the exact target trading date.
- Remote candidate enrichment has a 90-second batch budget and at most eight concurrent workers. Concurrent coverage relies on the hard deadline instead of an order-dependent cross-stock circuit breaker.
- Candidate diagnostics split money-flow and finance coverage, source distribution, budget, upstream-empty, unsupported-market, and missing-report-date reasons. Partial remote coverage still ranks the full pool with local factors.
- WallstreetCN live items use per-item `uri/id`; the fixed channel URL no longer collapses hundreds of messages into one cache row.
- Industry and concept fund-flow data use Eastmoney where available and independently fall back to THS. THS uses HTTP internally and is explicitly labeled `secondary_low_transport`; missing data remains visible.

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
