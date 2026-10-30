# Token-Efficient Manual Research

October25 user policy supersedes older staffing: use AGENTS.md Persistent research memory once per context. One lead researcher (the main agent may own research) handles routine work. Simple checks during screening; full source verification and one batch independent review for the proposed waiting-buy shortlist. Escalate urgent holding risks or material contradictions separately. Do not read this whole file at startup or repeat technical source inspection, coordinator approvals or stage-based agent replacement. See the short memory for final-gate and context boundaries.


October23 execution update: [LEAN_WORKFLOW.md](LEAN_WORKFLOW.md) is the default
operational order. Start with [CURRENT_RESEARCH.md](CURRENT_RESEARCH.md), preflight
the deliverable path, and score/dispose each genuinely read news batch immediately.
New scoring CLI progress checks reject title-only drafts. Scope deep originals by
the decision they can change; preserve all mandatory checks once selected. Reuse
verified conclusions instead of repeating complete screening, scoring or reports.
This supersedes older phase-splitting advice, not evidence or execution controls.

October16: [bounded context handoff](CONTEXT_HANDOFF.md) is the default phase-boundary
workflow. Existing frozen evidence/receipts stay authoritative; short packets and
observed-input advisories do not authorize submission or prove savings. Keep one
writer at a time and separate technical recovery logs from investment analysis.

## Default Entry (September23)

October3 update: use batch `research_workspace.py record`, persist each reviewed
batch with `progress`, and recover with `resume` before rereading evidence.
Use `research_quality.py` compact artifacts and assertions for experimental stage
projections. Existing `manual_task_read.py wait` remains the single polling helper.
Do not introduce a second polling loop or dump full projection artifacts by default.

Use [RESEARCH_WORKSPACE.md](RESEARCH_WORKSPACE.md) for the implemented compact
reader, immutable evidence workspace, explicit reading receipts, incremental
thesis comparison, checkpoints, canonical report rendering and shadow evaluation.
These are now the default tooling path, not optional advice to dump full tasks.
No automatic trading/notification writes or semantic news filtering are enabled.
Forward 3-5 run quality/token validation remains pending.

## Context and Roles

- October10 user-approved routing supersedes all-Astra defaults: ResearchMai,
  SimpleMai, BusyMai and LeisureMai use `gpt-6.1-sol` with `high` effort;
  CarefulMai and bounded complex investment review use `gpt-6-astra` with `low`.
  Do not silently substitute models or increase Astra effort. Main-session settings
  stay app-controlled; existing agents are not automatically reconfigured.
- Routine work uses one lead researcher; the main agent may own research directly.
  Escalate material holding news, source conflicts, financial inconsistencies,
  proposed new buys and exit-rule changes to Astra review. Independent reviewers
  inspect primary evidence and counterarguments, not just the author's summary.
  Only the designated owner submits/applies tasks. Sample excluded candidates for
  missed opportunities; holdings and material risks are never filtered by low rank.
- Code computes indicators, valuation arithmetic and portfolio metrics. Sol handles
  bulk reading, extraction and initial assessment; Astra handles consequential
  interpretation. Extra roles must have bounded, nonduplicative evidence scopes.
- Do not fork the full historical chat into workers by default. Hand off market
  date, run/task IDs, current state, constraints, evidence paths and unresolved issues.
- Keep complete evidence in the project. Return conclusions, source paths and
  exceptions rather than raw payloads. Do not reread unchanged history every step.
- These rules do not replace README research methods or business invariants.

## Read-Only Tools

Run from backend with `.venv/Scripts/python.exe -X utf8`:

```text
scripts/manual_task_read.py status --limit 10
scripts/manual_task_read.py status --task 359
scripts/manual_task_read.py resume --task 359 --run 138
scripts/manual_task_read.py wait --task 359 --run 138 --timeout 300 --interval 30
scripts/manual_task_read.py manifest --task 359
scripts/manual_task_read.py section --task 359 --section news --limit 50 --offset 0 --sha256 <manifest hash>
scripts/manual_task_read.py section --task 361 --section state_audit --index-only --sha256 <manifest hash>
scripts/manual_task_read.py section --task 361 --section state_audit --pointer /account --sha256 <manifest hash>
scripts/manual_task_read.py section --task 359 --section news --view text_groups --limit 50 --sha256 <manifest hash>
```

The helper never submits, applies, refreshes or notifies. It reads the local admin
credential without printing it. Status output is projected even on old servers.
Input-pack endpoints require the updated backend; do not silently fall back to
dumping full tasks. Existing API responses remain unchanged unless compact=true.

Resume reads the exact task once and returns a next-step advisory, not an execution
authorization. Wait polls only applying/finalizing states (default30s, maximum1hour),
then emits one summary at an actionable state or timeout. Pending/submitted tasks
need research/verification, so return immediately. Errors, unknown notification
outcomes and identity mismatches never cause automatic retries or mutations.
The wait is foreground and ends with the process; it is not a scheduled monitor.
Each HTTP request has a30s timeout, so total time can exceed the polling deadline
by the final request duration. A timeout is not successful completion.
Always supply --run when the run ID is known. The tool does not discover replacement
tasks or certify whole-run completion. Re-run resume after an interruption; do not
trust an old local checkpoint or resubmit an applied task.

The manifest lists every top-level section and its character/item counts. It is
not analysis evidence or a freshness certificate. Fetch all required sections;
follow next_offset until null for complete array coverage. Preserve news indices
using offset + page index. Reuse the manifest hash across reads; HTTP409 means
reload the manifest and reassess affected conclusions, not blindly retry apply.
Objects are returned whole, without silent truncation. Read full task details when
full errors/results are needed. Avoid model-driven short-interval polling.

Nested audit reads use a JSON Pointer relative to the named section. Discover real
keys via --index-only (the /account example is illustrative, not a guaranteed key).
Escape slash in a key as ~1 and tilde as ~0. A nested index is still only a directory;
read relevant fields and all required guardrails before conclusions.

The optional text_groups view shares only identical title AND nonempty content.
It preserves every original zero-based array index and all remaining metadata per
member, including source, URL and date. Missing bodies and non-object rows remain
separate. It is lossless text reuse, NOT semantic event deduplication or permission
to propagate scores across dates/sources. No news is filtered. Small unique rows
can become larger in this view; use raw when grouping does not help. On task359,
1409 news produced1409 groups: no duplicate reduction is claimed for that sample.

## Quality Gates

- Read workflow guardrails, relevant state audit and source-health information.
- Preserve source/date/account identity, pending orders and core/T constraints.
- Holdings and major issuer events need original-source checks, not summaries alone.
- A page is not a full screening pass. Never score unread news as if reviewed.
- Keep missing/stale data explicit. Existing audit refresh and pre-submit checks
  remain mandatory; this read-only helper cannot satisfy them.
- Resume from actual task state. Applied tasks must not be submitted/applied again.
- No changes to prices, thresholds, trading, evidence ratings or notifications.

## Measurement and Remaining Work

Compare 3-5 complete runs: main plus worker input, cached input (a subset), output,
model calls, evidence coverage, failures and duplicate applications/notifications.
Character reductions are not token/billing savings. No measured daily savings yet.

October10 routing trial: retain the existing same-model pair checks unchanged.
Cross-model comparisons need a separately versioned experiment with the same frozen
input, cutoff, market date, tool access and reviewed labels, while explicitly
recording different models and reasoning efforts. Compare critical-risk omissions,
unsupported actions, factual/date/account errors, excluded-candidate misses and
total team usage including escalation and rework. Begin with 3-5 shadow runs;
this is preliminary workflow evidence, not proof of investment returns or unchanged
quality. Do not apply both trial and baseline outputs, alter production ranking,
or resume live trading. The cross-model evaluation harness is not yet implemented;
approved role defaults do not mean this experiment has passed. API token prices
do not establish Codex subscription quota savings.

Implemented: read-only state-aware waiting and resume guidance for exact task IDs.
Implemented: nested audit directories/reads and lossless exact-text news groups.
Implemented September23: bounded client views, compact diagnostics/pipeline,
local evidence receipts/delta hints, thesis changes, immutable checkpoints,
canonical report renderer and quality comparison gate. Identical normalized-title
groups are shadow-only; no claim of semantic clustering or measured daily savings.
Deferred by design: automatic whole-run writes and semantic event filtering;
these need separate evidence-quality evaluation. Do not treat this
read-only first batch as an autonomous runner or a complete research optimizer.
