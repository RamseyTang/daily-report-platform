#!/usr/bin/env python3
"""Read-only dry-run: judge whether watchlist / archive condition text is machine-readable.

READ-ONLY: no positions.json write, no DB, no notification.

This script never imports the application database layer, never opens the
production SQLite file, never instantiates a PositionTracker, and never
calls mark_watchlist_checked / update_watchlist_item / archive / trigger.
It opens positions.json with mode "rb", works on an in-memory deep copy,
and writes parse-failure audits only to a temp file (or nowhere with
--no-audit).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from collections import Counter
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

BANNER = "READ-ONLY: no positions.json write, no DB, no notification"

# Make backend/ importable when the script is run from the repo root or scripts/.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.services.condition_grammar import (  # noqa: E402
    classify_clause,
    invalidation_clauses,
    supported_grammar_hint,
    trigger_clauses,
)


ACTIVE_STATUSES = {"watching", "blocked", "price_deviated"}
DEFAULT_SINCE = "2026-10-20"
HIGHLIGHT_CODES = ("600939", "002430")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _item_date(item: dict[str, Any]) -> str:
    for key in (
        "archived_at", "archived_date", "closed_date", "closed_at",
        "updated_at", "added_date", "added_at", "created_at",
        "recommend_date", "entry_date", "triggered_at", "exit_date",
    ):
        value = str(item.get(key) or "")[:10]
        if len(value) == 10 and value[4] == "-" and value[7] == "-":
            return value
    return ""


def _rule_confirm(item: dict[str, Any]) -> str:
    rule = item.get("trigger_rule") or {}
    if isinstance(rule, str):
        try:
            rule = json.loads(rule)
        except Exception:
            rule = {}
    if isinstance(rule, dict):
        confirm = str(rule.get("confirm_condition") or "").strip()
        if confirm:
            return confirm
    return str(item.get("confirm_condition") or "").strip()


def _classify_invalidate(text: str) -> list[dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return [{
            "clause": "",
            "tier": 0,
            "kind": "missing",
            "parseable": False,
            "reason": "缺少可机器判定的失效条件",
            "executor": "none",
        }]
    return [classify_clause(clause) for clause in invalidation_clauses(raw)]


def _confirm_report(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    if not raw:
        return {
            "text": "",
            "readable": True,
            "kind": "empty",
            "reason": "无确认条件",
        }
    # A confirm string may be a single supported leaf (minute confirm, indicator,
    # price). Do not treat "或" as creating independent invalidation clauses here
    # unless each part classifies as parseable.
    parts = trigger_clauses(raw)
    reports = [classify_clause(part) for part in parts]
    readable = all(row["parseable"] for row in reports)
    kinds = [row["kind"] for row in reports]
    reasons = [row["reason"] for row in reports if not row["parseable"]]
    return {
        "text": raw,
        "readable": readable,
        "kind": ",".join(kinds),
        "reason": "；".join(reasons),
        "parts": reports,
    }


def evaluate_item(item: dict[str, Any]) -> dict[str, Any]:
    code = str(item.get("code") or item.get("symbol") or "")
    status = str(item.get("status") or "")
    lifecycle_reason = str(item.get("lifecycle_reason") or item.get("archive_reason") or "")
    invalidate = str(item.get("invalidate_condition") or "")
    clauses = _classify_invalidate(invalidate)
    confirm = _confirm_report(_rule_confirm(item))
    fail_reasons: list[str] = []
    if any(not row["parseable"] for row in clauses):
        fail_reasons.extend(
            f"失效子句不可执行：{row['clause'] or '(空)'}（{row['reason']}）"
            for row in clauses if not row["parseable"]
        )
    if not confirm["readable"]:
        fail_reasons.append(f"确认条件不可执行：{confirm['text']}（{confirm['reason']}）")
    would_pass = not fail_reasons
    return {
        "code": code,
        "name": str(item.get("name") or ""),
        "status": status,
        "lifecycle_status": str(item.get("lifecycle_status") or ""),
        "lifecycle_reason": lifecycle_reason,
        "invalidate_condition": invalidate,
        "clauses": clauses,
        "confirm_condition": confirm,
        "would_pass_automation_check": would_pass,
        "reason_if_no": "；".join(fail_reasons),
        "thesis_invalidation": str(item.get("thesis_invalidation") or ""),
    }


def _load_positions(path: Path) -> tuple[dict[str, Any], str]:
    digest = _sha256(path)
    with path.open("rb") as handle:
        payload = json.loads(handle.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"positions.json is not an object: {path}")
    return deepcopy(payload), digest


def _iter_named_lists(data: dict[str, Any]) -> list[tuple[str, list]]:
    out = []
    for key in (
        "watchlist", "watchlist_archive",
        "pending_sells", "pending_sells_archive",
        "closed", "open",
    ):
        value = data.get(key)
        if isinstance(value, list):
            out.append((key, value))
    return out


def _find_code(data: dict[str, Any], code: str) -> list[tuple[str, dict[str, Any]]]:
    found = []
    for key, items in _iter_named_lists(data):
        for item in items:
            if isinstance(item, dict) and str(item.get("code") or "") == code:
                found.append((key, item))
    return found


def _clause_texts(item: dict[str, Any]) -> list[tuple[str, str]]:
    texts: list[tuple[str, str]] = []
    for key in ("invalidate_condition", "trigger_condition", "confirm_condition", "thesis_invalidation"):
        value = str(item.get(key) or "").strip()
        if value:
            texts.append((key, value))
    rule = item.get("trigger_rule") or {}
    if isinstance(rule, str):
        try:
            rule = json.loads(rule)
        except Exception:
            rule = {}
    if isinstance(rule, dict):
        confirm = str(rule.get("confirm_condition") or "").strip()
        if confirm:
            texts.append(("trigger_rule.confirm_condition", confirm))
    return texts


def scan_archives(data: dict[str, Any], since: str) -> dict[str, Any]:
    buckets = Counter()
    examples: dict[str, list[str]] = {}
    totals = Counter()
    scanned = 0
    for key in ("watchlist_archive", "pending_sells_archive", "closed", "watchlist", "pending_sells"):
        items = data.get(key) or []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            when = _item_date(item)
            if key.endswith("archive") or key == "closed":
                if when and when < since:
                    continue
            scanned += 1
            for field, text in _clause_texts(item):
                if field == "invalidate_condition":
                    rows = [classify_clause(c) for c in invalidation_clauses(text)]
                elif field == "thesis_invalidation":
                    rows = [{
                        "tier": 3, "kind": "thesis_invalidation", "parseable": False,
                        "reason": "thesis_invalidation 仅供人工审核，不进入自动执行",
                        "clause": part,
                    } for part in invalidation_clauses(text) or [text]]
                else:
                    rows = [classify_clause(c) for c in trigger_clauses(text)]
                for row in rows:
                    label = f"tier{row.get('tier', 0)}:{row.get('kind') or 'unparseable'}"
                    buckets[label] += 1
                    totals[f"tier{row.get('tier', 0)}"] += 1
                    examples.setdefault(label, [])
                    sample = f"{item.get('code')}:{field}:{row.get('clause')}"
                    if sample not in examples[label] and len(examples[label]) < 5:
                        examples[label].append(sample)
    return {
        "since": since,
        "items_scanned": scanned,
        "tier_counts": dict(totals),
        "kind_counts": dict(buckets),
        "examples": examples,
    }


def format_report(rows: list[dict[str, Any]], archive: dict[str, Any], highlights: dict[str, Any]) -> str:
    lines = [BANNER, ""]
    lines.append(f"评估候选（status in {sorted(ACTIVE_STATUSES)}）：{len(rows)} 条")
    for row in rows:
        mark = "PASS" if row["would_pass_automation_check"] else "FAIL"
        lines.append(
            f"  [{mark}] {row['code']} {row['name']} status={row['status']}"
            f" lifecycle={row['lifecycle_status'] or '-'} reason={row['lifecycle_reason'][:80]}"
        )
        for clause in row["clauses"]:
            state = "ok" if clause.get("parseable") else "unparseable"
            lines.append(
                f"      invalidate {state} kind={clause.get('kind')} "
                f"tier={clause.get('tier')} :: {clause.get('clause')!s} :: {clause.get('reason') or ''}"
            )
        confirm = row["confirm_condition"]
        lines.append(
            f"      confirm {'ok' if confirm['readable'] else 'unparseable'} "
            f"kind={confirm['kind']} :: {confirm['text'] or '（空）'} :: {confirm.get('reason') or ''}"
        )
        if not row["would_pass_automation_check"]:
            lines.append(f"      would_pass_automation_check=no :: {row['reason_if_no']}")
        else:
            lines.append("      would_pass_automation_check=yes")
    lines.append("")
    lines.append("重点标的 600939 / 002430（全表检索，含非活跃状态）：")
    if not highlights:
        lines.append("  （positions.json 中未找到这两只）")
    for code, hits in highlights.items():
        if not hits:
            lines.append(f"  {code}: 未找到")
            continue
        for key, row in hits:
            lines.append(
                f"  {code} in {key}: status={row['status']} "
                f"would_pass={row['would_pass_automation_check']} :: {row['reason_if_no'] or 'ok'}"
            )
            for clause in row["clauses"]:
                lines.append(
                    f"      {clause.get('kind')} parseable={clause.get('parseable')} "
                    f":: {clause.get('clause')} :: {clause.get('reason')}"
                )
    lines.append("")
    lines.append(f"归档/已平仓子句分类（since {archive['since']}，扫描 {archive['items_scanned']} 条）：")
    for tier, count in sorted(archive["tier_counts"].items()):
        lines.append(f"  {tier}: {count}")
    for kind, count in sorted(archive["kind_counts"].items(), key=lambda kv: (-kv[1], kv[0])):
        samples = " | ".join(archive["examples"].get(kind, [])[:3])
        lines.append(f"    {kind}: {count}  例: {samples}")
    lines.append("")
    lines.append("受支持语法（Tier 1）提示：")
    lines.append(supported_grammar_hint())
    return "\n".join(lines) + "\n"


def run(
    positions_path: Path,
    *,
    since: str = DEFAULT_SINCE,
    no_audit: bool = False,
    audit_path: Path | None = None,
) -> dict[str, Any]:
    print(BANNER, flush=True)
    data, digest_before = _load_positions(positions_path)

    audit_handle = None
    audit_file = None
    if not no_audit:
        audit_file = audit_path or Path(tempfile.mkstemp(prefix="dryrun_parse_failures_", suffix=".jsonl")[1])
        audit_handle = audit_file.open("a", encoding="utf-8")

    watch = [
        item for item in (data.get("watchlist") or [])
        if isinstance(item, dict) and str(item.get("status") or "") in ACTIVE_STATUSES
    ]
    rows = [evaluate_item(item) for item in watch]

    if audit_handle is not None:
        try:
            for row in rows:
                for clause in row["clauses"]:
                    if clause.get("parseable"):
                        continue
                    payload = {
                        "symbol": row["code"],
                        "rule_id": "dryrun",
                        "clause": clause.get("clause") or "",
                        "reason": clause.get("reason") or "",
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                        "side": "dryrun",
                        "source": "dryrun_condition_reeval",
                    }
                    audit_handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        finally:
            audit_handle.close()

    highlights: dict[str, Any] = {}
    for code in HIGHLIGHT_CODES:
        hits = []
        for key, item in _find_code(data, code):
            hits.append((key, evaluate_item(item)))
        highlights[code] = hits

    archive = scan_archives(data, since)
    report = format_report(rows, archive, highlights)
    print(report, end="")

    digest_after = _sha256(positions_path)
    if digest_after != digest_before:
        raise RuntimeError(
            f"positions.json hash changed during dry-run: {digest_before} -> {digest_after}"
        )
    return {
        "banner": BANNER,
        "positions_path": str(positions_path),
        "sha256": digest_after,
        "rows": rows,
        "highlights": highlights,
        "archive": archive,
        "audit_file": str(audit_file) if audit_file else "",
        "report": report,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only condition readability dry-run")
    parser.add_argument(
        "positions",
        nargs="?",
        default=str(_BACKEND_DIR / "legacy" / "data" / "positions.json"),
        help="Path to positions.json (opened read-only)",
    )
    parser.add_argument("--since", default=DEFAULT_SINCE, help="Archive scan start date (YYYY-MM-DD)")
    parser.add_argument("--no-audit", action="store_true", help="Do not write any parse-failure log")
    parser.add_argument("--audit-path", default="", help="Optional temp jsonl path (never the production file)")
    parser.add_argument("--json-out", default="", help="Optional path to write the machine-readable result")
    args = parser.parse_args(argv)

    path = Path(args.positions)
    # Refuse to write to the production audit log even if a caller passes it.
    production_audit = _BACKEND_DIR / "data" / "trigger_parse_failures.jsonl"
    audit_path = Path(args.audit_path) if args.audit_path else None
    if audit_path and audit_path.resolve() == production_audit.resolve():
        raise SystemExit("refusing to write production trigger_parse_failures.jsonl; omit --audit-path or pass a temp file")

    result = run(path, since=args.since, no_audit=args.no_audit, audit_path=audit_path)
    if args.json_out:
        out = Path(args.json_out)
        serializable = dict(result)
        out.write_text(json.dumps(serializable, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
