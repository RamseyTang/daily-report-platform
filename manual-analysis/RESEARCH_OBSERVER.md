# Independent Research Observations

The observer is a data-only worker, independent of model quotas and manual task
completion. It never submits tasks, sends notifications, changes accounts,
overwrites production snapshots or creates historical decisions.

## Operation

From `backend`, using the project Windows virtual environment:

```text
scripts/research_observer.py capture
scripts/research_observer.py status
```

`capture` archives currently available candidate revisions from the last 30
calendar days and today's existing stock/index snapshots. Each distinct payload
is stored once, compressed, in `backend/data/research_observations.sqlite3`.
Identical revisions retain their original first-observed timestamp. A changed
revision is appended; old evidence is not rewritten. This research database is
separate from the production application database and should be backed up with
research evidence. Do not publish it.

The application can run this every 300 seconds with
`RESEARCH_OBSERVER_ENABLED=1`. Direct imports/tests default to disabled. The
Windows `windows/start.ps1` enables it by default, honoring an explicitly set
process environment value (`$env:RESEARCH_OBSERVER_ENABLED="0"` disables it).
Like other Windows worker switches, that process value overrides `.env`.
The worker stops with the backend and requires a running computer/service; missed
sessions cannot be recreated as contemporaneous observations.

On a verified trading day between 15:00 and 15:10 it also requests closing quotes
for observed candidates and the three broad-market indices. It reuses the
existing provider parser, accepts only trusted sources with a genuine provider
timestamp between 15:00 and 15:01, positive price and volume, and records missing
or rejected data. It never synthesizes a close timestamp from retrieval time.
Unknown calendars, holidays and out-of-window captures do not trigger requests.
No LLM or paid-model call is involved.

## Evaluation Boundary

The first observation timestamp is the availability boundary for new forward
research. A September feature first archived in October is NOT a September
decision. New evaluation must use subsequent verified trading sessions and
retain source dates, source revisions and archive time separately.

Raw archives can contain incomplete/non-final existing snapshots. Merely being
archived does not make a price eligible: evaluation must check source, provider
time, finality, trading calendar and uniqueness. Conflicting versions are not a
license to select the most profitable value. Missing benchmarks stay missing.

Existing timing-shadow results retain their original strict source rules; the
journal does not silently rehabilitate previously excluded samples or turn
reference-price returns into actual executable net returns. Fees, lot sizes,
T+1, suspensions, price limits and dividend adjustments require separate evidence.

This is a forward data foundation. Real post-deployment coverage and 3-5 paired
analysis runs remain to be observed, not asserted by unit tests.
