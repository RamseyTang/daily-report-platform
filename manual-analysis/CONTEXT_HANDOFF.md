# Bounded Research Context

2026-10-30 explicit user override: main model continues in the current chat; no new agents or stage handoffs. Save checkpoints and use bounded deltas. `--continue-in-place` permits continuation above the old input threshold while retaining fresh matching telemetry and output bounds. Older mandatory fresh-agent text below is superseded. Self-review is not independent review; never invent reviewer identity or a pass.

October25 user policy: AGENTS.md Persistent research memory is the startup rule source. The main agent may be the sole researcher. Do not spawn a coordinator/research pair or phase workers by default. Screening uses lead self-checks; independent review is concentrated on final proposed entries and urgent material-risk exceptions. Context handoff is recovery, not a routine stage. Open this document only when recovery is actually needed; preserve actual context guard and final admission checks.


October23 tightening: [LEAN_WORKFLOW.md](LEAN_WORKFLOW.md) supersedes operational
phase splitting below. News screening and initial scoring happen in one reading
batch. A safe context may continue across stages; a stage boundary alone does not
require a fresh worker. Start with CURRENT_RESEARCH and a small verified packet,
not all historical runbooks. Context limits, single-writer ownership and required
independent reviews remain unchanged.

October19 completeness supplement: see `CRITICAL_ORIGINALS.md`. Critical originals
have immutable page/fragment receipts and interpretation/visual review records.
Handoff create requires `--evidence HASH_CHECKPOINT`; incomplete work is preserved,
not discarded. Decision CLI precheck blocks missing/incomplete ledgers. Full text
coverage is never reported as proof of understanding or permission to trade.

Updated October19: research CLI evidence reads now enforce fresh context telemetry;
all output from manual_task_read, research_workspace and research_handoff is capped
at12000 characters including newline. Oversized results are saved losslessly under
`.run/research_workspace/tool_outputs/` with SHA256 and return only a pointer. This
does not mark evidence read, advance coverage or authorize a trade. Limits apply to
these CLI entrypoints, not arbitrary shell reads, direct HTTP calls or this app's
existing conversation history. Do not bypass them with scratch full-response dumps.

Evidence expansion (`manual_task_read section` / diagnostics `--details`, workspace
`page`, handoff `read`, tool-output reader) requires `--rollout CURRENT_JSONL` and
`--context-thread CURRENT_ID` (or matching CODEX_THREAD_ID). Session metadata must
match; an environment identity cannot be overridden. Fresh last observed input
>=100000 blocks expansion; >=60000 warns. Missing, stale (>900s), uncertain or
mismatched telemetry fails closed. A fresh context must first have a recorded token
observation; missing telemetry is not a zero-token bootstrap. Refresh telemetry or
hand off, never reuse a sibling's rollout. Saving receipts/progress/handoff and
compact status remains available when reads are blocked. No automatic worker
replacement or model-context clearing is claimed.

For saved tool output, use `backend/scripts/research_io_guard.py --artifact PATH
--pointer /child --rollout CURRENT_JSONL --context-thread CURRENT_ID`. Objects and
arrays return child indexes (at most100); strings return at most4000 characters
with next_offset. Follow all required fragments before claiming full evidence.
Requests cannot raise the overall12000-character cap. Existing read commands below
must include the context arguments. Oversized output is not a completed read.

Implemented October16: local handoff, section index/diff, bounded pointer reader,
decision-contract precheck, and observed-context advisory. No server deployment,
automatic compaction, model-context limit override or trading permission.

## Sequential Ownership

Screening includes initial scoring, followed by decision and review as needed.
Do not fork the full conversation into a worker. Continue the same owner across
stages while the actual context budget is safe; a stage boundary alone does not
require replacement. Save and hand off when the context requires it, and use a
separate reviewer for required independent checks. Do not spawn all phases in
parallel. The outgoing writer must stop and
release ownership before the incoming writer can submit. Maintain exactly one writer with actual run/task IDs; the main agent may be that writer. A packet owner label is not a database lease.

Use the approved Sol high / Astra low role routing. Independent review remains
required for material holding news, contradictory primary evidence, new buys or
changed exits. Main receives phase conclusions, exceptions and acceptance paths,
not a repeated full draft, diagnostic dump or historical report.

Stages have different task inputs. A handoff preserves the outgoing evidence;
it does NOT make that bundle valid for a new task. Resume the old task to verify
completion, then fetch and freeze the new stage separately. Applied tasks are
never resubmitted, reapplied or resent. Cancelled, failed and uncertain states
require inspection, not blind retries. Current account/date/source/price checks
remain mandatory even if hashes match.

## Commands

Run from the project root using `backend/.venv/Scripts/python.exe -X utf8`.
Use the actual research workspace as ROOT (including bundles/checkpoints/receipts).
Placeholders below are actual content-addressed paths, not literal filenames.

```text
backend/scripts/research_handoff.py index --root ROOT --bundle BUNDLE
backend/scripts/research_handoff.py index --root ROOT --bundle NEW --previous OLD
backend/scripts/research_handoff.py read --root ROOT --bundle BUNDLE --pointer /candidate_pool --offset 0 --limit 20
backend/scripts/research_handoff.py check --root ROOT --bundle DECISION_BUNDLE --output DECISION_JSON
backend/scripts/research_handoff.py create --root ROOT --bundle BUNDLE --progress CHECKPOINT --notes NOTES
backend/scripts/research_handoff.py resume --root ROOT --handoff HANDOFF
```

`index` contains section hashes, sizes and change hints, not raw material. Dictionary
changes list at most20 direct field names with explicit omitted counts; inspect
the indicated section/pointer for the remainder. `read` defaults to8000 characters,
preserves array offsets and returns next_offset. Follow every required page. An
oversized item returns its pointer without content; narrow the pointer or explicitly
increase the budget up to12000 or narrow the pointer, never count it as read. No read/index/check command creates a
reading receipt or mutates business state. Existing workspace record/progress tools
still own the evidence receipts.

`create` checks the exact live task input and immutable progress/receipt chain,
then saves a content-addressed packet <=12000 characters. Notes have only these
fields (judgment evidence refs must already exist under ROOT):

```json
{
  "next_stage": "decision",
  "owner": "ResearchMai",
  "completed_actions": ["Scoring task applied; notification skipped"],
  "judgments": [],
  "unresolved": ["Company cash evidence still missing"],
  "next_action": "Verify live task, then freeze the decision task",
  "do_not_repeat": ["Do not restart this run"]
}
```

For each substantive judgment use `{"text":"bounded conclusion","evidence":[
{"kind":"evaluations","hash":"actual 64-character artifact digest"}]}`.
Original bundles, reports, external URLs and original-source reading scope belong
in referenced artifacts. Hash matching proves integrity, not source authority or
human reading. Each note list has at most12 entries and each text at most400
characters; oversized notes fail rather than dropping risks. Checkpoint unresolved
items are merged, not silently discarded. If a checkpoint already contains huge
free text, save a concise checkpoint referring to full evidence before handoff.

`resume` verifies packet filename/content hash, evidence refs, progress chain and
live task identity/input. Changes fail closed: inspect a new manifest and preserve
the old evidence, then explicitly refreeze/reassess affected conclusions. Do not
edit the old packet to manufacture a match. The packet shows capture time and
historical task status separately from current status. Its `historical_handoff`
and `historical_next_action` are archived notes, never current instructions;
both current action fields are derived from live status. It never authorizes apply.

## Reuse And Maintenance

Use existing `research_workspace.py delta` with actual prior receipts for exact
text reuse hints. Section hashes alone do not establish reading. Source/date/account
metadata changes must be checked; new announcements, source conflicts and material
holding risks always need current review. Do not propagate scores across items or
remove candidates. Every frozen candidate still needs an explicit disposition.

Use existing `manual_task_read.py wait --task ID --run ID` for applying/finalizing
states, not model-driven repeated polling. It does not wait for a pending analysis
to write itself. Use compact `status`, `pipeline`, `diagnostics --check ID` for
operations. K-line recovery remains in existing synchronization/scheduler tools;
do not introduce a second write runner or change completion flags. A maintenance
owner receives a bounded technical error and returns status, target date, coverage,
remaining errors and artifact hash. It does not research stocks or submit decisions.
No new automatic K-line recovery command is added by this change.

## Context And Acceptance

Use `research_context_usage.py --help` for explicit rollout input and freshness
options. This is an advisory from recorded usage, not a live model memory meter.
At60000 observed single-step input tokens prepare a checkpoint; at100000 finish
the current safe evidence write, save a handoff, stop the writer and assign a fresh
context. These are trial thresholds, not model limits. Missing/stale records mean
unknown, not safe. The tool cannot reset this main chat or automatically compact a
worker. Do not query the log after every tool call; check at phase boundaries or
before a large continuation. Never delete evidence to satisfy a token threshold.

For3-5 real runs measure main+all workers, cached input separately, noncached input,
output, usage steps, resets, recovery work and elapsed time. Pair with full candidate
coverage, key-original checks, account/date/price correctness, independent review,
duplicate applications/notifications and rework. No cost/quality improvement is
claimed from unit tests or shorter character counts. Treat incomplete telemetry or
different owner scope as incomparable, not a successful reduction.
