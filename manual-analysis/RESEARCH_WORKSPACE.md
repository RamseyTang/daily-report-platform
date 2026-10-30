# Incremental Research Workspace

This is local tooling, not a new ranking engine or an autonomous trading runner.
Remote operations are GET only. Live remains user-paused. Production scoring,
prices, thresholds, accounts and notifications are unchanged.

## Default Order

Run commands from `backend` using `.venv/Scripts/python.exe -X utf8`.

1. Read `scripts/manual_task_read.py pipeline`, `diagnostics` and
   `resume --task ID --run RUN`. Expand only relevant checks with
   `diagnostics --check CHECK_ID --details`.
2. Read `manifest --task ID`; retrieve guardrails, state audit and source health
   using hashed sections/pointers. For arrays use `--max-chars 10000` and follow
   every `next_offset`. `--view titles` and `--view candidates` are projections,
   not full evidence. Missing fields are explicit. An oversized row is not read.
3. Freeze a scoring input once:
   `scripts/research_workspace.py prepare --task ID --market-date YYYY-MM-DD`.
   Keep returned bundle path. The local canonical input hash differs from the
   server raw-JSON manifest hash; never substitute one for the other.
4. `page --bundle PATH --offset 0 --max-chars 10000` returns titles and metadata.
   Use `--body` for cached content. Follow offsets; no truncation or automatic
   read marking. Full originals remain necessary for material claims.
5. After actual reading, create a receipt input JSON array and run
   `record --bundle PATH --input RECEIPTS.json`. Example item:
   `{"index":0,"level":"title","quote":"exact title excerpt","analyst":"ResearchMai","note":"screened"}`.
   Content uses `level: cached_content`. Each output receipt file is an array;
   combine receipt arrays as JSON data for `coverage --bundle PATH --receipts PATH`.
   Duplicate receipts count once. Matching quotes prove neither human reading
   nor source authority. Content receipts do not imply titles were screened.
6. For a later input, `delta --bundle NEW --previous OLD --receipts OLD_RECEIPTS`
   identifies exact reviewed text reuse. Changed dates/sources remain visible.
   It creates no new receipt or score. Missing bodies are never reusable proof.
7. `shadow --bundle PATH` groups only whitespace/case-normalized identical titles.
   All rows remain in production screening, including negative items and routine
   filings. Similar-title semantic filtering is NOT enabled or validated.
8. Prefer `progress --bundle PATH --input PROGRESS.json` after each actual reading
   batch. Input: `rows` (explicit receipt input array), `stage`, `unresolved`,
   `next_action`, optional `draft` object. Use `--previous CHECKPOINT_PATH` for
   subsequent batches. Receipts and drafts are immutable and linked by hashes;
   the returned checkpoint appears only after these writes finish. This is not
   an automatic reading declaration or a submission log.
   New `pipeline_scoring` progress defaults to `single_pass_scoring_v1`: the
   cumulative draft must give each title-receipted index exactly one explicit
   `final_items` score/reason or a `pending_scoring` entry with `reason`,
   `blocking_decision`, and `needed_evidence` (or `needed_original`). No unread
   index may receive a decision. Deep reads require a decision-linked plan.
   First persist may have zero rows; it establishes the workflow marker without
   generating any score. Old checkpoints remain compatible; `--single-pass`
   explicitly adopts the new check when the cumulative old draft is ready.
   A valid batch is not source authentication, understanding or apply permission.
   Minimal draft shape (schema example only, not research evidence):
   `{"final_items":[{"index":0,"score":3,"scoring_basis":"item-specific basis/limits"}],"pending_scoring":[{"index":1,"reason":"identity conflict","blocking_decision":"which issuer this event concerns","needed_evidence":"issuer name/security in original disclosure"}]}`.
   Keep the existing stage names (`screening`, `research`, `decision`, `review`,
   `finished`); one-pass scoring does not introduce a new stage value.
   `resume --bundle PATH --input CHECKPOINT_PATH` verifies receipt/draft integrity
   and fetches the actual task; it returns only missing-title count, next index,
   draft hash and next action. An applied task explicitly forbids reapplication.
   Source changes stop recovery and require explicit refreezing.
   The older `checkpoint --bundle PATH --input CHECKPOINT.json` remains available
   for small stage notes, but does not bind accumulated receipts or a draft.
   Input fields: `stage` (screening/research/decision/review/finished),
   `unresolved` string array, `next_action` string. Resume from actual API status,
   fresh audit and `verify --bundle PATH`, never from the checkpoint alone.
   `scripts/manual_task_read.py wait --task ID --run RUN` handles applying/finalizing polling locally; errors
   and uncertain notification states require inspection, not blind retries.

## Thesis State and Reports

`thesis --previous OLD.json --input CURRENT.json` compares explicitly maintained
research states. Both require `thesis_id`, `scope` (tracker/research/live_paused),
`as_of`, `next_review` (ISO dates), `conclusion`, `invalidation`, `unresolved`,
and `evidence`. Each evidence item has `id`, `source`, timezone-aware
`available_at`, `fact`, and 64-character SHA256 `content_hash`.
Issuer event dates/report periods should remain in evidence as additional fields.
No changed evidence does NOT imply hold: always refresh prices, account,
pending rules, holding period and source availability. Overdue reviews are flagged.
Same fact at a new source or with new conditions is re-evaluated, not discarded.

`render --input REPORT.json` generates Markdown from one canonical reviewed object:
`title`, `market_date`, `analysis_date`, `account_scope`, plus string arrays
`changes`, `decisions`, `risks`, `next_checks`, `sources`.
Reuse these factual sections in API-specific task output and delivery, rather
than asking the model to draft them again. This command does NOT populate task
schemas, submit tasks or send DingTalk. Existing submission validation remains.

Local files are immutable/content-addressed under `.run/research_workspace`.
Treat them as potentially private account/research data, not public artifacts.
Integrity failure stops the tool. They are not authoritative live account state.
Bundle identity (task/run/type/date) and payload are bound by a digest; bundle
filenames are verified on load. Linked/reparse write paths are rejected. Hashes
detect accidental changes, not malicious rewriting of both content and hashes.
Thesis availability is interpreted in Shanghai time; `as_of` is a day-end research
boundary, not an intraday cutoff. Intraday research must separately retain and
check the exact timestamp before using evidence.

## Quality Evaluation Before Promotion

Use [RESEARCH_QUALITY.md](RESEARCH_QUALITY.md) for offline protected-fact assertions
and stage projections. Keep complete title coverage; compact stage context is
not proof of reading. A synthetic regression pass is not a completed live trial.

Batch `record` now validates the whole frozen bundle at entry and exit instead
of once per receipt; quote/index/hash checks still apply to each receipt.
`coverage` and `delta` use the same bounded whole-bundle validation approach.

`evaluate --previous BASELINE.json --input TRIAL.json` requires matching
`input_hash`, `market_date`, `model`, `cutoff`, `tool_policy`; manually reviewed
`critical_event_ids`, `holding_event_ids`, `pending_rule_ids`; integer error counts
`unsupported_claims`, `date_errors`, `account_errors`, `unread_claims`;
and measured `usage: {input,cached_input,output,model_calls}`.

It flags missing coverage, nonzero integrity errors and invalid usage. Cached
input is a subset of input, never added twice. No run automatically promotes a
method. Labels are human evaluation inputs, not model-proven ground truth.
Use all participating agents and main usage after completion; partial counts
must be labeled partial. Character reductions are not token, cost or quota savings.

Run 3-5 forward paired comparisons before enabling semantic filtering or reduced
review coverage. Any missed holding/major adverse event, pending rule or date/
account integrity error blocks promotion. Short-term returns alone do not prove
research quality. This forward validation is pending, not claimed complete.

## Context Discipline

- Keep one concise research owner context; create fresh bounded workers only
  when they solve independent questions. Do not fork full chat history.
- Do not reread full READMEs and schemas each stage. Load relevant contracts once;
  include their versions/paths in stage checkpoints and refresh when changed.
- Local programs perform reads, waits, validation and rendering; the model handles
  interpretation, conflicts, thesis changes and final decisions.
- Do not auto-generate elaborate prose for title-only routine filings. Preserve
  review status and explicit uncertainty; use existing schema-required fields.
- No fixed news-count cutoff, no keyword-only risk dismissal, no cached execution
  prices, no automatic suggestion-to-order conversion.
