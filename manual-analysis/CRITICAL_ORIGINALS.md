# Critical Originals: Decision-Relevant Verification

## October 28 user correction (supersedes blanket full-page rules)

This is market/investment research, not a financial statement audit. Verify the
facts capable of changing this round's market or investment conclusions: earnings
surprises, catalysts, material earnings/cash quality, risks, valuation and triggers.
Read the relevant complete sections, tables and footnotes; expand for material
contradictions or necessary cross-references. Do not scan or audit unrelated pages.
The full official original, hash and physical page inventory remain mandatory.
Downloaded/extracted pages remain unread until actually acknowledged.

Existing immutable checkpoints default to legacy `verification_mode: "full"` for compatibility. New CLI freezes require an explicit mode, with `decision_scope` as the normal investment-research choice; omitted mode is rejected before saving, rather than silently requesting full-document work. Explicit full mode is reserved for a justified whole-document question. Opt into
`"decision_scope"` explicitly, keeping all existing pages, receipts, visual reviews,
provenance and unresolved conflicts. Add the fields below to that source (example
only; use actual conclusions, pages and findings). `claims[].pages` includes the
complete relevant tables/footnotes and needed context, not only the quoted line.
Known material counter-evidence belongs in `counter_evidence.pages`; an empty list
needs honest findings explaining why none is relevant. No separate whole-report
search or audit is required. Every material conclusion from this source must be
represented; inventory and independent reviews assess this sufficiency.

```json
{
  "verification_mode": "decision_scope",
  "original_complete": true,
  "source_url": "ACTUAL_OFFICIAL_ORIGINAL_URL",
  "retrieved_at": "ACTUAL_RETRIEVAL_TIME",
  "decision_scope": {
    "decision_ref": "candidate/risk-or-valuation-conclusion",
    "relevance": "How these facts can change the current market judgment",
    "complete_sections_tables_footnotes": "Relevant section/table boundaries and footnotes checked",
    "cross_references": "Necessary related sections checked, or why none are needed",
    "limitations": "What this bounded verification does not establish",
    "claims": [{
      "conclusion": "The material claim supported by this original",
      "pages": [12, 13],
      "citations": [{"page": 12, "quote": "EXACT_SUBSTRING_IN_PAGE_TEXT"}]
    }],
    "counter_evidence": {"pages": [14], "findings": "Known material contrary facts and resolution"}
  }
}
```

The existing `interpretation.independent_review` must still have a distinct real
reviewer, accepted verdict and specific notes. That same review also records
`scope_adequate: true` and `scope_hash: research_evidence.scope_hash(source)` after
checking the actual scope, complete related tables/footnotes, material contrary
evidence and conclusions. Compute the hash only after finalizing the source's scope
and interpretation; it binds the exact original/text/scope/claims. A changed claim,
scope, original or interpretation requires the corresponding review update. The
hash is an integrity binding, never an independent review by itself.

Migration: copy the latest immutable ledger into a new working JSON, preserve the
full original inventory and all genuine receipts, add these scope fields only to
sources being narrowed, obtain the actual focused independent review, then run
`freeze` and normal `check` on the new hash-named checkpoint. Do not manufacture
receipts for excluded pages or delete existing conflicts. Same unchanged scoped
evidence/review can be reused; old full ledgers do not pass automatically.

Both `research_evidence.py check` and the normal `research_handoff.py check
--evidence ...` use this scope. Missing selected-page text/visual checks, source
changes, missing pages, unresolved conflicts or absent/stale independent scope
review still block. `remaining`/`next_unread` retain ALL unread intervals for honest
inventory; `required_remaining`/`next_required_unread` identify blocking work.
`outside_scope_unread` stays visible without blocking unrelated analysis. Success
means verification recorded for these conclusions; never claim the entire original
was read. Submission/trading authority remains false; all existing server and
Snapshot/account gates still apply.

## Applicability — October25 user policy

Apply source/interpretation verification within the selected decision scope to the final proposed waiting-buy shortlist and material trading/holding conclusions. During ordinary screening, the lead checks identity/date/source/units/risk directly; do not require full-document reading or independent reviewers for every item. The CLI screening-only check is preliminary and cannot authorize submission or entry. Do not invent a nonempty critical inventory merely to run an intermediate check. Final normal-check requirements below remain enforced; retain incomplete sources and escalate real gate conflicts instead of fabricating a pass. Use one independent review of the selected batch and reuse unchanged verified evidence. This document is read on demand at final verification, not every stage.


This is a local research precheck, not a server trading gate or a certificate of
model comprehension. All required source selection, extraction, visual and semantic
reviews remain explicit analyst/reviewer attestations. Never infer correctness from
character coverage alone. This ledger supplements, not replaces, existing title
coverage, candidate dispositions, current accounts/dates/prices and independent audits.

## Required Evidence

Scope before acquisition: record the specific holding/candidate/risk decision a
deep source can change (`decision_ref`, `reason`, `expected_change` in the scoring
draft's `deep_read_plan`). Ordinary attributed news scoring is not buy admission
and does not automatically require a complete foreign filing or court judgment.
Do not register unrelated sources to satisfy a nonempty inventory. Once a source
is used for a material conclusion, the selected full/decision scope rules apply;
never delete an unresolved source or fabricate attestations to pass a check.

Register material holding news, buy/exit thesis originals, conflicting sources and
financial/contract documents used for key conclusions. Ordinary screening can use
titles but must not be called original verification. A reviewer checks the critical
source inventory and its scope; an empty inventory never passes this precheck.
Inventory completeness cannot be inferred automatically from the registered files.

Each original binds a local path and SHA256 to the frozen task_id/input_hash. Save
all pages in physical order, including appendices, blank and image-only pages. The
declared page count and extraction completeness must be checked against the original
by page_inventory_reviewer. The tool verifies declared page sequence/hash; it does
not itself count PDF pages or certify OCR fidelity. Record trustworthy source URL,
retrieval date and source provenance in the source entry; hashes prove integrity,
not that the publisher is authoritative.

PDFs require page-level visual reviews within the selected verification scope. Other table/image/layout-sensitive
pages set visual_required=true. Empty extracted pages also require a visual check;
image-only documents need verified transcription/OCR before text citations can pass.
Use existing PDF rendering/extraction tools, then review headings, units, footnotes,
negative signs, merged cells and continuation tables. Never simply mark extraction
complete to remove a blocker. Record any unresolved source conflict in unresolved.

## Ledger Shape

The source text below is schema illustration, not real evidence:

```json
{
  "version": 1,
  "task_id": 432,
  "input_hash": "EXACT_FROZEN_INPUT_HASH",
  "inventory_review": {"complete": true, "reviewer": "AUDITOR_ID", "scope": "Required originals and why this inventory covers the material decision"},
  "receipts": [],
  "sources": [{
    "id": "filing-1",
    "path": "ABSOLUTE_ORIGINAL_PATH",
    "sha256": "ORIGINAL_BYTES_SHA256",
    "source_url": "ACTUAL_SOURCE_URL",
    "retrieved_at": "ACTUAL_RETRIEVAL_TIME",
    "page_count": 1,
    "parse_complete": true,
    "page_inventory_reviewer": "REVIEWER_ID",
    "pages": [{"number": 1, "text": "VERIFIED_FULL_PAGE_TEXT", "visual_required": true,
      "visual_review": {"reviewer": "REVIEWER_ID", "status": "verified", "findings": "Specific page/layout/table verification findings"}}],
    "interpretation": {
      "analyst": "ANALYST_ID",
      "conclusion": "What the original does and does not establish",
      "quantities_units_periods": "Amount/unit/period/basis, proposed vs executed, gross vs attributable; explain non-applicability explicitly",
      "limitations": "Conditions, approvals, exceptions, uncertainty",
      "counter_evidence": "Contrary facts and what would invalidate this conclusion",
      "citations": [{"page": 1, "quote": "EXACT_SUBSTRING_IN_PAGE_TEXT"}],
      "independent_review": {"reviewer": "DIFFERENT_REVIEWER_ID", "verdict": "accepted", "notes": "Specific interpretation checks and resolutions"}
    },
    "unresolved": []
  }]
}
```

Blank interpretation fields, missing citations, same analyst/reviewer identity or
an unresolved independent verdict block completion. Distinct identity strings are
not authentication or proof that another person/model actually reviewed the source.
Use the existing independently assigned reviewer, never invent one to satisfy schema.

## Workflow

Use the Windows project Python with `-X utf8`; ROOT is the research workspace.

```text
backend/scripts/research_evidence.py freeze --root ROOT --input LEDGER_JSON
backend/scripts/research_evidence.py read --root ROOT --state HASH_CHECKPOINT --source filing-1 --page 1 --offset 0 --rollout CURRENT_JSONL --context-thread CURRENT_ID
backend/scripts/research_evidence.py ack --root ROOT --state HASH_CHECKPOINT --input RECEIPT_JSON
backend/scripts/research_evidence.py check --root ROOT --state HASH_CHECKPOINT
```

Read returns at most3000 characters plus a receipt_template; it does NOT acknowledge
reading. After actually reviewing the fragment, add analyst and confirmed_read=true
to that template and use ack. Each ack returns a NEW immutable state path; use that
path next. Receipts bind original hash, page-text hash, fragment hash and [start,end).
Duplicate/overlapping reads cannot fill gaps. Page summaries/indexes do not count.
The result gives next_unread for the complete unread inventory and next_required_unread
for blocking work; continue until the selected scope's required pages/fragments are checked.

For interpretation or visual review updates, preserve the latest ledger and all its
receipts, update the review records, then freeze the next state. Changes to original
bytes or extracted text invalidate corresponding receipts. Never fabricate or carry
receipts over changed sources. Freeze validates, but permits incomplete research;
check exits2 until coverage and review attestations are complete.

`research_handoff.py create` now requires `--evidence HASH_CHECKPOINT`. An incomplete
ledger is allowed in handoff and its unresolved intervals survive by immutable ref.
Resume rechecks original hashes and returns a compact status/next_unread. Legacy
handoffs without a ledger are explicitly unknown, never accepted as complete.
`research_handoff.py check` requires the ledger to pass as well as the existing
decision contract; missing/incomplete evidence returns blocked_critical_evidence
and exits2. CLI callers must not bypass a nonzero result with direct submit/apply.

## Boundaries

These are local CLI prechecks, not new server submit/apply enforcement. The original
API remains unchanged, and arbitrary direct callers can bypass local tools. Neither
successful checks nor content hashes prove source authority, interpretation truth or
investment suitability. human_understanding_verified and submission_authorized stay
false even on success. Report unresolved research as incomplete rather than lowering
review requirements to meet token limits. No historical reports are backfilled as
fully read merely because this tool is installed.
