"""Strict scoring terminals and durable, explicitly resolved research blockers.

Attempt references are analyst declarations, not certification that a source was
read. Unknown subjects deliberately block all new exposure until explicitly
rescored against the same frozen source; a later run never clears them.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from math import isfinite

UNKNOWN = "reviewed_unscorable"
PROTECTED = {"title", "content", "source", "source_type", "trust_level", "merged_sources",
             "source_count", "pub_time", "url", "company_code", "company_name", "company_industry"}
AUDIT_FIELDS = ("index", "scoring_status", "reason", "decision_block", "evidence_attempt_ref",
                "source_hash", "review_binding", "reading_evidence", "rule", "reopen_condition", "supply_chain", "supply_chain_codes",
                "beneficiary_sectors")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), default=str, allow_nan=False).encode()).hexdigest()


def numeric_score(row):
    value = row.get("score")
    if row.get("scoring_status") not in (None, "scored"):
        return None
    if type(value) not in (int, float) or not 0 <= value <= 10 or not isfinite(value):
        return None
    return float(value)


def validate_attempt_ref(ref):
    if not isinstance(ref, dict):
        raise ValueError("evidence_attempt_ref requires ref/source_ref/attempted_at/outcome")
    for key in ("ref", "source_ref", "attempted_at", "outcome"):
        if not isinstance(ref.get(key), str) or not ref[key].strip():
            raise ValueError("evidence_attempt_ref missing " + key)
    try:
        stamp = datetime.fromisoformat(ref["attempted_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError()
    except ValueError as exc:
        raise ValueError("evidence_attempt_ref attempted_at requires timezone") from exc


def validate_resolution_evidence(evidence, original_attempt):
    if not isinstance(evidence, dict) or evidence.get("retrieval_status") != "obtained":
        raise ValueError("resolution_evidence requires retrieval_status:obtained")
    for key in ("ref", "source_ref", "obtained_at", "decision_support"):
        if not isinstance(evidence.get(key), str) or not evidence[key].strip():
            raise ValueError("resolution_evidence missing " + key)
    if evidence["ref"].strip() == original_attempt["ref"].strip():
        raise ValueError("resolution_evidence requires a new obtained evidence ref")
    content_hash = evidence.get("content_sha256")
    if not isinstance(content_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", content_hash):
        raise ValueError("resolution_evidence requires content_sha256")
    previous_hash = original_attempt.get("content_sha256")
    if isinstance(previous_hash, str) and content_hash.lower() == previous_hash.lower():
        raise ValueError("resolution_evidence cannot reuse previously unavailable evidence content")
    try:
        stamp = datetime.fromisoformat(evidence["obtained_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError()
    except ValueError as exc:
        raise ValueError("resolution_evidence obtained_at requires timezone") from exc


def validate_terminal(item):
    status = item.get("scoring_status", "scored")
    if status == UNKNOWN:
        if "score" not in item or item["score"] is not None:
            raise ValueError("reviewed_unscorable requires explicit score:null")
        for key in ("reason", "decision_block"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise ValueError("reviewed_unscorable requires specific " + key)
        validate_attempt_ref(item.get("evidence_attempt_ref"))
    elif status == 'routed_non_action':
        if item.get('score', 'missing') is not None or item.get('rule') != 'schedule_only_v1' or not item.get('source_hash'):
            raise ValueError('invalid server routing terminal')
    elif status != "scored" or numeric_score(item) is None:
        raise ValueError("scored requires explicit finite numeric 0..10; pending is not terminal")
    return status


def normalize_items(items, sources, *, run_id=None, task_id=None, input_hash=None, triage_plan=None):
    from app.services.research_workbench import expand_scores
    from app.services.news_triage import apply_triage
    if not isinstance(items, list):
        raise ValueError('items must be a list')
    if any(isinstance(r, dict) and r.get('scoring_status') == 'routed_non_action' for r in items):
        raise ValueError('routing terminal requires frozen server plan')
    items = expand_scores(apply_triage(items, sources, triage_plan), sources)
    if not isinstance(items, list) or len(items) != len(sources):
        raise ValueError("pipeline_scoring 必须完整覆盖全部原始新闻")
    seen, result = set(), []
    for pos, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError("pipeline_scoring item must be object")
        idx = item.get("index")
        if type(idx) is not int or not 0 <= idx < len(sources) or idx in seen:
            raise ValueError("pipeline_scoring 必须完整覆盖全部原始新闻；非法/重复 index")
        seen.add(idx)
        status = validate_terminal(item)
        source = sources[idx]
        if not isinstance(source, dict):
            raise ValueError("frozen source must be object")
        merged = {**source, **{k: v for k, v in item.items()
                              if k not in PROTECTED and k not in {"review_binding", "source_hash"}}}
        merged.update(index=idx, scoring_status=status,
                      score=None if status != "scored" else numeric_score(item),
                      source_hash=digest(source),
                      review_binding={"run_id": run_id, "task_id": task_id,
                                      "input_hash": input_hash, "index": idx})
        merged.setdefault("sentiment", "")
        merged.setdefault("sector", "")
        merged.setdefault("brief", str(source.get("content") or source.get("title") or "")[:120])
        result.append(merged)
    return sorted(result, key=lambda row: row["index"])


def unknown_news(rows):
    # Invalid cache/legacy nulls remain visible and fail closed, never turn into 0.
    return [dict(row) for row in rows if numeric_score(row) is None and row.get("scoring_status") != "routed_non_action"]


def active_blocks(db):
    from app.models.analysis import ScoringReviewBlock
    return db.query(ScoringReviewBlock).filter(ScoringReviewBlock.status == "blocked").order_by(
        ScoringReviewBlock.id).all()


def frozen_block_source(row):
    source = json.loads(row.source_json)
    if not isinstance(source, dict) or digest(source) != row.source_hash:
        raise ValueError("frozen block source hash mismatch")
    return source


def block_payload(row):
    source = frozen_block_source(row)
    return {**{key: source[key] for key in PROTECTED if key in source},
            "frozen_source": source,
            "block_id": row.id, "run_id": row.run_id, "task_id": row.task_id,
            "input_hash": row.input_hash, "index": row.news_index, "source_hash": row.source_hash,
            "reason": row.reason, "decision_block": row.decision_block,
            "evidence_attempt_ref": json.loads(row.evidence_attempt_json),
            "status": row.status,
            "reopen_condition": "Rescore the same run/index/frozen source with new evidence and explicit block resolution"}


def unscorable_news_projection(db, rows):
    """Full immutable source alongside analysis; never use compact numeric news rows."""
    from app.models.analysis import ScoringReviewBlock
    unknowns = unknown_news(rows)
    task_ids = {(row.get("review_binding") or {}).get("task_id") for row in unknowns}
    task_ids.discard(None)
    blocks = db.query(ScoringReviewBlock).filter(ScoringReviewBlock.task_id.in_(task_ids)).all() if task_ids else []
    sources = {(row.task_id, row.news_index, row.source_hash): frozen_block_source(row) for row in blocks}
    result = []
    for row in unknowns:
        binding = row.get("review_binding") or {}
        source = sources.get((binding.get("task_id"), row.get("index"), row.get("source_hash")))
        if source is None:
            # Legacy nulls still remain visible and fail closed; do not invent a frozen original.
            result.append(dict(row))
        else:
            result.append({**row, **{key: source[key] for key in PROTECTED if key in source},
                           "frozen_source": source})
    return result


def persist_blocks(db, task, rows, sources):
    from app.models.analysis import ScoringReviewBlock
    for row in unknown_news(rows):
        binding = row["review_binding"]
        existing = db.query(ScoringReviewBlock).filter_by(
            task_id=task.id, news_index=row["index"], source_hash=row["source_hash"]).first()
        if existing:
            continue
        db.add(ScoringReviewBlock(run_id=task.run_id, task_id=task.id,
            input_hash=binding["input_hash"], news_index=row["index"], source_hash=row["source_hash"],
            source_json=json.dumps(sources[row["index"]], ensure_ascii=False, default=str),
            reason=row["reason"], decision_block=row["decision_block"],
            evidence_attempt_json=json.dumps(row["evidence_attempt_ref"], ensure_ascii=False), status="blocked"))
    db.flush()


def resolved_row(db, row):
    from app.models.analysis import ScoringReviewBlock
    binding = row.get("review_binding") or {}
    if not binding.get("task_id") or not row.get("source_hash"):
        return False
    block = db.query(ScoringReviewBlock).filter_by(task_id=binding["task_id"],
        news_index=row.get("index"), source_hash=row["source_hash"]).first()
    return bool(block and block.status == "resolved")


def create_resolution_task(db, block_id):
    from app.models.analysis import ScoringReviewBlock
    from app.services.manual_ai_service import create_task
    block = db.get(ScoringReviewBlock, block_id)
    if not block or block.status != "blocked":
        raise ValueError("active scoring review block required")
    source = json.loads(block.source_json)
    if digest(source) != block.source_hash:
        raise ValueError("frozen block source hash mismatch")
    # Independent from the old run's pipeline lifecycle; no re-submit of applied tasks.
    return create_task(db, "scoring_resolution", run_id=None,
        input_ref={"block_id": block.id, "original_run_id": block.run_id},
        input_json={"block": block_payload(block), "frozen_source": source},
        dedupe_pending=False, dedupe_active=False)


def apply_resolution(db, task, output):
    from app.models.analysis import ScoringReviewBlock
    from app.utils.time_utils import local_now
    if not isinstance(output, dict):
        raise ValueError("scoring resolution must be object")
    frozen = json.loads(task.input_json)
    identity = frozen.get("block") or {}
    block = db.get(ScoringReviewBlock, identity.get("block_id"))
    if not block or block.status != "blocked" or output.get("block_id") != block.id:
        raise ValueError("active block identity mismatch")
    if any(identity.get(key) != block_payload(block).get(key) for key in (
            "run_id", "task_id", "input_hash", "index", "source_hash")):
        raise ValueError("frozen block binding mismatch")
    if digest(frozen.get("frozen_source")) != block.source_hash:
        raise ValueError("frozen resolution source mismatch")
    if output.get("scoring_status", "scored") != "scored" or numeric_score(output) is None:
        raise ValueError("resolution requires finite numeric 0..10 score")
    if not isinstance(output.get("reason"), str) or not output["reason"].strip():
        raise ValueError("resolution requires decision-specific reason")
    validate_attempt_ref(output.get("evidence_attempt_ref"))
    original_attempt = json.loads(block.evidence_attempt_json)
    if output["evidence_attempt_ref"]["ref"].strip() == original_attempt["ref"].strip():
        raise ValueError("resolution requires new evidence attempt")
    validate_resolution_evidence(output.get("resolution_evidence"), original_attempt)
    changed = db.query(ScoringReviewBlock).filter(
        ScoringReviewBlock.id == block.id, ScoringReviewBlock.status == "blocked"
    ).update({ScoringReviewBlock.status: "resolved", ScoringReviewBlock.resolved_by_task_id: task.id,
              ScoringReviewBlock.resolution_json: json.dumps(output, ensure_ascii=False),
              ScoringReviewBlock.resolved_at: local_now()}, synchronize_session=False)
    if changed != 1:
        raise ValueError("block resolution changed concurrently; reload the active block")
    return {"block_id": block.id, "status": "resolved", "resolution_task_id": task.id,
            "execution_authorized": False}


def exposure_block_reason(db, rows=()):
    if active_blocks(db) or any(not resolved_row(db, row) for row in unknown_news(rows)):
        return "reviewed_unscorable: unresolved news evidence blocks new/add exposure and candidate reactivation"
    return ""


def reject_exposure_upgrade(db, payload, rows=()):
    reason = exposure_block_reason(db, rows)
    if not reason:
        return
    rec = payload.get("rec_result") or {}
    # While subject scope is unresolved, only non-promoting candidate actions are safe.
    reviews = [row for key in ("candidate_reviews", "watchlist_reviews", "candidate_lifecycle_reviews")
               for row in (rec.get(key) or [])]
    # Even "downgrade" and "keep" restore watching status in the real lifecycle
    # writer. Only explicit blocking/archiving with no execution updates is safe.
    safe = {"archive", "archived", "dismiss", "dismissed", "cancel", "cancelled", "block", "blocked"}
    safe_review_fields = {"code", "id", "watchlist_item_id", "tracker_item_id", "review_action",
                          "action", "lifecycle_action", "reason", "lifecycle_reason", "note"}
    if rec.get("buy_recommendations") or any(
        isinstance(row, dict) and str(row.get("review_action") or row.get("action")
            or row.get("lifecycle_action") or "keep").strip().lower() not in safe for row in reviews):
        raise ValueError(reason)
    if any(isinstance(row, dict) and any(key not in safe_review_fields and value not in (None, "", [], {})
           for key, value in row.items()) for row in reviews):
        raise ValueError(reason)
    for action in payload.get("actions") or []:
        if isinstance(action, dict) and str(action.get("action") or "").lower() in {
            "buy", "add", "add_position", "resume", "买入", "加仓"}:
            raise ValueError(reason)
