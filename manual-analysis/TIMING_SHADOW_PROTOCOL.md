# Timing Shadow Protocol v1

## Scope

This is a reference-price experiment, not a trading engine or an account return.
It cannot place orders, modify positions, or promote a strategy automatically.
Existing candidate-ranking and historical trade-cohort reports remain separate.

The forward cohort starts at 2026-09-15 00:00:00 Asia/Shanghai. Only new candidate
features frozen after that boundary may enter; old rows are never relabeled as
forward evidence. Later source edits must not silently move the entry date.

## Prespecified Comparisons

- Baseline: next trading-day closing snapshot; hold five trading days after entry.
- Delayed entry: second trading-day closing snapshot; hold five trading days.
- Short horizon: baseline entry; hold three trading days.
- Long horizon: baseline entry; hold ten trading days.
- Close-based exit: baseline entry; observe closing returns of -5% or +10%,
  otherwise exit after ten trading days. No intraday threshold-fill claim.

All variants use the same fully matured candidate/date pairs. Do not compare
means from different available subsets. Missing dates, unverified calendars,
invalid prices, ambiguous snapshots and immature windows remain visible.
Only final snapshots with credible source and matching closing timestamps can
be reference prices. A missing date cannot be skipped to shorten the horizon.

## Interpretation

Returns are unadjusted reference-price gross changes. Actual fees, slippage,
dividends and execution feasibility are not reconciled; complete net return is
unavailable. Different holding horizons also imply different capital occupancy.

Same-stock repeated observations and same-day candidates are correlated. Report
paired count, distinct stock count and distinct market-date count; no significance
or readiness-for-trading claim follows from a raw sample-count threshold.

Changing a rule or forward boundary requires a new experiment version. A table
with no matured forward observations is an expected outcome, not zero profit or
evidence that a strategy works. Do not optimize these parameters on that table.

The current implementation recomputes from persisted final snapshots; these are
not an immutable execution-price ledger. Corrections to underlying snapshots can
change reference measurements. Preserve this limitation in exported comparisons
and do not present the dashboard as a locked, audited execution backtest.
