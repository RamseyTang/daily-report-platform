"""Read explicit rollout JSONL files and emit compact, advisory token observations."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path


USAGE_KEYS = (
    "input_tokens", "cached_input_tokens", "output_tokens",
    "reasoning_output_tokens", "total_tokens",
)
SCOPE = (
    "Explicit files only; file-order observations, not new-task usage or billing. "
    "First cumulative totals may be inherited and are excluded from observed "
    "increases. Increases sum comparable nondecreasing pairs only; resets and "
    "unknown gaps are excluded. Cached input is a subset of input. Last step "
    "input is an observed request size, not live context occupancy. Files are "
    "reported independently and may overlap."
)


def _usage(value):
    value = value if isinstance(value, dict) else {}
    return {
        key: value[key] if type(value.get(key)) is int and value[key] >= 0 else None
        for key in USAGE_KEYS
    }


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _maximum(maximum, usage):
    for key, value in usage.items():
        if value is not None:
            maximum[key] = value if maximum[key] is None else max(maximum[key], value)


def _validate_options(warn_input, handoff_input, stale_after_seconds):
    if not 0 < warn_input < handoff_input:
        raise ValueError("thresholds must satisfy 0 < warn-input < handoff-input")
    if stale_after_seconds <= 0:
        raise ValueError("stale-after-seconds must be positive")


def analyze_rollout(path, *, warn_input=60000, handoff_input=100000,
                    stale_after_seconds=900, now=None):
    """Stream one file without guessing task boundaries or inspecting chat bodies."""
    _validate_options(warn_input, handoff_input, stale_after_seconds)
    now = now if now is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must include a timezone")
    empty = lambda: dict.fromkeys(USAGE_KEYS)
    counts = dict.fromkeys((
        "lines", "malformed_lines", "incomplete_trailing_lines", "invalid_records",
        "token_count_events", "cumulative_observations", "duplicate_cumulative_totals",
        "cumulative_resets", "unknown_cumulative_events", "partial_cumulative_events",
        "step_observations", "unknown_step_events", "partial_step_events",
        "unknown_timestamps", "timestamp_regressions",
    ), 0)
    baseline = None
    previous = None
    latest = empty()
    last_step = empty()
    maximum_total, maximum_step, increases = empty(), empty(), empty()
    last_stamp = previous_stamp = None
    last_line = None
    uncertain_tail = False
    read_error = None
    try:
        with Path(path).open("rb") as stream:
            for number, line in enumerate(stream, 1):
                counts["lines"] += 1
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    counts["malformed_lines"] += 1
                    if not line.endswith(b"\n"):
                        counts["incomplete_trailing_lines"] += 1
                    uncertain_tail = True
                    previous = None
                    continue
                if not isinstance(event, dict):
                    counts["invalid_records"] += 1
                    uncertain_tail = True
                    previous = None
                    continue
                payload = event.get("payload")
                if event.get("type") != "event_msg":
                    continue
                if not isinstance(payload, dict):
                    counts["invalid_records"] += 1
                    uncertain_tail = True
                    previous = None
                    continue
                if payload.get("type") != "token_count":
                    continue
                counts["token_count_events"] += 1
                uncertain_tail = False
                last_line = number
                last_stamp = _timestamp(event.get("timestamp"))
                if last_stamp is None:
                    counts["unknown_timestamps"] += 1
                else:
                    if previous_stamp is not None and last_stamp < previous_stamp:
                        counts["timestamp_regressions"] += 1
                    previous_stamp = last_stamp
                info = payload.get("info")
                info = info if isinstance(info, dict) else {}
                latest = _usage(info.get("total_token_usage"))
                last_step = _usage(info.get("last_token_usage"))
                for label, usage in (("cumulative", latest), ("step", last_step)):
                    known = sum(value is not None for value in usage.values())
                    if not known:
                        counts[f"unknown_{label}_events"] += 1
                    else:
                        counts[f"{label}_observations"] += 1
                        if known != len(USAGE_KEYS):
                            counts[f"partial_{label}_events"] += 1
                _maximum(maximum_total, latest)
                _maximum(maximum_step, last_step)
                if not any(value is not None for value in latest.values()):
                    previous = None
                    continue
                if baseline is None:
                    baseline = dict(latest)
                if previous is not None:
                    reset = any(
                        latest[key] < previous[key] for key in USAGE_KEYS
                        if latest[key] is not None and previous[key] is not None
                    )
                    if reset:
                        counts["cumulative_resets"] += 1
                    else:
                        if latest == previous:
                            counts["duplicate_cumulative_totals"] += 1
                        # The baseline and a reset's first total are never charged
                        # to this observation scope as newly consumed tokens.
                        for key in USAGE_KEYS:
                            if latest[key] is not None and previous[key] is not None:
                                increases[key] = (increases[key] or 0) + latest[key] - previous[key]
                previous = latest
    except OSError as exc:
        read_error = type(exc).__name__

    age = (now - last_stamp).total_seconds() if last_stamp is not None else None
    if read_error or uncertain_tail or counts["timestamp_regressions"]:
        freshness = "unknown"
    elif age is None or age < 0:
        freshness = "unknown"
    elif age > stale_after_seconds:
        freshness = "stale"
    else:
        freshness = "fresh"
    size = last_step["input_tokens"]
    pressure = "unknown" if size is None else (
        "checkpoint_then_handoff" if size >= handoff_input else
        "warn" if size >= warn_input else "below_warn_threshold"
    )
    return {
        "rollout": str(path), "scope": SCOPE, "read_error": read_error,
        "counts": counts,
        "cumulative": {"first_observed_baseline": baseline, "last_observed": latest,
                       "max_observed": maximum_total, "observed_increase": increases},
        "step": {"last_observed": last_step, "max_observed": maximum_step,
                 "observation_line": last_line,
                 "timestamp": last_stamp.isoformat() if last_stamp is not None else None},
        "advisory": {
            "advisory_only": True,
            "action": pressure if freshness == "fresh" else "unknown",
            "observed_pressure": pressure, "freshness": freshness,
            "age_seconds": age, "uncertain_tail": uncertain_tail,
            "warn_input": warn_input, "handoff_input": handoff_input,
            "stale_after_seconds": stale_after_seconds,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rollout", type=Path, required=True, nargs="+", action="append")
    parser.add_argument("--warn-input", type=int, default=60000)
    parser.add_argument("--handoff-input", type=int, default=100000)
    parser.add_argument("--stale-after-seconds", type=int, default=900)
    args = parser.parse_args(argv)
    try:
        _validate_options(args.warn_input, args.handoff_input, args.stale_after_seconds)
    except ValueError as exc:
        parser.error(str(exc))
    paths = dict.fromkeys(path.resolve() for group in args.rollout for path in group)
    now = datetime.now(timezone.utc)
    results = [analyze_rollout(
        path, warn_input=args.warn_input, handoff_input=args.handoff_input,
        stale_after_seconds=args.stale_after_seconds, now=now,
    ) for path in paths]
    print(json.dumps({"rollouts": results}, separators=(",", ":")))
    return 1 if any(row["read_error"] for row in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
