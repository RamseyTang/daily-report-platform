"""Shadow-book condition capture, backfill, admission, and audit helpers.

This module reuses the live condition_grammar and admission/exit helpers.
It is not a second parser.
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

STORED_REC_FIELDS = (
    "code",
    "name",
    "trigger_condition",
    "invalidate_condition",
    "invalidate_rules",
    "trigger_rule",
    "stop_loss",
    "buy_price",
    "target_price",
    "position_size",
    "entry_mode",
    "candidate_status",
    "skip_reason",
    "valid_until",
    "hard_stop_loss",
    "intraday_hard_stop_pct",
    "exit_plan",
    "quant_score",
    "position_pct",
    "entry_price",
    "thesis_invalidation",
    "ref_price",
)

# Historical, non-secret manual_io dumps that contain contemporaneous rec_json.
# Empty recommendation lists are included so backfill can record that we looked.
BACKFILL_SOURCES = (
    ("task_477_input.json", "2026-11-02", 171),
    ("task_478_input.json", "2026-11-03", 172),
    ("task_481_input.json", "2026-11-04", 174),
    ("task_483_input.json", "2026-11-05", 175),
    ("task_486_input.json", "2026-11-06", 177),
    ("task_489_input.json", "2026-11-09", 179),
    ("task_492_input.json", "2026-11-10", 181),
    ("task_495_input.json", "2026-11-11", 183),
)

MANUAL_IO_DIR = Path(__file__).resolve().parents[2] / "manual_io"
DEFAULT_POOL_DIR = Path(__file__).resolve().parents[2] / "legacy" / "data" / "shadow_pools"
SHADOW_PARSE_FAILURE_PATH = (
    Path(__file__).resolve().parents[2] / "data" / "shadow_parse_failures.jsonl"
)


def conditions_sidecar_path(market_date: str, run_id, pool_dir: Optional[Path] = None) -> Path:
    return Path(pool_dir or DEFAULT_POOL_DIR) / f"pool_{str(market_date)[:10]}_run{run_id}.conditions.json"


def pool_json_files(market_date: str, pool_dir: Optional[Path] = None) -> List[Path]:
    """Return contemporaneous pool payloads, excluding *.conditions.json sidecars."""
    root = Path(pool_dir or DEFAULT_POOL_DIR)
    if not root.exists():
        return []
    files = []
    for path in root.glob(f"pool_{str(market_date)[:10]}_run*.json"):
        if path.name.endswith(".conditions.json"):
            continue
        files.append(path)
    return sorted(files, key=lambda p: p.stat().st_mtime)


def rules_from_invalidate_text(text: Any, existing: Any = None) -> List[Dict[str, Any]]:
    """Derive structured {type, params} rules from stored text via the live grammar."""
    if isinstance(existing, list) and existing:
        return list(existing)
    from app.services.condition_grammar import close_exit_clause, invalidation_clauses

    rules: List[Dict[str, Any]] = []
    for clause in invalidation_clauses(text):
        parsed = close_exit_clause(clause)
        if not parsed:
            continue
        kind, threshold = parsed
        if kind == "close_price":
            rules.append({"type": kind, "params": {"price": threshold, "stop": True}})
        elif kind == "holding_days":
            rules.append({"type": kind, "params": {"days": int(threshold)}})
        elif kind == "negative_news":
            rules.append({"type": kind, "params": {"score": threshold}})
        else:
            rules.append({"type": kind})
    return rules


def slim_stored_rec(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Copy exact stored fields; parse structured rules only as an additive cache."""
    if not isinstance(rec, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in STORED_REC_FIELDS:
        if key in rec and rec[key] is not None:
            out[key] = rec[key]
    text = out.get("invalidate_condition")
    if text and not out.get("invalidate_rules"):
        out["invalidate_rules"] = rules_from_invalidate_text(text)
    elif text and out.get("invalidate_rules"):
        # Keep caller-supplied rules as-is; do not rewrite punctuation or prices.
        pass
    return out


def _as_rec_json(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            loaded = json.loads(value)
        except json.JSONDecodeError:
            return None
        return loaded if isinstance(loaded, dict) else None
    return None


def extract_manual_io_conditions(path: Path) -> Dict[str, Dict[str, Any]]:
    """Read rec_json blocks from a manual_io task_*_input.json file. Exact copy."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for item in data.get("recommendations") or []:
        if not isinstance(item, dict):
            continue
        rec = _as_rec_json(item.get("rec_json")) or item
        code = str(rec.get("code") or item.get("code") or "")
        if not code:
            continue
        # Only treat a rec_json buy recommendation as a signal source.
        if "rec_json" not in item and not rec.get("invalidate_condition") and not rec.get("trigger_condition"):
            continue
        slim = slim_stored_rec(rec)
        if item.get("code") and "code" not in slim:
            slim["code"] = item["code"]
        if item.get("name") and "name" not in slim:
            slim["name"] = item["name"]
        out[code] = slim
    return out


def backfill_pool_conditions(
    *,
    manual_io_dir: Optional[Path] = None,
    pool_dir: Optional[Path] = None,
    sources: Iterable[tuple] = BACKFILL_SOURCES,
    overwrite: bool = True,
) -> Dict[str, Any]:
    """Write sidecar JSON next to pool files. Never overwrites pool_*.json payloads."""
    src_dir = Path(manual_io_dir or MANUAL_IO_DIR)
    dest_dir = Path(pool_dir or DEFAULT_POOL_DIR)
    dest_dir.mkdir(parents=True, exist_ok=True)
    report: Dict[str, Any] = {"written": [], "empty": [], "missing_source": [], "skipped_existing": []}
    for name, market_date, run_id in sources:
        src = src_dir / name
        if not src.exists():
            report["missing_source"].append({"file": name, "market_date": market_date, "run_id": run_id})
            continue
        conditions = extract_manual_io_conditions(src)
        payload = {
            "market_date": market_date,
            "run_id": run_id,
            "source": f"manual_io/{name}",
            "conditions": conditions,
        }
        dest = conditions_sidecar_path(market_date, run_id, dest_dir)
        if dest.exists() and not overwrite:
            report["skipped_existing"].append(str(dest))
            continue
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
        tmp.replace(dest)
        entry = {"path": str(dest), "market_date": market_date, "run_id": run_id, "codes": sorted(conditions)}
        if conditions:
            report["written"].append(entry)
        else:
            report["empty"].append(entry)
    return report


def _sidecar_for_payload(payload: Dict[str, Any], pool_dir: Path) -> Optional[Path]:
    market_date = str(payload.get("market_date") or "")[:10]
    run_id = payload.get("run_id")
    if not market_date:
        return None
    if run_id is not None:
        exact = conditions_sidecar_path(market_date, run_id, pool_dir)
        if exact.exists():
            return exact
    cands = sorted(pool_dir.glob(f"pool_{market_date}_run*.conditions.json"))
    return cands[-1] if cands else None


def stored_rec_map(pool: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Collect stored recs / conditions by code from a (possibly merged) pool."""
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(pool, dict):
        return out
    conditions = pool.get("conditions")
    if isinstance(conditions, dict):
        for code, rec in conditions.items():
            if isinstance(rec, dict):
                out[str(code)] = dict(rec)
    for rec in pool.get("buy_recommendations") or pool.get("recs") or []:
        if isinstance(rec, dict) and rec.get("code"):
            code = str(rec["code"])
            out[code] = {**out.get(code, {}), **slim_stored_rec(rec)}
    for detail in pool.get("details") or []:
        if not isinstance(detail, dict) or not detail.get("code"):
            continue
        code = str(detail["code"])
        attached = detail.get("rec") if isinstance(detail.get("rec"), dict) else None
        if attached:
            out[code] = {**out.get(code, {}), **slim_stored_rec(attached)}
        elif detail.get("invalidate_condition") or detail.get("trigger_condition"):
            out[code] = {**out.get(code, {}), **slim_stored_rec(detail)}
    return out


def merge_pool_conditions(payload: Optional[Dict[str, Any]], *, pool_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Overlay sidecar/file conditions onto a pool payload in memory. No DB writes."""
    if not isinstance(payload, dict):
        return payload
    root = Path(pool_dir or DEFAULT_POOL_DIR)
    merged = dict(payload)
    file_conditions: Dict[str, Dict[str, Any]] = {}
    sidecar = _sidecar_for_payload(merged, root) if root.exists() else None
    if sidecar is not None:
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("shadow condition sidecar unreadable (%s): %s", sidecar, exc)
            data = {}
        raw = data.get("conditions") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            for code, rec in raw.items():
                if isinstance(rec, dict):
                    file_conditions[str(code)] = slim_stored_rec(rec)
    existing = stored_rec_map(merged)
    # Sidecar / file conditions win over a stale cached payload that lacks text.
    combined = {**existing, **file_conditions}
    merged["conditions"] = combined
    if combined:
        recs = []
        seen = set()
        for rec in merged.get("buy_recommendations") or []:
            if not isinstance(rec, dict) or not rec.get("code"):
                continue
            code = str(rec["code"])
            recs.append({**rec, **combined.get(code, {})})
            seen.add(code)
        for code, rec in combined.items():
            if code not in seen:
                recs.append(dict(rec))
        merged["buy_recommendations"] = recs
    return merged


@contextmanager
def using_shadow_parse_failure_path(path: Optional[Path] = None):
    """Point live audit writes at the shadow path for the duration of a call."""
    from app.services import trigger_monitor as tm

    target = Path(path or SHADOW_PARSE_FAILURE_PATH)
    previous = tm.PARSE_FAILURE_PATH
    tm.PARSE_FAILURE_PATH = target
    try:
        yield target
    finally:
        tm.PARSE_FAILURE_PATH = previous


def audit_shadow_parse_failure(item, clause, reason, side="", source="shadow", path=None):
    from app.services.trigger_monitor import _audit_parse_failure

    dest = Path(path or SHADOW_PARSE_FAILURE_PATH)
    with using_shadow_parse_failure_path(dest):
        _audit_parse_failure(item or {}, clause, reason, side=side, source=source, path=dest)


def _ref_price_for(pool: Dict[str, Any], rec: Dict[str, Any], code: str) -> float:
    def _num(value) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.0
        return number if number == number else 0.0

    for key in ("ref_price", "entry_price"):
        number = _num(rec.get(key))
        if number > 0:
            return number
    for detail in pool.get("details") or []:
        if str(detail.get("code") or "") != code:
            continue
        number = _num((detail.get("info") or {}).get("price"))
        if number > 0:
            return number
    feats = (pool.get("price_features") or {}).get(code) or {}
    return _num(feats.get("close"))


def _trigger_rule(rec: Dict[str, Any]) -> Dict[str, Any]:
    try:
        from app.services.pipeline_service import _trigger_rule_from_rec
        return _trigger_rule_from_rec(rec) or {}
    except Exception:
        rule = rec.get("trigger_rule")
        return rule if isinstance(rule, dict) else {}


def admit_shadow_rec(pool: Dict[str, Any], rec: Dict[str, Any], *, audit_path=None) -> Optional[Dict[str, Any]]:
    """Fail-closed admission using stored text + the live candidate_automation_issue helper.

    Fresh quant_topn text is never used as a stand-in for missing historical sentences.
    """
    from app.services.trigger_monitor import candidate_automation_issue

    code = str((rec or {}).get("code") or "")
    stored = stored_rec_map(pool).get(code) or {}
    # Fresh quant_topn text is never a fill-in for missing stored sentences.
    condition = str(stored.get("invalidate_condition") or "").strip()
    admitted = dict(rec or {})
    for key in STORED_REC_FIELDS:
        if stored.get(key) not in (None, "", []):
            admitted[key] = stored[key]
    if not condition:
        audit_shadow_parse_failure(
            admitted or rec or {"code": code},
            "",
            "missing stored invalidate_condition",
            side="admission",
            source="shadow",
            path=audit_path,
        )
        return None
    admitted["code"] = code or admitted.get("code")
    admitted["ref_price"] = _ref_price_for(pool, admitted, code)
    issue = ""
    with using_shadow_parse_failure_path(audit_path or SHADOW_PARSE_FAILURE_PATH):
        issue = candidate_automation_issue(admitted, _trigger_rule(admitted))
    if issue:
        audit_shadow_parse_failure(
            admitted,
            condition,
            issue,
            side="admission",
            source="shadow",
            path=audit_path,
        )
        return None
    admitted["invalidate_rules"] = rules_from_invalidate_text(
        admitted.get("invalidate_condition"),
        admitted.get("invalidate_rules"),
    )
    return admitted


# Never copy these onto a fill / pending record after the book has set them.
_STATE_DO_NOT_OVERWRITE = {
    "code", "name", "buy_price", "entry_price", "entry_date", "qty", "cost",
    "held", "peak", "last", "signal_date", "valid_until",
}


def attach_condition_state(dest: Dict[str, Any], source: Dict[str, Any]) -> Dict[str, Any]:
    """Copy stored clauses onto pending / open shadow state without clobbering book fields."""
    for key in STORED_REC_FIELDS:
        if key in _STATE_DO_NOT_OVERWRITE:
            continue
        if source.get(key) not in (None, "", []) and key not in dest:
            dest[key] = source[key]
    return dest
