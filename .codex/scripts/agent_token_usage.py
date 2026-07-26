#!/usr/bin/env python3
"""Read actual per-subagent token deltas from local Codex rollout files."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path


USAGE_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def _state_db() -> Path:
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    for path in (home / "state_5.sqlite", home / "sqlite" / "state_5.sqlite"):
        if path.exists():
            return path
    raise FileNotFoundError("Codex state_5.sqlite not found")


def _thread_row(thread_id: str) -> sqlite3.Row:
    db = sqlite3.connect(_state_db())
    db.row_factory = sqlite3.Row
    try:
        row = db.execute(
            """SELECT id, rollout_path, created_at, model, agent_nickname,
                      thread_source, source
               FROM threads WHERE id = ?""",
            (thread_id,),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise ValueError(f"thread not found: {thread_id}")
    return row


def _usage_delta(thread_id: str) -> dict[str, object]:
    row = _thread_row(thread_id)
    if row["thread_source"] != "subagent":
        raise ValueError(f"not a subagent thread: {thread_id}")
    rollout = Path(row["rollout_path"])
    if not rollout.exists():
        raise FileNotFoundError(f"rollout not found: {rollout}")

    records: list[tuple[int, dict[str, int]]] = []
    first_own_task_index: int | None = None
    created_at = int(row["created_at"])

    with rollout.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = event.get("payload") or {}
            if (
                event.get("type") == "event_msg"
                and payload.get("type") == "task_started"
                and int(payload.get("started_at") or 0) >= created_at
                and first_own_task_index is None
            ):
                first_own_task_index = index
            if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                continue
            usage = ((payload.get("info") or {}).get("total_token_usage") or {})
            if usage:
                records.append((index, {key: int(usage.get(key) or 0) for key in USAGE_KEYS}))

    if not records:
        raise ValueError(f"no token usage recorded for thread: {thread_id}")

    baseline = {key: 0 for key in USAGE_KEYS}
    if first_own_task_index is not None:
        prior = [usage for index, usage in records if index < first_own_task_index]
        if prior:
            baseline = prior[-1]
    final = records[-1][1]
    delta = {key: max(0, final[key] - baseline[key]) for key in USAGE_KEYS}
    delta["uncached_input_tokens"] = max(
        0, delta["input_tokens"] - delta["cached_input_tokens"]
    )
    return {
        "thread_id": thread_id,
        "agent": row["agent_nickname"] or "",
        "model": row["model"] or "",
        **delta,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("thread_ids", nargs="+")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    rows = [_usage_delta(thread_id) for thread_id in args.thread_ids]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    print("agent\tmodel\ttotal\tinput\tcached_input\tuncached_input\toutput\treasoning")
    for row in rows:
        print(
            "\t".join(
                str(row[key])
                for key in (
                    "agent",
                    "model",
                    "total_tokens",
                    "input_tokens",
                    "cached_input_tokens",
                    "uncached_input_tokens",
                    "output_tokens",
                    "reasoning_output_tokens",
                )
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
