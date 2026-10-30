"""Read compact manual-task status or lossless input pages; never submit/apply."""

import argparse
import json
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from research_io_guard import context_options, require_context, emit_bounded

import requests
from dotenv import dotenv_values


def next_step(row):
    """Advisory only: never infer lease expiry or permission to apply."""
    status = row.get("status")
    notification = row.get("notification_state")
    if row.get("error_msg") or notification in {"unknown", "failed"}:
        return "inspect_error_or_notification_no_automatic_retry"
    return {
        "pending": "read_evidence_and_refresh_audit_before_analysis",
        "submitted": "verify_current_audit_and_output_before_explicit_apply",
        "applying": "wait_no_duplicate_apply",
        "finalizing": "wait_no_duplicate_apply",
        "failed": "inspect_failure_and_replacement_before_any_retry",
        "cancelled": "stop_find_current_task",
        "applied": ("complete_no_reapply" if notification in {"sent", "skipped"}
                    else "inspect_notification_no_reapply"),
    }.get(status, "inspect_unknown_state_no_write")


def wait_task(fetch, task_id, *, run_id=None, timeout=300, interval=30,
              clock=time.monotonic, sleep=time.sleep):
    """Bounded foreground GET polling. Return only once; errors fail closed."""
    start = clock()
    polls = 0
    while True:
        row = fetch()
        polls += 1
        if not isinstance(row, dict) or row.get("id") != task_id:
            raise ValueError("Unexpected task identity")
        if run_id is not None and row.get("run_id") != run_id:
            raise ValueError("Unexpected run identity")
        step = next_step(row)
        elapsed = clock() - start
        result = {"task_id": task_id, "run_id": row.get("run_id"),
                  "status": row.get("status"), "notification_state": row.get("notification_state"),
                  "next_step": step, "polls": polls, "read_only": True}
        if step != "wait_no_duplicate_apply":
            return dict(result, stop_reason="actionable")
        if elapsed >= timeout:
            return dict(result, stop_reason="timeout")
        sleep(min(interval, timeout - elapsed))


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def scalar_fields(row, allowed):
    return {key: value for key, value in row.items()
            if key in allowed and not isinstance(value, (dict, list))}


def pipeline_summary(data):
    result = scalar_fields(data, {
        "running", "run_id", "status", "current_step", "progress", "message",
        "manual_task_id", "manual_task_type", "interrupted_run_id", "paused_run_id",
        "state_recovery_required", "started_at", "finished_at", "error",
    })
    for key in ("resumable", "paused", "manual_waiting"):
        value = data.get(key)
        result[key] = None if value is None else scalar_fields(value, {
            "run_id", "run_date", "status", "task_id", "task_type", "phase",
            "stage", "done", "total", "reason", "message", "at",
        })
    return result


def project_section(page, view):
    if view not in {"titles", "candidates"}:
        return page
    rows = page.get("data")
    if not isinstance(rows, list) or "offset" not in page:
        raise ValueError("Projection requires an array page")
    allowed = ({"id", "title", "source", "url", "date", "pub_time", "publish_time", "published_at",
                "source_type", "trust_level"}
               if view == "titles" else
               {"id", "code", "name", "stock_code", "stock_name", "industry", "sector",
                "rank", "score", "total_score", "candidate_score", "price", "change_pct",
                "pe", "pb", "factor_brief", "forced", "source", "date", "account_scope"})
    projected = []
    for index, row in enumerate(rows, page["offset"]):
        fields = scalar_fields(row, allowed) if isinstance(row, dict) else {}
        projected.append({"original_index": index, "fields": fields,
                          "omitted_fields": sorted(set(row) - set(fields))
                          if isinstance(row, dict) else ["$value"]})
    return dict(page, data=projected, view=view, full_body_reviewed=False,
                notice="Projection only; omitted fields and bodies are not reviewed. "
                       "Indices are relative to the selected array; use raw pointer reads for evidence.")


def read_section(fetch, params, *, view, max_chars):
    """Refetch smaller complete pages; never clip a row or advance past unread data."""
    params = dict(params)
    while True:
        page = fetch(params)
        if page.get("input_sha256") != params["expected_sha256"]:
            raise ValueError("Input hash mismatch")
        rows = page.get("data")
        if isinstance(rows, list):
            offset, total = page["offset"], page["total"]
            end = offset + len(rows)
            if (offset != params["offset"] or len(rows) > params["limit"]
                    or end > total or (not rows and offset != total)
                    or page["next_offset"] != (end if end < total else None)):
                raise ValueError("Unexpected array pagination")
        output = project_section(page, view)
        if max_chars is None or len(compact_json(output)) + 1 <= max_chars:
            return output
        if isinstance(rows, list) and len(rows) > 1:
            params["limit"] = max(1, len(rows) // 2)
            continue
        pointer = params["pointer"]
        if isinstance(rows, list) and rows:
            if view == "text_groups":
                index = rows[0]["original_indices"][0]
            else:
                index = page["offset"]
            pointer += f"/{index}"
        guidance = {
            "error": "max_chars_exceeded", "data_emitted": False,
            "complete_section": False, "section": params["section"],
            "pointer": pointer, "offset": params["offset"],
            "guidance": "No rows consumed. Use --view raw --offset 0 --pointer at this location; "
                        "for objects add --index-only, then read child pointers. "
                        "For scalars or oversized indexes increase --max-chars.",
        }
        if len(compact_json(guidance)) + 1 > max_chars:
            guidance = {
                "error": "max_chars_exceeded", "data_emitted": False,
                "complete_section": False,
                "guidance": "Pointer/index guidance exceeds budget. No rows consumed. "
                            "Increase --max-chars or reuse the requested --pointer with "
                            "--view raw --index-only for an object directory.",
            }
        return guidance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("status", "manifest", "section", "resume", "wait",
                                         "diagnostics", "pipeline"))
    parser.add_argument("--task", type=int)
    parser.add_argument("--section")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--sha256")
    parser.add_argument("--pointer", default="")
    parser.add_argument("--index-only", action="store_true")
    parser.add_argument("--view", choices=("raw", "text_groups", "titles", "candidates"), default="raw")
    parser.add_argument("--max-chars", type=int, help="Section output budget, including newline (default 10000, minimum 512)")
    parser.add_argument("--check", help="Exact diagnostic check ID; return only this check")
    parser.add_argument("--details", action="store_true", help="Include all fields of the exact --check")
    parser.add_argument("--run", type=int)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--interval", type=int, default=30)
    context_options(parser)
    args = parser.parse_args()
    if args.mode not in {"status", "diagnostics", "pipeline"} and args.task is None:
        parser.error("--task is required for input reads")
    if (args.check is not None or args.details) and args.mode != "diagnostics":
        parser.error("--check and --details require diagnostics mode")
    if args.details and not args.check:
        parser.error("--details requires an exact --check ID")
    if args.max_chars is not None and (args.mode != "section" or not 512 <= args.max_chars <= 12000):
        parser.error("--max-chars requires section mode and must be 512..12000")
    if args.mode == "section" and args.max_chars is None:
        args.max_chars = 10000
    if args.view in {"titles", "candidates"} and (args.mode != "section" or args.index_only):
        parser.error("Projection views require section mode without --index-only")
    if args.mode == "section" and (not args.section or not args.sha256):
        parser.error("--section and --sha256 from the manifest are required")
    if not 1 <= args.limit <= 200 or args.offset < 0:
        parser.error("limit must be 1..200 and offset must be nonnegative")
    if not 0 <= args.timeout <= 3600 or not 10 <= args.interval <= 300:
        parser.error("timeout must be 0..3600 and interval must be 10..300 seconds")
    if args.mode == 'section' or args.details:
        try:
            require_context(args)
        except (ValueError, OSError, TypeError, AttributeError):
            parser.exit(2, 'Evidence read blocked: verify current rollout/identity/freshness; save progress and hand off if over threshold.\n')
    config = dotenv_values(Path(__file__).resolve().parents[1] / ".env")
    token = config.get("ADMIN_TOKEN")
    if not token:
        parser.exit(1, "Missing local ADMIN_TOKEN; no request sent.\n")
    path = "/api/manual-ai/tasks"
    if args.task is not None:
        path += f"/{args.task}"
    params = {"compact": "true", "limit": args.limit}
    if args.mode in {"diagnostics", "pipeline"}:
        path = "/api/diagnostics" if args.mode == "diagnostics" else "/api/pipeline/status"
        params = {}
    if args.mode in {"manifest", "section"}:
        path += "/input-pack"
        params = {}
    if args.mode == "section":
        params = {"section": args.section, "offset": args.offset,
                  "limit": args.limit, "expected_sha256": args.sha256,
                  "pointer": args.pointer, "index_only": args.index_only,
                  "view": "raw" if args.view in {"titles", "candidates"} else args.view}
    try:
        if args.mode in {"resume", "wait"}:
            def fetch():
                response = requests.get("http://127.0.0.1:8000" + path,
                    params={"compact": "true"}, headers={"X-Admin-Token": token},
                    timeout=30, allow_redirects=False)
                if response.status_code != 200:
                    raise ValueError("Status read failed")
                return response.json()["data"]

            data = wait_task(fetch, args.task, run_id=args.run,
                             timeout=args.timeout if args.mode == "wait" else 0,
                             interval=args.interval)
            emit_bounded(data)
            return
        def fetch_page(query):
            response = requests.get("http://127.0.0.1:8000" + path, params=query,
                                    headers={"X-Admin-Token": token}, timeout=30,
                                    allow_redirects=False)
            if response.status_code != 200:
                parser.exit(1, f"HTTP {response.status_code}; check service/version or reload manifest.\n")
            return response.json()["data"]

        data = (read_section(fetch_page, params, view=args.view, max_chars=args.max_chars)
                if args.mode == "section" else fetch_page(params))
        if args.mode == "diagnostics":
            checks = data["checks"]
            if args.check is not None:
                checks = [row for row in checks if row.get("id") == args.check]
                if len(checks) != 1:
                    raise ValueError("Diagnostic check not uniquely found")
            data = checks if args.details else [
                scalar_fields(row, {"id", "status", "message"}) for row in checks]
        if args.mode == "pipeline":
            data = pipeline_summary(data)
        # Old servers may ignore compact=true. Never print their large payloads.
        if args.mode == "status":
            allowed = {"id", "run_id", "task_type", "status", "notification_state",
                       "created_at", "submitted_at", "applied_at", "applying_at"}
            project = lambda row: scalar_fields(row, allowed)
            data = [project(row) for row in data] if isinstance(data, list) else project(data)
        emit_bounded(data, max_chars=args.max_chars or 12000)
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError, IndexError):
        parser.exit(1, "Read failed; no task was changed.\n")


if __name__ == "__main__":
    main()
