"""Reviewable outcome repair proposals. Ordinary backfill never calls apply."""
import hashlib
import json

from app.models.recommendation_outcome import RecommendationOutcome
from app.services.outcome_backfill import WINDOWS, MEASUREMENT_VERSION, backfill_one
from app.utils.time_utils import local_now


METRICS = [f"{kind}_{n}d" for n in WINDOWS for kind in ("pnl", "price", "benchmark", "excess")]
METRICS += ["max_gain_pct", "max_loss_pct", "hit_target", "hit_stop", "benchmark_quality", "envelope_source"]
BASIS = ["effective_date", "execution_date", "execution_price", "execution_status",
         "execution_source", "position_id", "evaluation_price_source"]


def _proposal(db, outcome):
    # This is a transient object: never add/merge it into the caller's session.
    values = {column.name: getattr(outcome, column.name) for column in outcome.__table__.columns}
    candidate = RecommendationOutcome(**values)
    for attr in METRICS:
        setattr(candidate, attr, False if attr in {"hit_target", "hit_stop"} else None)
    candidate.measurement_meta_json = None
    backfill_one(db, candidate)
    changes = {attr: {"old": getattr(outcome, attr), "new": getattr(candidate, attr)}
               for attr in METRICS + BASIS if getattr(outcome, attr) != getattr(candidate, attr)}
    # An existing non-null value may not be erased when its replacement lacks
    # verified final evidence. Missing future windows can stay missing.
    missing_replacements = [attr for attr, change in changes.items()
                            if change["old"] is not None and change["new"] is None]
    metadata = json.loads(candidate.measurement_meta_json or "{}")
    complete_evidence = any(item.get("status") == "verified"
                            for item in metadata.get("windows", {}).values()) and not missing_replacements
    report = {"outcome_id": outcome.id, "contract": MEASUREMENT_VERSION,
              "changes": changes, "evidence": metadata,
              "repair_ready": complete_evidence,
              "blocked_fields": missing_replacements,
              "backup_plan": "Export exact affected outcome rows and dependent aggregates before explicit apply; retain original snapshot evidence."}
    report["proposal_sha256"] = hashlib.sha256(
        json.dumps(report, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    return report, candidate


def propose_outcome_repair(db, outcome):
    """Read-only comparison; no flush, commits, trades or notifications."""
    with db.no_autoflush:
        report, _candidate = _proposal(db, outcome)
    return report


def apply_validated_outcome_repair(db, outcome, *, expected_sha256, reason, backup_reference):
    """Explicit caller-owned transaction, requiring a current reviewed proposal.

    No scheduler or startup entrypoint invokes this function. The caller must
    export the affected rows before passing their backup reference.
    """
    if not reason or not backup_reference:
        raise ValueError("Reviewed repair reason and backup reference are required")
    report, candidate = _proposal(db, outcome)
    if report["proposal_sha256"] != expected_sha256:
        raise ValueError("Repair evidence or current values changed; review a fresh proposal")
    if not report["repair_ready"]:
        raise ValueError("Repair lacks verified replacement evidence")
    for attr in METRICS + BASIS:
        setattr(outcome, attr, getattr(candidate, attr))
    metadata = json.loads(candidate.measurement_meta_json or "{}")
    metadata["validated_repair"] = {"reason": reason, "backup_reference": backup_reference,
        "proposal_sha256": expected_sha256, "before_after": report["changes"],
        "applied_at": local_now().isoformat()}
    outcome.measurement_meta_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True, default=str)
    outcome.last_calc_at = local_now()
    return report
