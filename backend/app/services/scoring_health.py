"""Detect scoring-distribution drift without changing recommendation thresholds."""

from __future__ import annotations

from statistics import median
from collections import Counter
from math import isfinite
from typing import Any
import hashlib
import json

from sqlalchemy import desc

from app.models.analysis import AnalysisRun, AnalyzedNews


from app.services.scoring_terminal import numeric_score as _score, validate_terminal, UNKNOWN


def _submission_audit(scoring_method, submitted_items, raw_news, high_threshold, mid_threshold):
    """Check declarations and source excerpts, never certify human reading."""
    warnings = []
    method = scoring_method if isinstance(scoring_method, dict) else {}
    name = method.get("name")
    declared = isinstance(name, str) and bool(name.strip())
    ceiling = method.get("score_ceiling")
    valid_ceiling = type(ceiling) in (int, float) and 0 <= ceiling <= 10 and isfinite(ceiling)
    if not declared:
        warnings.append("scoring_method_missing_or_invalid")
    if not valid_ceiling:
        warnings.append("declared_score_ceiling_missing_or_invalid")
    else:
        if ceiling < high_threshold:
            warnings.append("declared_score_ceiling_below_high_threshold")
        if ceiling < mid_threshold:
            warnings.append("declared_score_ceiling_below_mid_threshold")

    rows = submitted_items if isinstance(submitted_items, list) else []
    sources = raw_news if isinstance(raw_news, list) else []
    indices = Counter(
        row["index"] for row in rows
        if isinstance(row, dict) and type(row.get("index")) is int
        and 0 <= row["index"] < len(sources)
    )
    evidence_rows = []
    invalid_indices = 0
    s1_without_content = 0
    for row in rows:
        if not isinstance(row, dict):
            invalid_indices += 1
            continue
        idx = row.get("index")
        declares_s1 = str(row.get("evidence_level") or "").strip().upper() == "S1"
        if type(idx) is not int or not 0 <= idx < len(sources) or indices[idx] != 1:
            invalid_indices += 1
            s1_without_content += declares_s1
            continue
        source = sources[idx] if isinstance(sources[idx], dict) else {}
        evidence = row.get("reading_evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        checked = {"index": idx}
        for field in ("title", "content"):
            quote = evidence.get(f"{field}_quote")
            original = source.get(field)
            # Match only immutable cached source text, not submitted replacements or briefs.
            checked[f"{field}_excerpt_matched"] = (
                isinstance(quote, str) and bool(quote.strip())
                and isinstance(original, str) and quote in original
            )
        evidence_rows.append(checked)
        s1_without_content += declares_s1 and not checked["content_excerpt_matched"]
    title_count = sum(row["title_excerpt_matched"] for row in evidence_rows)
    content_count = sum(row["content_excerpt_matched"] for row in evidence_rows)
    covered = sum(row["title_excerpt_matched"] or row["content_excerpt_matched"] for row in evidence_rows)
    if invalid_indices:
        warnings.append("reading_evidence_invalid_or_duplicate_index")
    if s1_without_content:
        warnings.append("s1_without_content_evidence")
    if not covered:
        warnings.append("reading_evidence_missing_or_unverifiable")
    elif covered < len(sources):
        warnings.append("reading_evidence_partial")
    return {
        "scoring_method": {
            "status": "declared" if declared else "missing_or_invalid",
            "declared_name": name if declared else None,
            "declared_score_ceiling": ceiling if valid_ceiling else None,
            "ceiling_verified": False,
        },
        "reading_evidence": {
            "source": "stage_cache.raw_news",
            "source_count": len(sources),
            "unique_valid_index_count": len(evidence_rows),
            "title_excerpt_matched_count": title_count,
            "content_excerpt_matched_count": content_count,
            "invalid_or_duplicate_index_rows": invalid_indices,
            "human_reading_verified": False,
            "source_authority_verified": False,
            "s1_without_content_evidence_count": s1_without_content,
            "items": evidence_rows,
        },
    }, warnings


def build_scoring_health(
    db,
    run: AnalysisRun,
    analyzed_news: list[dict[str, Any]],
    *,
    high_threshold: float,
    mid_threshold: float,
    scoring_method: Any = None,
    submitted_items: Any = None,
    raw_news: Any = None,
    previous_health: Any = None,
) -> dict[str, Any]:
    total = len(analyzed_news)
    numeric_rows = [row for row in analyzed_news if _score(row) is not None]
    numeric_count = len(numeric_rows)
    unknown_count = sum(row.get("scoring_status") == UNKNOWN for row in analyzed_news)
    terminal_count = 0
    for row in analyzed_news:
        try:
            validate_terminal(row)
            terminal_count += 1
        except ValueError:
            pass
    high_count = sum(_score(row) >= high_threshold for row in numeric_rows)
    mid_count = sum(
        mid_threshold <= _score(row) < high_threshold
        for row in numeric_rows
    )
    comparable = (
        db.query(AnalysisRun)
        .filter(
            AnalysisRun.id != run.id,
            AnalysisRun.status == "completed",
            AnalysisRun.total_news >= 100,
            AnalysisRun.high_value_count.isnot(None),
            AnalysisRun.mid_value_count.isnot(None),
            AnalysisRun.high_value_threshold == high_threshold,
            AnalysisRun.mid_value_threshold == mid_threshold,
            ~db.query(AnalyzedNews.id).filter(
                AnalyzedNews.run_id == AnalysisRun.id, AnalyzedNews.score.is_(None)
            ).exists(),
        )
        .order_by(desc(AnalysisRun.id))
        .limit(20)
        .all()
    )
    baseline_high = [float(row.high_value_count or 0) / float(row.total_news) for row in comparable]
    baseline_mid = [float(row.mid_value_count or 0) / float(row.total_news) for row in comparable]
    high_rate = high_count / numeric_count if numeric_count else 0.0
    mid_rate = mid_count / numeric_count if numeric_count else 0.0
    high_median = median(baseline_high) if baseline_high else None
    mid_median = median(baseline_mid) if baseline_mid else None
    submission_audit, warnings = _submission_audit(
        scoring_method, submitted_items, raw_news, high_threshold, mid_threshold,
    )
    def fingerprint(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    binding = {
        "run_id": run.id, "run_date": str(run.run_date),
        "raw_hash": fingerprint(raw_news), "analyzed_hash": fingerprint(analyzed_news),
    }
    # Only the same source AND scoring result may carry a submission audit forward.
    old = previous_health if isinstance(previous_health, dict) else {}
    saved = old.get("submission_audit_snapshot")
    if submitted_items is None and isinstance(saved, dict):
        if (isinstance(raw_news, list) and saved.get("binding") == binding
                and old.get("submission_audit_hash") == fingerprint(saved)
                and isinstance(saved.get("audit"), dict)
                and isinstance(saved.get("warnings"), list)):
            submission_audit = saved["audit"]
            warnings = [w for w in saved["warnings"]
                        if w not in {"declared_score_ceiling_below_high_threshold",
                                     "declared_score_ceiling_below_mid_threshold"}]
            ceiling = submission_audit["scoring_method"]["declared_score_ceiling"]
            if ceiling is not None:
                if ceiling < high_threshold:
                    warnings.append("declared_score_ceiling_below_high_threshold")
                if ceiling < mid_threshold:
                    warnings.append("declared_score_ceiling_below_mid_threshold")
        else:
            warnings.append("submission_audit_binding_mismatch")
    if unknown_count:
        warnings.append("reviewed_unscorable_requires_explicit_resolution")
    if terminal_count < total:
        warnings.append("nonterminal_or_invalid_scoring_rows")
    snapshot = {"binding": binding, "audit": submission_audit, "warnings": list(warnings)}
    if total >= 200 and len(comparable) >= 3:
        if mid_count >= 30 and mid_rate >= max(0.05, float(mid_median or 0) * 3):
            warnings.append("中价值新闻占比显著高于同阈值历史中位数，请抽样复核阈值附近评分")
        if high_count >= 20 and high_rate >= max(0.03, float(high_median or 0) * 3):
            warnings.append("高价值新闻占比显著高于同阈值历史中位数，请复核评分尺度")

    cutoff_samples = sorted(
        (
            {
                "title": str(row.get("title") or "")[:120],
                "score": _score(row),
                "sector": str(row.get("sector") or "")[:40],
            }
            for row in numeric_rows
            if mid_threshold <= _score(row) <= mid_threshold + 0.5
        ),
        key=lambda row: row["score"],
        reverse=True,
    )[:12]
    return {
        **submission_audit,
        "submission_audit_snapshot": snapshot,
        "submission_audit_hash": fingerprint(snapshot),
        "status": "warning" if warnings else "ok",
        "thresholds": {"high": high_threshold, "mid": mid_threshold},
        "review_complete": terminal_count == total,
        "numeric_complete": numeric_count == total,
        "counts": {"total": total, "high": high_count, "mid": mid_count,
                   "routed_non_action": sum(r.get("scoring_status") == "routed_non_action" for r in analyzed_news), "numeric_scored": numeric_count, "reviewed_unscorable": unknown_count,
                   "terminal_reviewed": terminal_count, "invalid_or_pending": total - terminal_count},
        "rate_denominator": "numeric_scored",
        "rates": {"high": round(high_rate, 4), "mid": round(mid_rate, 4)},
        "baseline": {
            "comparable_runs": len(comparable),
            "high_rate_median": round(high_median, 4) if high_median is not None else None,
            "mid_rate_median": round(mid_median, 4) if mid_median is not None else None,
        },
        "warnings": warnings,
        "cutoff_samples": cutoff_samples,
    }
