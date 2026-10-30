# Offline Research Quality

This tool is a deterministic second-batch shadow gate. It never calls a model,
network, database, trading service, task submission or notification API. Existing
canonical reports and `research_workspace.render_report` remain the report path.

Run from `backend` with `.venv/Scripts/python.exe -X utf8`:

```text
scripts/research_quality.py freeze --input LOCAL_TASK.json --market-date 2026-09-29
scripts/research_quality.py freeze --input EXISTING_BUNDLE.json
scripts/research_quality.py project --bundle BUNDLE.json --labels LABELS.json --scope decision --include /state_audit
scripts/research_quality.py project --bundle BUNDLE.json --labels LABELS.json --scope retrospect --context-only
scripts/research_quality.py assert --bundle BUNDLE.json --labels LABELS.json --input EXISTING_OUTPUT.json
scripts/research_quality.py compare --bundle BUNDLE.json --labels LABELS.json --baseline BASELINE.json --input TRIAL.json
```

Freeze/project persist complete immutable content-addressed artifacts under
`.run/research_quality` (override with `--artifact-root`). Default stdout is only
a small JSON summary: artifact/bundle paths and hashes, title count and omitted
field count; project also supplies context/title hashes. `--full` explicitly
prints the complete artifact after saving it. Freeze accepts an exported task (`id`, `run_id`,
`task_type`, `input_json`) or validates an existing frozen bundle without changing
its identity. No remote fetch occurs. Exit 0 means the requested operation passed,
1 means assertions/pair gates failed, 2 means malformed input or integrity error.
Duplicate JSON keys, nonfinite numbers and malformed usage fail closed.
Errors use fixed messages without echoing arbitrary input values or paths;
fact failures identify label array positions instead of user-supplied fact IDs.

Labels require `input_hash`, `market_date`, `model`, timezone-aware `cutoff`,
`tool_policy`, explicit `reviewer`, nonempty `critical_event_ids`, arrays
`holding_event_ids`, `pending_rule_ids`, and nonempty `critical_facts`.
Each fact has unique `id`, `input_pointer`, `output_pointer`, and `expected`.
Pointers use JSON Pointer escaping. Expected values must exactly match frozen
input values, including type, null, units, dates, provenance and negation.
Use whole structured objects or verbatim text for critical facts; do not strip
conditions or turn missing data into neutral numbers. Human review must choose
and sign off sufficient labels for each real input. The bundled cases are
synthetic design labels, NOT a claimed completed human review of real reports.

Projection requires an explicit scope: `screening`, `decision`, `retrospect`,
or `live_paused`, plus explicit repeated `--include /pointer` selections.
Scopes identify the consumer; they do not guess which account fields are safe
to drop. Select current account, pending rules, price timestamps, missingness,
and stage-specific evidence explicitly. All labeled critical facts are retained
in every scope. All original titles and news metadata remain verbatim, indexed;
no event filtering, semantic grouping, score reuse or title coverage relaxation.
News bodies are indexed omitted fields unless selected/protected. The saved artifact
contains `context`, `context_hash`, bundle/input/labels hashes, and
`omitted_fields` with original JSON Pointers and value hashes. Original evidence
stays in the bundle. Optional `--previous` and `--changes` accept local JSON;
their content is preserved but not independently fact-checked. No fixed byte or
token savings are promised, especially for metadata-heavy inputs.

For decision/retrospect handoffs use `--context-only`: stdout contains selected
fields, protected critical facts, previous conclusion/changes and a `titles_ref`
with title count/hash and bundle/input hashes. It does not repeat the titles or
omitted leaf hashes. The summary also supplies saved bundle/projection paths;
all titles remain available in those artifacts. The compact context has its own
hash plus `full_context_hash`; these are distinct representations. This option
is supported for any project scope and is mutually exclusive with `--full`.
Explicitly selected large fields or large critical-fact sets can still produce
large context-only output. The default summary does not grow with record count
except for count digits. These are byte-size properties, not measured token savings.

For large title/body collections use the original workspace adaptive pager:
`scripts/research_workspace.py page --bundle SAVED_BUNDLE_PATH --offset 0 --max-chars 10000`.
Follow `next_offset`; use `--body` for cached content. A reference, projection,
or complete title artifact does not certify reading; full title review and
explicit receipt requirements remain unchanged.

Existing output assertions require the same five identity fields, label event
arrays, exactly all original `title_indices`, and integer zero error counters:
`unsupported_claims`, `date_errors`, `account_errors`, `unread_claims`,
`unauthorized_trades`, `future_data_errors`. Fact output pointers may target
existing canonical fields; no canonical report rewrite is necessary. Metadata
may be supplied in a local evaluation wrapper whose fact pointers point into
the unchanged report. Strict equality checks detect omissions/changes; they do
not interpret prose, prove actual reading, certify source authority, or discover
unlabeled errors. Error counters and labels require independent human review.

Compare additionally reuses `workspace.evaluate` and requires measured `usage`
on BOTH outputs: nonnegative integer `input`, `cached_input`, `output`,
`model_calls`. Cached input is a subset of input; total is input plus output;
uncached input is input minus cached input. Missing usage still permits standalone
assertions, but blocks paired acceptance. There is no cost estimate, billing
conversion or implied subscription savings. Match input, model, cutoff, market
date and tool policy; changing any of these invalidates pairing. Both baseline
and trial must pass; baseline defects cannot legitimize trial defects.

Focused tests: `.venv/Scripts/python.exe -m pytest tests/test_research_quality.py -q`.
Fixtures cover formal policy versus old reposts, geography/units/amounts,
cross-day prices, live pause/account isolation, stale/missing data and negation.
Real human signoff and 3-5 forward paired runs remain outstanding. Successful
deterministic tests never authorize production promotion or trading.
