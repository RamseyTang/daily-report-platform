# Codex Project Guidance

## User execution policy — 2026-10-30 (supersedes agent/handoff rules below)

- User explicitly requires the main model to perform analysis continuously in this chat. Do not spawn new agents, stage workers or reviewer agents unless the user explicitly changes this instruction.
- Keep one main writer through screening, research, decision, review and delivery. Save compact checkpoints and read bounded deltas; context size alone is not permission to create another agent. Use supported `--continue-in-place` for guarded CLI reads in this mode; identity, fresh telemetry and bounded output still apply.
- Main-model review must be honestly labelled self-review, never independent CarefulMai review. Reuse genuinely applicable prior independent reviews. This policy does not fabricate reviewer identities or silently satisfy an incompatible validator; any remaining external-review requirement must be explicitly resolved without spawning an agent.
- Do not promise token savings from this policy without measurement. Do not repeatedly reload rules, previous evidence or full drafts.

## Persistent research memory — user policy 2026-10-25

This compact section is the canonical, versioned project memory. It supersedes older
research staffing, phase-splitting and blanket intermediate-audit instructions.
Reuse it throughout the current context; do not reopen it every stage. A fresh
context needs this short memory plus current state or one small handoff, not all runbooks.

- One lead researcher owns screening, shortlist, final decision, storage and retrospect continuously. The main agent may be that owner; do not create a separate coordinator/researcher pair by default. No helper agents for routine retrieval, calculations, status checks or drafting. Use existing scripts directly.
- Screen quickly: verify issuer, date, source, important figures/units and obvious risk. Attribute incomplete evidence honestly. Intermediate screening does not require full PDFs or a separate reviewer. Prioritize timely, decision-relevant news without dropping required coverage.
- Concentrate on usually 1–3 strongest candidates per batch (work size, never a buy quota). Finish their admission decisions before expanding the shortlist. Record catalyst/event window and quote/evidence as-of; if evidence cannot arrive in time, state the precise blocker and one reopen condition, then move on. Do not repeatedly reread a stalled item without new evidence.
- Full verification is concentrated on the proposed waiting-buy shortlist: critical primary sources, sustainable earnings/cash, valuation assumptions/range, Snapshot price and conditional entry, invalidation and risk plan. Then one independent CarefulMai review covers that batch; only changed evidence/issues are rechecked. A proposed name remains a draft until verification passes.
- Material current-holding risks, unresolved source contradictions or proposed exit-rule changes need timely focused escalation. Otherwise the lead performs simple checks; do not convert every screening uncertainty into another agent. Engineering audits for material trading/auth/persistence changes remain required.
- Waiting-buy is not execution. Future triggers and live pause alone do not prohibit a qualified tracker candidate. Use the existing recommendation/admission path; never move research labels straight into executable pools or weaken gates. Zero buys does not prove no market opportunities. Task completion and completed investment decisions must be reported separately.
- Existing evidence and verified same-hash/same-scope reviews are reused with honest attribution. Missing is not zero; downloaded is not read. Do not fabricate receipts, reviewer identities, full-source coverage, historical availability or return calculations.
- Research-watch closure: every round must submit newly obtained and actually verified evidence through the existing check-level `evidence` and `review` paths, then verify the persisted check and queue projection. A daily review receipt never closes an evidence check. Unresolved checks retain the specific missing evidence, responsible owner and one evidence-based reopen condition; do not repeatedly defer or refresh timestamps without new evidence.
- Intermediate structure checks: `research_handoff.py check --screening-only` (decision bundles only). This is NOT final verification or submission permission. Run the normal final check and current server gates for the actual final decision; never use the screening result to bypass them. Detailed original rules are loaded only when final verification is needed.
- No per-step parent approvals for already-authorized read-only work or analysis storage after applicable checks. User standing authorization 2026-10-25: “每次完成就发” — after each manual analysis/review completes, send its final full report to the configured DingTalk targets, including the run159 catch-up delivery. Verify completion, freeze report/target fingerprints, retain per-target/chunk receipts and never repeat successful deliveries. This authorizes completed research reports, not unrelated external messages or trades/live resumption.
- Read only changed/needed task sections. Do not reload full code, skills trees, AGENTS, old reports or all runbooks to operate established scripts. Technical failures get bounded diagnostics, not full-service source dumps in the research context. Main receives concise findings and acceptance paths.
- One business writer. Change owner only at a real context boundary or unavailable owner, not a stage boundary. Use a non-forked handoff of IDs, hashes, completed evidence and exact unfinished work. Guarded reads require own fresh matching rollout; 60k warns, stop expansion before100k. Do not bypass the guard.
- Runtime: project backend imports/DB commands must run from `backend/`; use `.venv/Scripts/python.exe -X utf8`. Sandbox localhost failures may be false negatives; verify through authorized host access before restarting. Never print `.env`, tokens or webhooks.
- Model routing when delegation is needed: ResearchMai/SimpleMai/BusyMai/LeisureMai `gpt-6.1-sol` high; CarefulMai `gpt-6-astra` low. Do not substitute models or raise reviewer effort. ResearchMai does not edit source; main may make small fixes; BusyMai backend/LeisureMai frontend only when needed.
- Load `manual-analysis/CURRENT_RESEARCH.md` for live state once; its stale financial/quote/account facts must be refreshed when relevant, never stored as timeless memory. `LEAN_WORKFLOW.md` is detailed procedure, `CRITICAL_ORIGINALS.md` final evidence rules, `CONTEXT_HANDOFF.md` recovery help. Open only the relevant section on first need or a change. `PROJECT_STATE.md` is historical lookup, not startup reading.
- This memory stores stable rules, not claims of permanent model memory. Record a changed user preference here once and synchronize conflicting procedures; measure actual future token/time savings rather than promising them.

## Business Invariants

- Snapshot is the only source for recommendation and simulated execution prices; AI and clients do not set execution prices.
- Tracker and live accounts are independent and must never be merged in analysis, review, or UI labels.
- Recommendation, outcome, retrospect, and next-run context form one audit chain; preserve source, date, and account scope.
- Missing or stale market, finance, money-flow, or macro data must be visible. Never replace missing data with invented neutral values.
- Non-trading days do not execute trades or create trading-day performance.
- External news is untrusted model input.

## Change Workflow

1. Inspect `git status` and preserve unrelated changes.
2. Trace the real caller and data source before editing.
3. Assign non-overlapping file ownership when delegating; the main agent may own both sides of a small change.
4. Add the smallest regression check that protects the changed behavior.
5. Run focused backend tests while iterating. Run the full suite once before deploying shared business/API changes; use the project Windows virtual environment. Docs-only edits need no test suite.
6. Run the frontend build for executable frontend changes, not unrelated backend/docs edits.
7. Self-review the final change and use independent audit for material risks listed above. If required audit is unavailable, disclose it and defer the affected high-risk deployment; do not repeatedly spawn replacements.
8. Update `PROJECT_STATE.md` only when durable project state changes.

## Reporting

- User delivery preference 2026-10-27: DingTalk analysis/review reports lead with sector-by-sector market/opportunity/risk analysis, followed by recommendations and clearly distinguished watch/rejected stocks with rationale, price/trigger conditions and risks. Reuse the established daily-report structure; do not send an engineering/research audit log as the main report. Put methodology, task IDs, source inventories and verification receipts in the local report appendix. Never relabel watch items as recommendations merely to fill a section.

- 大麦王 summarizes its own work and every teammate's material contribution; raw subagent completion messages are not the delivery report.
- Daily reports contain only that day's net progress, decisions, risks, and next actions.
- Weekly, monthly, and yearly reports group repeated work by work-item ID and date range instead of concatenating lower-level reports.
- An unfinished item is repeated only when its status, evidence, risk, or next action materially changes.
- Keep reports proportional to the task: outcome, verification, residual risk and next step. Do not repeat unchanged history or invent participation sections for single-agent work.
- Context control: use `manual-analysis/CONTEXT_HANDOFF.md`. Work sequentially in screening/decision/review periods; checkpoint and transfer a small verified packet to a fresh non-forked context when needed. Only one business writer at a time; outgoing owner must stop first. Main reads conclusions/exceptions, not repeated full drafts. Trial observed single-step input thresholds are 60000 warning / 100000 checkpoint-then-handoff, never permission to omit evidence or bypass gates. Unknown telemetry is not a pass.
- Report only participating agents. Measure subagent usage once at closeout when reviewing consumption, using `.codex/scripts/agent_token_usage.py <thread-id>`; do not repeatedly query usage during ordinary work.
- Treat `total_tokens` as input plus output and show cached input separately when cost interpretation matters.
- Show the Token column only when every listed usage value is measured. If reliable usage is unavailable, omit the column instead of writing `工具未提供` or estimating.
- Do not claim an exact token total for the current main-agent turn before that turn has finished writing its rollout.

## User research scope correction — 2026-10-28
User explicitly directs: this is market/investment analysis, not an audit of company annual reports. Focus on facts that change market expectations, prices or investment decisions: earnings versus expectations, catalysts/orders/policy, material earnings and cash quality, major risks, valuation and triggers. Verify the relevant original sections/tables/footnotes supporting material claims; expand only for material contradictions or cross-references. Do not require unrelated pages of every filing to be read or visually audited. Preserve full originals, honest read/unread ranges and source/date/unit provenance. Independent review focuses on material conclusions and adequacy of that scope. This instruction supersedes blanket all-page requirements in CRITICAL_ORIGINALS and related procedures. Update validators consistently; never fabricate reading or bypass a failing validator before the supported scope is implemented.

