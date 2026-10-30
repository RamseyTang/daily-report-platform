# Strategy Research Validation

This workflow does not promote strategies or resume the paused live account.
Historical gross tracker results, current net cohorts, reference-price signals
and hypothetical cost-adjusted results must remain separate.

## Daily Checks

Use the existing authenticated strategy metrics endpoints with bounded queries:

- `/api/strategy-metrics/research-observer`: enabled/running state, last attempt,
  error class and journal counts. An existing journal is not proof of a live worker.
- `/api/strategy-metrics/timing-shadow?days=30&limit=500`: inspect source-time
  exclusions and each 1/3/5/10-day coverage window before interpreting returns.
  Short-window coverage does not qualify a row for the full common-path comparison.
- `/api/strategy-metrics/experiments?days=30`: separate candidate selection
  lookback from all-historical position groups. Check cohort, matched date count,
  missing outcomes and intersection coverage, not merely the total sample count.

Strict shared-stock comparisons audit comparability; their returns can be equal
by construction because they share an outcome. They do not prove that different
top-ranked portfolios have the same effectiveness. Different stocks on the same
day are correlated, not independent experiments. Do not select the best variant
from a handful of observed dates.

## Offline Evaluation

Run from `backend` with `.venv/Scripts/python.exe -X utf8`:

```text
scripts/strategy_research_eval.py EXISTING_ARTIFACT.json
scripts/strategy_research_eval.py --journal data/research_observations.sqlite3 --calendar VERIFIED_CALENDAR.json --as-of OFFSET_TIMESTAMP --window 5 --trusted-source tencent
```

The JSON contract is documented in `app/services/strategy_research_eval.py`.
Each observation requires a stable identity/cohort, true decision availability,
entry/exit timestamps, snapshots and their availability, and explicit calendar
coverage. Modeled execution also requires T+1, quantity/lot, budget, suspension,
price-limit and tradability flags. Missing fields exclude a modeled observation;
they never become invented neutral values.

Cost scenarios require explicit buy/sell fee rates, minimum fees and slippage.
Rates are assumptions, not verified broker charges. Compare scenarios on their
common feasible sample; do not compare means from different accepted samples.
Reference returns are separate from modeled net returns, and neither is account
NAV. Dividends, market impact, queue priority and actual fills remain limitations.

Journal export is strictly read-only. It verifies compressed payload identity and
uses the actual first-observed date, never the original historical market date,
to choose subsequent verified sessions. It exports reference paths, not orders
or inferred execution flags. Supply an actually verified calendar with
`verified`, `source`, `covered_from`, `covered_through`, and ordered unique
`sessions`; a weekday guess is not verified coverage.

## Research Order

1. Establish usable observations and complete source/time/benchmark coverage.
2. Freeze the cohort, baseline, variants, horizon and costs before new outcomes.
3. Compare complete matched dates, retaining all exclusions and sample counts.
4. Diagnose entry quality with favorable/adverse excursion and direct catalyst
   evidence; change one hypothesis at a time rather than optimizing many knobs.
5. Review horizon labels against actual risk and catalyst timing. A long-cycle
   label never overrides a hard stop. Do not widen stops merely because losses
   are categorized as stop-loss exits.

Synthetic tests validate implementation boundaries, not profitable alpha. Future
samples must accumulate after deployment. No backdated decisions, no historical
cohort relabeling, no automatic thresholds or strategy promotion.
