# Research Watch Queue

## Check-level closure (October 21 implementation; deployment requires audit)

The authenticated queue API and Strategy Lab page now expose one task per actual
check gap. Tasks reuse the existing journal and attempts. Their identity includes
the item and check evidence, so changing an unrelated journal note does not reset
retry limits. Unsupported checks, financial originals and combined valuation
checks route to a named manual evidence owner; conflicting sources route to an
explicit review. Exact `current_quote` supports the existing bounded collector.
Collection never approves evidence. Source failures, leases, retries and exhausted
work remain explicit; collected work waits for review instead of fetching again.

Use `POST /api/strategy-metrics/research-watch/tasks/{task_id}/evidence` with
`expected_revision`, unique `request_id`, `owner`, `note` and `sources` (each has
`source_ref`, offset-aware `available_at`, `scope`, `summary`). This records raw
attested evidence. Then call `/tasks/{task_id}/review` with `expected_revision`,
unique `request_id`, `attempt_token`, actual `reviewer`, `decision`
(`approve|reject|conflict`) and evidence-based `reason`. Approval additionally
requires explicit `available_at` and fresh `valid_until`. The server appends a
new immutable revision containing source evidence, prior check and review record.
Identical request IDs and payloads are replay-safe; changed payloads return409.
Refresh after409 and explicitly review the current revision before resubmission.

Conflict approval needs at least two distinct sources and a `resolution` containing
all `source_refs`, `selected_source_ref`, `scope` and `reason`. Existing conflict
sources cannot be dropped. Old quotes stay in the audit; the selected quote's
provider timestamp alone must establish quote freshness. `current_quote` requires
provider time within15wall-clock minutes and validity ending no later than that
provider time plus15minutes; closed-market old quotes cannot become live evidence.
Unparseable provider timestamps may be rejected and replaced through manual
evidence submission, but cannot be approved by substituting fetch time.

Whole-artifact import remains available for new attested research records and
ordinary thesis metadata. Existing checks and their audit cannot be rewritten,
removed or relabeled through PUT/CLI to bypass review. Existing item identities
and expiry cannot be renewed, archived/rejected items cannot be reopened, and
items must be archived instead of deleted. A new thesis requires a new identity.
Imported initial evidence remains a caller attestation, not a system review or
machine proof of the source's truth. Imports cannot supply server review history,
daily receipt history or review counters, including on newly added checks/items.
Across repeated conflict decisions, every original source reference and its
recorded availability, scope and summary must remain unchanged. A corrected
source needs a new versioned reference; it cannot overwrite counter-evidence.
Expired items remain visible and never reopen through collection or approval.

New daily contexts freeze the same check tasks without network calls or writes.
They include a bounded `ready_items` set for substantive candidate assessment in
`research_dispositions`; optional gaps do not block results independent of them.
Critical gaps or unresolved event risk still block readiness. Readiness is research
review only, never tracker admission, an order, a score threshold or permission to
resume live trading. A journal-only code still needs the normal candidate and
snapshot path before a buy can be considered.

After successful application, new `closure_version:1` contexts sync review receipts
back to the journal idempotently, with owner, reason, due date and deferral history.
Thesis rejection closes the research item. Two unresolved reviews escalate tasks
to manual action and prohibit another plain deferral. Receipt synchronization never
promotes checks or extends expiry. A changed journal returns an explicit sync
conflict for reconciliation; it never reruns business application. Historical
frozen tasks retain their original contract. No production records are migrated
or fetched by this implementation's fixture validation. Earlier sections below
describe the historical rollout; their no-review limitations are superseded here.

## Daily Review Integration (October 15)

New manual decision inputs freeze `research_watch` from the journal using a
read-only connection. Expired unresolved items remain visible for audit but do
not enter the actionable due queue or require another daily review receipt;
missing/corrupt storage is explicitly distinguished from an empty backlog.
Before submission, provide top-level `research_watch_review` using the embedded
receipt schema. Every due ID needs a result or explicit deferral, evidence
reference, owner, concrete next action and next review timestamp. Receipts are
persisted with the task output; they do not change checks or permit execution.
Publish reviewed checks and changed deadlines through a new CAS journal revision
using the existing import command. Do not repeatedly defer without reporting the
blocking reason; do not extend expiry simply to make an overdue item disappear.
Existing frozen tasks without this context retain their original contract.
An unavailable journal requires an explicit unavailable_reason, not a claim of
zero due work. No automatic recovery scheduler or trading promotion was added.

The evaluator is a pure research-only projection, not the executable tracker
watchlist. The journal/API and explicit quote recovery are documented below;
the October15 daily integration reads the journal without modifying it.
No research row creates an order or changes production ranking. The user's live
pause and all trade admission gates remain unchanged.

## October 23 backlog lifecycle correction

The UI defaults to active observations and check tasks; a history toggle retains
archived, rejected and expired records with their unresolved gaps. Closure of a
research item does not prove its evidence gaps were solved. Counts distinguish
active work from closed historical tasks. Expiry never renews a thesis or approves
evidence. Existing frozen contexts are not rewritten.

Collected realtime quotes cease to be reviewable after the provider timestamp's
15 minute validity window (or if provider time is invalid). Their evidence stays
in the attempt audit; bounded retry/backoff applies to collection again, rather
than leaving unapprovable evidence in an endless awaiting-review state. Fresh
quotes still need explicit independent review. No automatic recovery scheduler
is added: recovery is triggered through the explicit API/CLI.

Actual October 23 revision4 backlog: eight active observations,22 active checks:
eight stale quotes, eight combined financial checks, five financial originals
and one source conflict. Sixteen other gap tasks belong to closed history.
These counts are an observation, not permanent state or a claim of resolution.
Financial, contract and conflict checks require real evidence and a recorded
review; repeated daily receipts do not collect or approve those facts.

## Run

From the repository root:

```powershell
.\backend\.venv\Scripts\python.exe -X utf8 backend/scripts/research_watch_queue.py reports/research/2026-10-09_watch_queue_seed.json
```

Output goes to stdout with the input SHA256. Source files are never overwritten.
The seed is a historical planning baseline, not current quote validation. Advance
`as_of` explicitly when reviewing; never treat a saved projection as live status.
Create a new dated input to preserve the previous decision and evidence version.
The seed's midnight decision_at is an illustrative planning epoch, NOT a claim
that research occurred or was available at midnight. Historical base scores come
from different frozen batches and only exercise queue ordering; do not treat
their cross-date comparison as a validated priority model. Empty events mean
events have not been populated in this sample, not that companies have no risk.

## Contract

- Root: schema_version=1, offset-aware as_of, supplement_budget (0..20), candidates.
- Candidate: unique id, code, name, thesis, why_not_buy, source_ref, base_score
  (finite 0..100), decision_at, review_due_at, expires_at, review_condition,
  invalidation_condition, checks, optional events and disposition.
- disposition: watch (default), rejected or archived. Expiry never promotes.
- Each check: field, required boolean, status (ok/missing/stale/conflict).
  An ok check also needs source_ref, available_at and valid_until. Evidence with
  future availability is rejected; expired evidence becomes stale. These are
  caller attestations, not automatic verification of source truth.
- Each optional event: event_id, direction (positive/negative/neutral/unverified),
  scope (direct/sector), source_ref and available_at. Reuse one event_id for
  duplicate reporting. Contradictory identities are rejected, not silently merged.
  Stable identity assignment remains a researcher responsibility in this version.

## Queues

Opportunity: active, no critical gaps and no negative/unverified events. It means
research priority only, never permission to trade. Separate price/valuation and
execution checks still apply outside this tool.

Risk: negative or unverified events, independent of opportunity score. Supplement:
critical gaps without unresolved event risk, ordered by research score and bounded
by supplement_budget. Optional gaps stay visible but do not block research.
Due: all active rows at or beyond review_due_at, including blocked/risk items.

Shadow-only score: supplied base + up to12 direct-event points + up to3 sector
points, capped100. A repeated event adds no points. These weights are unvalidated
research assumptions; do not use them to replace production rankings.

## Remaining Integration

Batch two adds independent revision storage and explicit quote recovery below.
Company filings, valuation and combined checks still need manual evidence; no
automatic field promotion is implemented. Provider fallback, scheduled
recovery, automatic event identity and production old/new ranking comparison
remain pending. No claim of token savings or strategy uplift. Before deployment:
independent audit for persistence and API integration, focused plus full
regression, forward paired quality/cost validation. Never put research rows into
executable pending-buy tables.

## Batch Two: Versioned Journal And Quote Recovery

Batch-two backend routes are deployed and authenticated GET smoke-tested.
The initial deployment journal was empty (revision0); no illustrative records
were imported. Batch three below records subsequent reviewed imports and UI.
There is no scheduled recovery.

Storage is isolated at backend/data/research_watch.sqlite3, separate from both
trading accounts and the forward observer. Each accepted import appends an
immutable full revision with server-recorded timestamp and digest. Clients send
expected_revision; stale writes fail with409 rather than overwriting another
review. Older as_of revisions and illustrative sample imports are rejected.
GET projects expiry and staleness against current server time, not saved as_of.
Deleted rows remain in older revisions; history is not an execution ledger.

Authenticated routes (existing require_admin):

- GET /api/strategy-metrics/research-watch: current artifact, projection and
  latest100 attempts, each bound to its source revision.
- GET /api/strategy-metrics/research-watch/revisions: latest100 revision digests.
- PUT /api/strategy-metrics/research-watch: {expected_revision, artifact}.
- POST /api/strategy-metrics/research-watch/recover: explicit bounded quote pass.

CLI, after deployment approval:

```powershell
.\backend\.venv\Scripts\python.exe -X utf8 backend/scripts/research_watch_store.py status
.\backend\.venv\Scripts\python.exe -X utf8 backend/scripts/research_watch_store.py history
.\backend\.venv\Scripts\python.exe -X utf8 backend/scripts/research_watch_store.py import <reviewed-artifact.json> --expected-revision 0
.\backend\.venv\Scripts\python.exe -X utf8 backend/scripts/research_watch_store.py recover-quotes
```

The CLI is a local operator tool, not a remote authentication boundary. The
illustrative seed cannot be imported. A researcher must create genuinely reviewed
records with actual review timestamps and explicit evidence/source limitations.

Recovery only supports the exact `current_quote` critical check. A quote cannot
resolve `current_price_and_valuation`, a financial statement, a contract or cash
receipt. Unsupported checks remain visible for manual work. Per pass, candidates
are bounded by supplement_budget; per revision/item/field, at most3 attempts.
SQLite claims prevent duplicate concurrent acquisition; abandoned claims become
retryable after5minutes. Failure backoff starts60seconds and doubles. Success is
held for1hour; another call is needed to retry. There is no background scheduler.
All network calls occur outside the storage transaction through the existing
read-only Tencent research adapter. Provider exception messages are not stored.

Positive finite prices are stored only as raw `collected` evidence requiring
review. That status does NOT establish same-day freshness, tradability or source
timestamp validity. Checks stay blocked until an explicit reviewed new revision;
late results from prior revisions cannot mutate the new artifact. Production
snapshots, factors, candidate ranking, tracker and live accounts are untouched.

## Batch Three: Queue Page And Reviewed Backlog

Open /strategy-lab for observations, critical gaps, review deadlines and recent
revision-bound recovery attempts. Refresh failures retain the last result with
an explicit warning. Quote recovery needs confirmation; cancellation sends no
POST. The page cannot approve evidence, edit revisions or execute trades.

The October9 reviewed artifact (reports/research/2026-10-09_watch_queue_reviewed.json)
is now revision1: four real follow-up records, not four completed fresh company
analyses. All scores are zero rather than reusing incomparable old batch scores.
Empty events do not mean no risks: event_risk_review is explicitly missing.
Due October12 and expiry October19 are stored deadlines, not scheduled callbacks.
One budget3 pass collected three raw quotes; all four records remain blocked.
Future evidence approval requires an explicit reviewed new revision using CAS.
