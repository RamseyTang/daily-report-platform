"""
Pipeline 服务 - 包装 main.py 的 generate_report() 流程，将结果持久化到数据库。

主体函数 run_full_pipeline 留在本文件；纯辅助层（缓存/状态/解析/落库/行业/cleanup）
已拆到 app.services.pipeline 子包，本文件顶部统一 re-export 维持外部 import 兼容
（dashboard.py / pipeline.py / positions.py 等仍可 from app.services.pipeline_service
import 任意符号）。
"""

import hashlib
import json
import logging
import os
import pickle
import re
import time
from copy import deepcopy
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.config import tracker_position_strategy_version
from legacy.collectors.range_52w import sanitize_52w
from app.utils.legacy_bridge import init_legacy_path, patch_legacy_config
from app.utils.log_handler import set_current_run_id
from app.utils.quote_quality import is_trusted_quote_time_quality
from app.utils.time_utils import local_now, local_now_iso, local_today
from app.utils.trading_dates import latest_trading_day_on_or_before, market_snapshot_date_for_run, pipeline_market_date
from app.models.analysis import AnalysisRun, AnalyzedNews, AISummary
from app.models.snapshot import StockSnapshot, DailyIndex
from app.models.position import Position
from app.models.stock_analysis import Recommendation
from app.models.task_log import TaskLog

# ── 子包再导出（保持外部 import 路径不变）──────────────────────────
from app.services.pipeline.cache import (
    AI_CACHE_DIR, STAGE_CACHE_DIR,
    _ai_cache_path, _stage_cache_path, StageCache,
)
from app.services.pipeline.parsers import _parse_pub_time, _parse_date
from app.services.pipeline.state import (
    _pipeline_state, get_pipeline_state, _parse_interrupted_meta,
    update_pipeline_state_for_run,
)
from app.services.pipeline.cleanup import (
    cleanup_today_analysis, clear_date_cache_files,
    find_resumable_run, find_paused_run,
)
from app.services.pipeline.persistence import (
    MANUAL_OUTCOME_MODEL_NAME,
    _save_indices, _save_snapshots, _save_analysis, _save_recommendations,
)
from app.services.pipeline.industry import (
    _INDUSTRY_CACHE_FILE,
    _load_industry_cache, _save_industry_cache,
    _sina_prefix, _no_proxy_session, _decode_response, _clean_industry_value,
    _fetch_industry_10jqka, _fetch_industry_sina, _fetch_industry_sina_suggest,
    _fetch_industry_from_akshare,
    _get_stock_industry, _get_stock_industry_with_reason,
    _lookup_sector, _is_suspicious_sector,
)
from app.services.trigger_monitor import (
    upsert_live_trigger_candidate,
    _mark_outcome_archived,
    _mark_outcome_live_status,
    candidate_automation_issue,
    CANDIDATE_EXECUTION_FIELDS,
    _rule_summary,
    sync_archived_tracker_candidates,
)
from app.services.market_data import snapshot_price_info_map
from app.services.data_health import classify_candidate_data_health
from app.services.operational_health import record_operational_health
from app.services.trigger_execution_audit import run_trigger_execution_audit

logger = logging.getLogger(__name__)


from app.services.scoring_terminal import numeric_score


def _strict_bool(value) -> bool:
    return value is True or str(value or "").strip().lower() in {"1", "true", "yes", "on"}

_NEWS_STAGE_DEPENDENT_KEYS = (
    "raw_news",
    "raw_news_collected_at",
    "raw_news_window_start",
    "raw_news_window_end",
    "analyzed_news",
    "news_scoring_health",
    "summary",
    "risks",
    "operations",
    "rec_result",
    "review_result",
    "review_input_positions",
    "phase_a_done",
)


def _news_collection_window(db: Session, run: AnalysisRun, now: datetime = None) -> tuple[datetime, datetime]:
    """Incremental news window: continuous from last successful collection end.

    Prefer the durable news_collection_cursor (last collect window_end - overlap).
    Fall back to previous completed run started_at - 30m (legacy) when no cursor.
    Cap lookback at 7 days; default 72h when nothing prior exists.
    """
    window_end = now or local_now()
    target = getattr(run, 'market_snapshot_date', None) or run.run_date
    if target and target < window_end.date():
        # A historical close is evaluated with information available at 15:00 CST.
        window_end = datetime.combine(target, datetime.min.time()).replace(hour=15)
    from app.services.news_collection_cursor import get_last_window_end, OVERLAP_MINUTES
    cursor_end = get_last_window_end(db)
    if target and target < (now or local_now()).date():
        # A later global cursor cannot establish historical window coverage.
        window_start = window_end - timedelta(days=7)
    elif cursor_end is not None and cursor_end <= window_end:
        window_start = cursor_end - timedelta(minutes=OVERLAP_MINUTES)
    else:
        previous_started_at = (
            db.query(AnalysisRun.started_at)
              .filter(
                  AnalysisRun.id < run.id,
                  AnalysisRun.status == "completed",
                  AnalysisRun.started_at.isnot(None),
                  AnalysisRun.started_at <= window_end,
              )
              .order_by(desc(AnalysisRun.started_at))
              .limit(1)
              .scalar()
        )
        if previous_started_at:
            window_start = previous_started_at - timedelta(minutes=30)
        else:
            window_start = window_end - timedelta(hours=72)
    return max(window_start, window_end - timedelta(days=7)), window_end


def _set_run_market_snapshot_date(run: AnalysisRun, market_date: date | None) -> bool:
    """Persist the market date used by this run; return whether it changed."""
    if not run or not market_date:
        return False
    if getattr(run, "market_snapshot_date", None) == market_date:
        return False
    run.market_snapshot_date = market_date
    return True


def _record_completed_trigger_execution_audit(
    db: Session, run: AnalysisRun,
) -> dict | None:
    """Record the tracker audit only after this run has durably completed."""
    if run.status != "completed" or run.completed_at is None:
        return None
    audit_date = run.market_snapshot_date or market_snapshot_date_for_run(run)
    return run_trigger_execution_audit(db, audit_date, run_id=run.id)


def _ensure_snapshot_persisted(db: Session, snapshot: dict, target_date: date | None) -> None:
    """Stage cache hits must still have a complete DB copy for Phase C/outcome review."""
    if not snapshot or not target_date:
        return
    _assert_snapshot_authority(snapshot, target_date)
    codes = [str(code or "").strip() for code in snapshot.keys() if str(code or "").strip()]
    if not codes:
        return
    existing_codes = {
        code for (code,) in (
            db.query(StockSnapshot.code)
          .filter(StockSnapshot.date == target_date)
              .filter(StockSnapshot.code.in_(codes))
              .all()
        )
    }
    missing_snapshot = {
        code: data for code, data in snapshot.items()
        if str(code or "").strip() not in existing_codes
    }
    if not missing_snapshot:
        return
    _save_snapshots(db, missing_snapshot, target_date=target_date)
    logger.info(
        f"[B2/8] 缓存快照已补写到数据库：date={target_date} "
        f"missing_rows={len(missing_snapshot)} total_snapshot={len(snapshot)}"
    )


def _assert_realtime_collection_date(target_date: date) -> None:
    """Do not collect live indices into a frozen historical session."""
    now = local_now()
    available_date = pipeline_market_date(now.date(), now)
    if target_date != available_date:
        raise RuntimeError(
            f"冻结行情日期 {target_date} 与当前行情日期 {available_date} 不同；"
            "缺少历史阶段缓存，不能使用实时行情补写历史记录"
        )


def _assert_snapshot_authority(snapshot: dict, target_date: date) -> None:
    """Reject a market-wide snapshot whose price time cannot support this run."""
    if not snapshot:
        raise RuntimeError(f"全市场快照为空，不能继续分析 target_date={target_date}")
    if len(snapshot) < 1000:
        return
    trusted = 0
    for data in snapshot.values():
        if not isinstance(data, dict):
            continue
        try:
            quote_at = datetime.fromisoformat(str(data.get("quote_at") or ""))
        except (TypeError, ValueError):
            continue
        if quote_at.tzinfo is not None:
            quote_at = quote_at.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        quality = str(data.get("time_quality") or "unknown")
        if not is_trusted_quote_time_quality(quality):
            continue
        if quote_at.date() == target_date and float(data.get("price") or 0) > 0:
            trusted += 1
    minimum = max(1000, int(len(snapshot) * 0.90))
    if trusted < minimum:
        raise RuntimeError(
            f"全市场快照可信时间覆盖不足：trusted={trusted}/{len(snapshot)}，"
            f"minimum={minimum} target_date={target_date}"
        )


def _ensure_indices_persisted(db: Session, market_data: dict, target_date: date | None) -> None:
    """Stage cache hits must still have DB indices for dashboard/Phase C context."""
    if not market_data or not target_date:
        return
    if market_data.get("_manual_input_provenance"):
        from app.services.manual_stage_freeze import persist_frozen_indices
        persist_frozen_indices(db, market_data, target_date)
        return
    raw = (market_data or {}).get("indices", {}) or {}
    if not raw:
        return
    expected_names = set(raw.keys()) if isinstance(raw, dict) else {
        str(item.get("name") or "").strip()
        for item in raw if isinstance(item, dict) and str(item.get("name") or "").strip()
    }
    existing_names = {
        name for (name,) in (
            db.query(DailyIndex.index_name)
              .filter(DailyIndex.date == target_date)
              .all()
        )
    }
    if expected_names and expected_names.issubset(existing_names):
        return
    _save_indices(db, market_data, target_date=target_date)
    logger.info(f"[B1/8] 缓存指数已补写到数据库：date={target_date} rows={len(raw)}")


def _snapshot_from_db(db: Session, target_date: date | None) -> dict:
    if not target_date:
        return {}
    rows = db.query(StockSnapshot).filter(StockSnapshot.date == target_date).all()
    return {
        r.code: sanitize_52w({
            "name": r.name or "",
            "price": r.price or 0,
            "change_pct": r.change_pct or 0,
            "volume": r.volume or 0,
            "turnover": r.turnover or 0,
            "mkt_cap": r.mkt_cap or 0,
            "pe": r.pe or 0,
            "pb": r.pb or 0,
            "high_52w": r.high_52w,
            "low_52w": r.low_52w,
            "quote_at": r.quote_at.isoformat(timespec="seconds") if r.quote_at else "",
            "captured_at": r.captured_at.isoformat(timespec="seconds") if r.captured_at else "",
            "quote_source": r.source or "",
            "source": r.source or "",
            "market_phase": r.market_phase or "unknown",
            "is_final": bool(r.is_final),
        })
        for r in rows if r.code
    }


def _safe_json_list(value) -> list:
    try:
        parsed = json.loads(value or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _analysis_from_db(db: Session, run_id: int) -> tuple[list, list, list, list]:
    news_rows = (
        db.query(AnalyzedNews)
          .filter(AnalyzedNews.run_id == run_id)
          .order_by(AnalyzedNews.id.asc())
          .all()
    )
    analyzed_news = [{
        "title": n.title or "",
        "content": n.content or "",
        "source": n.source or "",
        "source_type": n.source_type or "",
        "trust_level": n.trust_level or "",
        "merged_sources": _safe_json_list(n.merged_sources),
        "source_count": n.source_count or 1,
        "pub_time": str(n.pub_time) if n.pub_time else "",
        "url": n.url or "",
        "score": n.score,
        **json.loads(n.scoring_metadata_json or "{}"),
        "sector": n.sector or "",
        "sentiment": n.sentiment or "",
        "brief": n.brief or "",
        "market_direction": n.market_direction or "",
        "market_stance": n.market_stance or "",
        "facts": n.facts or "",
        "inference": n.inference or "",
        "core_logic": n.core_logic or "",
        "operation": n.operation or "",
        "risk": n.risk or "",
    } for n in news_rows]

    summary, risks, operations = [], [], []
    row = (
        db.query(AISummary)
          .filter(AISummary.run_id == run_id)
          .order_by(desc(AISummary.id))
          .first()
    )
    if row:
        for attr, fallback in (
            ("summary_json", summary),
            ("risks_json", risks),
            ("operations_json", operations),
        ):
            try:
                parsed = json.loads(getattr(row, attr) or "[]")
                if attr == "summary_json":
                    summary = parsed if isinstance(parsed, list) else []
                elif attr == "risks_json":
                    risks = parsed if isinstance(parsed, list) else []
                else:
                    operations = parsed if isinstance(parsed, list) else []
            except Exception:
                if attr == "summary_json":
                    summary = fallback
                elif attr == "risks_json":
                    risks = fallback
                else:
                    operations = fallback
    return analyzed_news, summary, risks, operations


def _recommendations_from_db(db: Session, run_id: int) -> tuple[dict, dict]:
    rec_result = {"buy_recommendations": []}
    review_result = {
        "hold_reviews": [],
        "sell_recommendations": [],
        "reduce_recommendations": [],
    }
    rows = (
        db.query(Recommendation)
          .filter(Recommendation.run_id == run_id)
          .order_by(Recommendation.id.asc())
          .all()
    )
    for row in rows:
        try:
            payload = json.loads(row.rec_json or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if row.rec_type == "buy":
            rec_result["buy_recommendations"].append(payload)
        elif row.rec_type == "hold":
            review_result["hold_reviews"].append(payload)
        elif row.rec_type == "sell":
            review_result["sell_recommendations"].append(payload)
        elif row.rec_type == "reduce":
            review_result["reduce_recommendations"].append(payload)
    return rec_result, review_result


def _news_stage_cache_ttl_seconds() -> int:
    try:
        from config import NEWS_STAGE_CACHE_TTL_SECONDS
        return int(NEWS_STAGE_CACHE_TTL_SECONDS)
    except Exception:
        return 3600


def _trigger_rule_from_rec(rec: dict) -> dict:
    """从 AI 推荐里抽取结构化触发规则；没有则返回空 dict，交给监控文本兜底。"""
    rule = rec.get("trigger_rule") if isinstance(rec, dict) else None
    if isinstance(rule, dict) and rule:
        return rule
    keys = (
        "trigger_type", "breakout_price", "price_min", "price_max",
        "pullback_price", "confirm_required", "confirm_condition",
        "volume_condition", "min_volume_ratio", "max_chase_pct",
        "chase_anchor_price", "all_of", "any_of",
    )
    out = {k: rec.get(k) for k in keys if rec.get(k) not in (None, "", [])}
    if out:
        out.setdefault("version", 1)
        out.setdefault("source", "ai_fields")
    return out


def _trigger_condition_from_rec(rec: dict) -> str:
    rule = _trigger_rule_from_rec(rec)
    summary = _rule_summary(rule) if rule else ""
    return str(rec.get("trigger_condition") or "").strip() or (
        f"结构化执行：{summary}" if summary else ""
    )



class _SkipLiveAdvice(Exception):
    pass


def _live_advice_llm_skip_reason(db, pipeline_ai_mode: str = "") -> str:
    """纸面/手动模式下直接跳过实盘 AI 建议的 LLM 请求，而不是靠付费开关报错拦截。"""
    from app.services.config_service import get_config as _gc
    from app.services.llm_guard import paid_llm_enabled
    mode = str(_gc(db, "trading.mode") or "").strip().lower()
    if mode == "paper":
        return "trading.mode=paper"
    if str(pipeline_ai_mode or "").strip().lower() == "manual":
        return "pipeline_main=manual"
    if not paid_llm_enabled():
        return "付费 LLM 未开启"
    return ""

def _evidence_level_from_rec(rec: dict) -> str:
    if not isinstance(rec, dict):
        return ""
    thesis = rec.get("thesis") if isinstance(rec.get("thesis"), dict) else {}
    serenity = rec.get("serenity_thesis") if isinstance(rec.get("serenity_thesis"), dict) else {}
    raw = str(
        rec.get("evidence_level")
        or thesis.get("evidence_level")
        or serenity.get("evidence_level")
        or ""
    ).upper()
    match = re.search(r"\bS([123])\b", raw)
    return f"S{match.group(1)}" if match else ""


def _candidate_lifecycle_from_rec(rec: dict) -> tuple[str, str]:
    lifecycle = rec.get("candidate_lifecycle") if isinstance(rec, dict) else None
    if isinstance(lifecycle, dict):
        return (
            str(lifecycle.get("status") or "watching"),
            str(lifecycle.get("reason") or lifecycle.get("note") or ""),
        )
    return "watching", ""


def _candidate_review_list(rec_result: dict) -> list[dict]:
    """兼容多个字段名，支持 AI/手动综合决策复核已有待触发候选。"""
    if not isinstance(rec_result, dict):
        return []
    reviews: list[dict] = []
    for key in ("candidate_reviews", "watchlist_reviews", "candidate_lifecycle_reviews"):
        value = rec_result.get(key)
        if isinstance(value, list):
            reviews.extend([x for x in value if isinstance(x, dict)])
    return reviews


def _apply_candidate_lifecycle_reviews(db: Session, tracker, rec_result: dict, *, run_id: int = 0) -> int:
    """应用已有待触发候选的 keep/upgrade/downgrade/archive 复核结果。

    这一步只处理“已有 watchlist 项”，新增 buy 仍走原 buy_recommendations。
    archive 会同步关闭对应 pending outcome；downgrade/keep/upgrade 只更新审计字段和规则。
    """
    from app.services.scoring_terminal import reject_exposure_upgrade
    reject_exposure_upgrade(db, {"rec_result": rec_result})
    reviews = _candidate_review_list(rec_result)
    if not reviews:
        return 0

    try:
        from app.models.live_trading import LiveTriggerCandidate
    except Exception:
        LiveTriggerCandidate = None

    updated = 0
    watchlist = tracker.get_watchlist()
    by_id = {str(w.get("id") or ""): w for w in watchlist if w.get("id")}
    active_by_code = {}
    for item in watchlist:
        if item.get("status") in ("watching", "price_deviated", "blocked") and item.get("code"):
            active_by_code.setdefault(str(item["code"]), []).append(item)
    review_results = []
    rec_result["candidate_review_results"] = review_results
    reviewed_ids = set()
    for review in reviews:
        item_id = str(
            review.get("watchlist_item_id")
            or review.get("tracker_item_id")
            or review.get("id")
            or ""
        )
        code = str(review.get("code") or "").strip()
        item = by_id.get(item_id) if item_id else None
        resolution_error = ""
        if item_id:
            if item is None:
                resolution_error = "candidate_id_not_found"
            elif code and str(item.get("code")) != code:
                resolution_error = "candidate_id_code_mismatch"
            elif item.get("status") not in ("watching", "price_deviated", "blocked"):
                resolution_error = "candidate_not_active"
        elif code:
            matches = active_by_code.get(code, [])
            if len(matches) == 1:
                item = matches[0]
            else:
                resolution_error = "candidate_code_ambiguous_use_id" if matches else "candidate_code_not_found"
        else:
            resolution_error = "candidate_identity_required"
        if resolution_error:
            review_results.append({"code": code, "watchlist_item_id": item_id,
                                   "status": "not_applied", "reason": resolution_error})
            logger.warning("[候选池复核] %s: %s", code or item_id, resolution_error)
            continue

        item_id = str(item.get("id") or "")
        code = str(item.get("code") or code)
        if item_id in reviewed_ids:
            review_results.append({"code": code, "watchlist_item_id": item_id,
                                   "status": "not_applied", "reason": "duplicate_candidate_review"})
            continue
        reviewed_ids.add(item_id)
        action = str(
            review.get("review_action")
            or review.get("action")
            or review.get("lifecycle_action")
            or "keep"
        ).strip().lower()
        if action not in {
            "keep", "upgrade", "promote", "raise", "downgrade", "deprioritize", "lower",
            "block", "blocked", "archive", "archived", "dismiss", "dismissed", "cancel", "cancelled",
        }:
            review_results.append({"code": code, "watchlist_item_id": item_id,
                                   "status": "not_applied", "reason": "unknown_candidate_review_action"})
            continue
        reason = str(review.get("reason") or review.get("lifecycle_reason") or review.get("note") or "")
        if action in ("archive", "archived", "dismiss", "dismissed", "cancel", "cancelled"):
            archived = tracker.archive_watchlist_item(item_id, reason or "综合决策复核归档")
            if archived:
                updated += 1
                live_candidate_id = None
                if LiveTriggerCandidate is not None:
                    row = (
                        db.query(LiveTriggerCandidate)
                        .filter(
                            LiveTriggerCandidate.tracker_item_id == item_id,
                            LiveTriggerCandidate.status.in_(["pending", "blocked"]),
                        )
                        .order_by(desc(LiveTriggerCandidate.id))
                        .first()
                    )
                    if row:
                        row.status = "archived"
                        row.archive_reason = reason or "综合决策复核归档"
                        row.lifecycle_status = "archived"
                        row.lifecycle_reason = row.archive_reason
                        row.archived_at = local_now()
                        live_candidate_id = row.id
                _mark_outcome_archived(
                    db,
                    code=code,
                    watchlist_item_id=item_id,
                    live_candidate_id=live_candidate_id,
                    reason=reason or "综合决策复核归档",
                )
                if LiveTriggerCandidate is not None and live_candidate_id:
                    _mark_outcome_live_status(
                        db,
                        row,
                        "skipped",
                        reason or "综合决策复核归档",
                    )
            continue

        rule_update = _trigger_rule_from_rec(review)
        changes_execution = any(
            key in review and review.get(key) not in (None, "")
            for key in CANDIDATE_EXECUTION_FIELDS
        )
        execution_updates = {
            key: review[key]
            for key in CANDIDATE_EXECUTION_FIELDS
            if key in review and review.get(key) not in (None, "", [], {})
        }
        review_issue = ""
        if changes_execution and not rule_update:
            review_issue = "候选复核修改了执行条件，但没有提交完整 trigger_rule"
        elif changes_execution:
            proposed = dict(item)
            proposed.update({
                key: value for key, value in review.items()
                if value not in (None, "")
            })
            proposed["trigger_rule"] = rule_update
            review_issue = candidate_automation_issue(proposed, rule_update)
        if review_issue:
            blocked_reason = f"候选复核未应用：{review_issue}"
            tracker.update_watchlist_item(
                item_id,
                status="blocked",
                lifecycle_status="blocked",
                lifecycle_reason=blocked_reason,
                **execution_updates,
            )
            if LiveTriggerCandidate is not None:
                row = (
                    db.query(LiveTriggerCandidate)
                    .filter(
                        LiveTriggerCandidate.tracker_item_id == item_id,
                        LiveTriggerCandidate.status.in_(["pending", "blocked"]),
                    )
                    .order_by(desc(LiveTriggerCandidate.id))
                    .first()
                )
                if row:
                    row.status = "blocked"
                    row.lifecycle_status = "blocked"
                    row.lifecycle_reason = blocked_reason
                    row.archive_reason = blocked_reason
                    _mark_outcome_live_status(db, row, "blocked", blocked_reason)
            updated += 1
            logger.warning("[候选池复核] %s(%s) 被阻塞: %s", item.get("name"), code, review_issue)
            continue

        if action in ("downgrade", "deprioritize", "lower"):
            lifecycle_status = "downgraded"
        elif action in ("upgrade", "promote", "raise"):
            lifecycle_status = "watching"
        elif action in ("block", "blocked"):
            lifecycle_status = "blocked"
        else:
            lifecycle_status = "watching"

        if lifecycle_status != "blocked":
            active_sibling = next((
                sibling for sibling in tracker.get_watchlist()
                if sibling is not item
                and str(sibling.get("id") or "") != item_id
                and sibling.get("status") in ("watching", "price_deviated")
                and (
                    (
                        _strict_bool(item.get("is_add_position"))
                        and _strict_bool(sibling.get("is_add_position"))
                        and sibling.get("target_position_id") == item.get("target_position_id")
                    )
                    or (
                        not _strict_bool(item.get("is_add_position"))
                        and not _strict_bool(sibling.get("is_add_position"))
                        and str(sibling.get("code") or "") == code
                    )
                )
            ), None)
            if active_sibling is not None:
                lifecycle_status = "blocked"
                reason = (
                    "候选复核未恢复：同一执行槽位已有活跃候选 "
                    f"{active_sibling.get('id') or active_sibling.get('code')}"
                )

        fields = {
            "status": "blocked" if lifecycle_status == "blocked" else "watching",
            "lifecycle_status": lifecycle_status,
            "lifecycle_reason": reason or f"综合决策复核：{action}",
            "trigger_condition": execution_updates.get("trigger_condition") or (
                f"结构化执行：{_rule_summary(rule_update)}" if rule_update else None
            ),
            "invalidate_condition": execution_updates.get("invalidate_condition"),
            "trigger_rule": rule_update or None,
            "catalyst": review.get("catalyst"),
            "catalyst_eta_days": review.get("catalyst_eta_days"),
            "max_active_days": review.get("max_active_days"),
            "candidate_valid_days": review.get("candidate_valid_days") or review.get("max_active_days"),
            "target_price": review.get("target_price"),
            "stop_loss": review.get("stop_loss"),
            "position_size": review.get("position_size"),
            "holding_type": review.get("holding_type"),
            "horizon": review.get("horizon"),
            "planned_min_trading_days": review.get("planned_min_trading_days"),
            "planned_max_trading_days": review.get("planned_max_trading_days"),
            "review_interval_trading_days": review.get("review_interval_trading_days"),
            "hard_stop_loss": review.get("hard_stop_loss"),
            "soft_stop_loss": review.get("soft_stop_loss"),
            "thesis_invalidation": review.get("thesis_invalidation"),
        }
        fields.update({
            key: value
            for key, value in execution_updates.items()
            if key not in {"trigger_condition", "invalidate_condition", "trigger_rule"}
        })
        updated_item = tracker.update_watchlist_item(item_id, **fields)
        if updated_item:
            updated += 1
            live_candidate = upsert_live_trigger_candidate(db, updated_item, run_id=run_id or updated_item.get("run_id") or 0)
            if live_candidate is not None:
                if lifecycle_status == "blocked":
                    live_candidate.status = "blocked"
                    live_candidate.archive_reason = updated_item.get("lifecycle_reason") or reason
                    _mark_outcome_live_status(
                        db,
                        live_candidate,
                        "blocked",
                        live_candidate.archive_reason or "候选复核已阻塞",
                    )
                live_candidate.lifecycle_status = updated_item.get("lifecycle_status") or lifecycle_status
                live_candidate.lifecycle_reason = updated_item.get("lifecycle_reason") or reason

    if updated:
        db.flush()
        logger.info("[候选池复核] 已更新 %s 个待触发候选", updated)
    return updated


def _is_news_stage_cache_stale(
    stage_cache: StageCache,
    now_ts: float = None,
    ttl_seconds: int = None,
) -> bool:
    """Phase A 新闻阶段缓存是否过期。

    旧缓存没有 raw_news_collected_at 时回退到阶段缓存文件 mtime；新缓存超过 TTL
    后刷新，防止上午资讯源还没放全，下午继续 Phase B 仍使用早盘新闻。
    """
    if not stage_cache.has("raw_news"):
        return False
    from app.services.manual_stage_freeze import validate_manual_news_binding
    if validate_manual_news_binding(stage_cache):
        return False
    if ttl_seconds is None:
        ttl_seconds = _news_stage_cache_ttl_seconds()
    if ttl_seconds < 0:
        return False
    if ttl_seconds == 0:
        return True
    collected_at = stage_cache.get("raw_news_collected_at")
    if collected_at is None:
        try:
            collected_ts = os.path.getmtime(stage_cache.path)
        except OSError:
            return False
    else:
        try:
            collected_ts = float(collected_at)
        except (TypeError, ValueError):
            return True
    now_ts = time.time() if now_ts is None else now_ts
    return now_ts - collected_ts > ttl_seconds


def _invalidate_news_stage_cache(stage_cache: StageCache, ai_cache_path: str = None):
    """清掉依赖旧 raw_news 的阶段缓存，保留行情类缓存。"""
    stage_cache.drop(*_NEWS_STAGE_DEPENDENT_KEYS)
    if ai_cache_path and os.path.exists(ai_cache_path):
        try:
            os.remove(ai_cache_path)
        except OSError as e:
            logger.warning(f"[A1/8] 删除旧 AI 新闻缓存失败: {e}")


def run_full_pipeline(
    db: Session,
    run_id: int,
    config_overrides: dict = None,
    pause_after_phase_a: bool = True,
    require_cached_news: bool = False,
):
    """执行完整分析流程（带阶段级缓存续跑 + 两阶段暂停）

    Phase A（早盘新闻段）：
      Step 1 采集新闻 → Step 4a AI 评分 → 暂停（等待人工"继续"）
    Phase B（盘中行情段）：
      Step 2 行情/宏观 → Step 3 全量A股快照 → Step 4b 综合报告 →
      Step 5 持仓/推荐 → Step 6 实盘建议 → Step 7 钉钉推送

    每个阶段跑完都会把结果落盘到 StageCache；下次如果同 run_id 再次进入本函数
    （典型场景：/pipeline/resume 重用失败的 run_id 或 /pipeline/continue 接续 Phase B），
    已完成的阶段会直接从缓存加载，跳过该阶段的 API 调用和 DB 写入。
    全部成功后清除所有缓存。

    pause_after_phase_a:
        True  - 默认。Phase A 完成后落 paused 状态并返回，等待 /pipeline/continue
        False - 不暂停，跑完整条流水线（用于 /pipeline/continue 接续）
    """
    init_legacy_path()

    # 应用配置覆盖
    if config_overrides:
        patch_legacy_config(
            ai_config=config_overrides.get("ai"),
            news_config=config_overrides.get("news_sources"),
            api_keys=config_overrides.get("api_keys"),
            scoring_config=config_overrides.get("scoring"),
            notification_config=config_overrides.get("notification"),
        )

    # 设置日志 run_id
    set_current_run_id(run_id)

    # 更新运行状态
    _pipeline_state.update(
        running=True,
        run_id=run_id,
        progress=0,
        state_recovery_required=False,
    )

    run = db.get(AnalysisRun, run_id)
    run.status = "running"
    run.started_at = run.started_at or local_now()
    run.error_msg = None
    db.commit()

    # 所有阶段写入的"日期字段"统一以 run 的启动日期为准，而非 datetime.now()：
    # 跨 0 点运行时，才不会把昨天发起的分析记成今天的持仓/推荐/报告。
    _run_date = run.run_date or local_today()
    _run_date_str = _run_date.strftime("%Y-%m-%d")
    _market_data_date = pipeline_market_date(_run_date, run.started_at)
    if _set_run_market_snapshot_date(run, _market_data_date):
        db.commit()
    if _market_data_date != _run_date:
        logger.info(
            f"[calendar] run_date={_run_date} 为盘前或非交易日研究，行情/指数日期使用 {_market_data_date}"
        )
    try:
        from app.services.manual_ai_service import get_ai_mode
        pipeline_ai_mode = get_ai_mode(db, "pipeline_main")
        live_advice_mode = get_ai_mode(db, "live_advice")
    except Exception:
        pipeline_ai_mode = "api"
        live_advice_mode = "api"

    # 阶段缓存 & AI 缓存路径，两个都以 run_id 为 key
    stage_cache = StageCache(_stage_cache_path(run_id))
    ai_cache_path = _ai_cache_path(run_id)
    is_resume = bool(stage_cache.data) or os.path.exists(ai_cache_path)
    if is_resume:
        logger.info(f"[续跑] run#{run_id} 检测到阶段缓存，从最近一个已完成阶段继续")

    try:
        # 导入 legacy 模块
        from collectors.news_collector import NewsCollector
        from collectors.akshare_collector import AkshareCollector
        from collectors.macro_collector import MacroCollector
        from collectors.stock_universe import StockUniverse
        from utils.trading_calendar import is_trading_day, next_trading_day, trading_status
        from analyzer.claude_analyzer import ClaudeAnalyzer, AIAnalysisInterrupted
        from tracker.position_tracker import PositionTracker
        from tracker.stock_recommender import StockRecommender
        from notifier.dingtalk import DingTalkNotifier
        # 注意：不要在此处 import os —— 顶层已经导入；在函数内再 import 会让 os
        # 变成整个函数的局部变量，导致 import 语句之前的 os.xxx 触发 UnboundLocalError。

        # ════════════════════════ Phase A：早盘新闻段 ════════════════════════
        # ── Step 1: 采集新闻 ──
        phase_a_done_before_news_refresh = stage_cache.has("phase_a_done")
        from app.services.manual_stage_freeze import validate_manual_news_binding, validate_manual_market_binding
        from app.services.process_gates import legacy_manual_gates_enabled
        try:
            validate_manual_news_binding(stage_cache, db=db, run_id=run_id)
            validate_manual_market_binding(stage_cache, _market_data_date, run_id=run_id)
        except Exception as _gate_exc:
            if legacy_manual_gates_enabled(db):
                raise
            logger.warning(f"[gates] 旧人工冻结/收据校验未通过，已按 process.legacy_manual_gates=off 旁路: {_gate_exc}")
        from app.services.postclose_audit import assert_historical_news_window
        assert_historical_news_window(run, stage_cache, local_now())
        if require_cached_news and not stage_cache.get("raw_news"):
            raise ValueError("显式新闻复用缺少缓存，拒绝重新采集")
        if not require_cached_news and _is_news_stage_cache_stale(stage_cache):
            collected_at = stage_cache.get("raw_news_collected_at")
            try:
                age_seconds = int(time.time() - float(collected_at))
            except (TypeError, ValueError):
                age_seconds = -1
            logger.info(
                f"[A1/8] 阶段新闻缓存已过期"
                f"{f' ({age_seconds}s)' if age_seconds >= 0 else ''}，重新采集并重评"
            )
            _invalidate_news_stage_cache(stage_cache, ai_cache_path)

        if stage_cache.has("raw_news"):
            raw_news = stage_cache.get("raw_news")
            news_source_health = stage_cache.get("news_source_health", {})
            if news_source_health:
                record_operational_health("news_sources", news_source_health, run_id=run.id)
                _pipeline_state.update(news_source_health=news_source_health)
            _pipeline_state.update(current_step="采集新闻资讯", progress=10)
            logger.info(f"[A1/8] 缓存命中：复用 {len(raw_news)} 条新闻，跳过采集")
        else:
            _pipeline_state.update(current_step="采集新闻资讯", progress=10)
            news_window_start, news_window_end = _news_collection_window(db, run)
            logger.info(
                "[A1/8] 采集新闻资讯... 增量窗口 %s -> %s",
                news_window_start.strftime("%Y-%m-%d %H:%M:%S"),
                news_window_end.strftime("%Y-%m-%d %H:%M:%S"),
            )
            news_collector = NewsCollector()
            raw_news = news_collector.collect(
                window_start=news_window_start,
                window_end=news_window_end,
            )
            news_source_health = news_collector.last_health
            logger.info(f"  原始资讯: {len(raw_news)} 条")
            stage_cache.set("raw_news", raw_news)
            stage_cache.set("news_source_health", news_source_health)
            record_operational_health("news_sources", news_source_health, run_id=run.id)
            _pipeline_state.update(news_source_health=news_source_health)
            stage_cache.set("raw_news_collected_at", time.time())
            stage_cache.set("raw_news_window_start", news_window_start.isoformat(timespec="seconds"))
            stage_cache.set("raw_news_window_end", news_window_end.isoformat(timespec="seconds"))
            stage_cache.set("news_execution_audit", {
                "executed_at": local_now().isoformat(timespec="seconds"),
                "effective_date": str(getattr(run, 'market_snapshot_date', None) or run.run_date),
                "asof_cutoff": news_window_end.isoformat(timespec="seconds"),
            })
            assert_historical_news_window(run, stage_cache, local_now())
            try:
                from app.services.news_collection_cursor import set_last_window
                set_last_window(db, news_window_start, news_window_end, run_id=run.id, note="pipeline_collect")
            except Exception as _cursor_exc:
                logger.warning("[A1/8] news_collection_cursor update failed: %s", _cursor_exc)

        # ── Step 4a: AI 评分（不依赖行情数据，只依赖新闻文本） ──
        if stage_cache.has("analyzed_news"):
            analyzed_news = stage_cache.get("analyzed_news")
            _pipeline_state.update(current_step="AI分析打分", progress=40)
            logger.info(f"[A2/8] 缓存命中：复用 {len(analyzed_news)} 条 AI 评分结果")
        else:
            if pipeline_ai_mode == "manual":
                from app.services.manual_ai_service import (
                    TASK_PIPELINE_SCORING,
                    build_pipeline_scoring_input,
                    create_task,
                    mark_run_manual_waiting,
                )
                # 精简手动通道：先预筛（≤300 条、紧凑字段），被筛掉的以规则低分保留在缓存
                from app.services.manual_ai_lean import prepare_manual_scoring
                raw_news, _lean_input = prepare_manual_scoring(db, run.id, raw_news, stage_cache)
                task = create_task(
                    db,
                    TASK_PIPELINE_SCORING,
                    run_id=run.id,
                    input_ref={
                        "stage_cache_path": stage_cache.path,
                        "raw_news_count": len(raw_news),
                        "lean": _lean_input is not None,
                    },
                    input_json=_lean_input if _lean_input is not None else build_pipeline_scoring_input(run.id, raw_news, db=db),
                    dedupe_active=True,
                )
                from app.services.manual_stage_freeze import bind_manual_news
                if _lean_input is None:  # 精简通道不再写冻结哈希收据
                    bind_manual_news(stage_cache, task, run.id)
                message = f"新闻采集完成，等待手动 AI 新闻打分（task#{task.id}）"
                logger.info(f"[A2/8] {message}")
                mark_run_manual_waiting(
                    db, run, task,
                    phase="after_news_collection",
                    message=message,
                    progress=25,
                )
                return {
                    "status": "manual_waiting",
                    "task_id": task.id,
                    "task_type": TASK_PIPELINE_SCORING,
                    "phase": "after_news_collection",
                }
            _pipeline_state.update(current_step="AI分析打分", progress=25)
            logger.info(f"[A2/8] AI 分析资讯打分... ai_cache={ai_cache_path}")
            # B1：使用实例属性，不再写类级状态（避免并发污染）
            analyzer = ClaudeAnalyzer()
            analyzer._disk_cache_path = ai_cache_path
            # market_data / macro_data 在评分阶段未真正使用，传空 dict 即可；
            # 待 Phase B 拿到真实行情后再生成 summary/risks/operations。
            # 规则预筛：去重/噪声/优先级，只把前 N 条送 LLM，其余低分入库（不丢数据）
            from app.services.config_service import get_config as _get_cfg
            from app.services.news_prefilter import prefilter, dropped_as_scored
            try:
                _prefilter_max = int(_get_cfg(db, "news.prefilter_max_items") or 300)
            except (TypeError, ValueError):
                _prefilter_max = 300
            from app.services.news_prefilter import load_company_names, prefilter_limits
            load_company_names(db)
            _llm_news, _dropped_news = prefilter(raw_news, max_items=_prefilter_max,
                                                 hard_cap=prefilter_limits(db)[1])
            logger.info(
                f"[A2/8] 预筛: 原始 {len(raw_news)} 条 -> 送 LLM {len(_llm_news)} 条, 规则低分 {len(_dropped_news)} 条"
            )
            analyzed_news = analyzer.analyze_batch(
                _llm_news, {}, {}, cache_path=ai_cache_path
            ) + dropped_as_scored(_dropped_news)
            stage_cache.set("analyzed_news", analyzed_news)

        # 如果这是 Phase B 失败后的 resume，旧新闻过期会触发重抓/重评，但用户意图
        # 仍是继续完整流水线，不应重新停在 Phase A。
        if phase_a_done_before_news_refresh and not stage_cache.has("phase_a_done"):
            stage_cache.set("phase_a_done", True)

        # This run keeps the scoring policy frozen when it was created.
        from app.services.run_scoring_policy import thresholds_for_run
        _HVT, _MVT = thresholds_for_run(db, run)
        high_value = [n for n in analyzed_news if numeric_score(n) is not None and numeric_score(n) >= _HVT]
        mid_value = [n for n in analyzed_news if numeric_score(n) is not None and _MVT <= numeric_score(n) < _HVT]
        from app.services.scoring_health import build_scoring_health

        scoring_health = build_scoring_health(
            db, run, analyzed_news,
            high_threshold=float(_HVT),
            mid_threshold=float(_MVT),
            raw_news=raw_news,
            previous_health=stage_cache.get("news_scoring_health"),
        )
        stage_cache.set("news_scoring_health", scoring_health)
        record_operational_health("news_scoring", scoring_health, run_id=run.id)
        logger.info(f"  高价值(≥{_HVT}): {len(high_value)} 条 | 中价值(≥{_MVT}): {len(mid_value)} 条")

        # ── Phase A 结束 → 暂停（等用户点"继续 Phase B"再做行情/推荐） ──
        # 二次进入时（比如 /pipeline/resume 救一个失败的 Phase B），phase_a_done 已经在缓存里，
        # 直接放行进 Phase B；只有首次跑完 Phase A 且调用方要求暂停，才落 paused 状态。
        if pause_after_phase_a and not stage_cache.has("phase_a_done"):
            run.status = "paused"
            run.error_msg = json.dumps({
                "__paused__": True,
                "phase": "after_news_scoring",
                "high_value": len(high_value),
                "mid_value":  len(mid_value),
                "total_news": len(analyzed_news),
                    "at": local_now_iso(),
            }, ensure_ascii=False)
            db.commit()
            stage_cache.set("phase_a_done", True)
            _pipeline_state.update(
                running=False,
                current_step=f"新闻分析完成（高价值 {len(high_value)}），等待人工继续",
                progress=50,
                paused_run_id=run.id,
            )
            logger.info("=" * 60)
            logger.info(
                f"Phase A 完成（{len(analyzed_news)} 条新闻 / 高价值 {len(high_value)}）。"
                f"等待 /pipeline/continue 触发 Phase B（行情 + 推荐 + 实盘建议）"
            )
            set_current_run_id(None)
            return {"status": "paused", "phase": "after_news_scoring"}

        # ════════════════════════ Phase B：盘中行情段 ════════════════════════
        # ── Step 2: 采集行情 + 宏观 ──
        if stage_cache.has("market_data") and stage_cache.has("macro_data"):
            market_data = stage_cache.get("market_data")
            macro_data = stage_cache.get("macro_data")
            record_operational_health("macro", macro_data, run_id=run.id)
            record_operational_health("market_data", market_data, run_id=run.id)
            _pipeline_state.update(current_step="采集行情与宏观数据", progress=58)
            logger.info("[B1/8] 缓存命中：复用行情与宏观数据")
            _ensure_indices_persisted(db, market_data, _market_data_date)
        else:
            _pipeline_state.update(current_step="采集行情与宏观数据", progress=55)
            logger.info("[B1/8] 采集行情与宏观数据...")
            _assert_realtime_collection_date(_market_data_date)
            market_data = AkshareCollector().collect()
            macro_data = MacroCollector().collect(target_date=_run_date)
            _assert_realtime_collection_date(_market_data_date)
            _save_indices(db, market_data, target_date=_market_data_date)
            stage_cache.set("market_data", market_data)
            stage_cache.set("macro_data", macro_data)
            record_operational_health("macro", macro_data, run_id=run.id)
            record_operational_health("market_data", market_data, run_id=run.id)
            stage_cache.set("market_data_date", str(_market_data_date))

        # ── Step 3: 全量A股快照 ──
        if stage_cache.has("snapshot"):
            snapshot = stage_cache.get("snapshot")
            _pipeline_state.update(current_step="采集全量A股快照", progress=62)
            logger.info(f"[B2/8] 缓存命中：复用 {len(snapshot)} 只股票的快照")
            _ensure_snapshot_persisted(db, snapshot, _market_data_date)
        else:
            _pipeline_state.update(current_step="采集全量A股快照", progress=60)
            logger.info("[B2/8] 采集全量A股行情快照...")
            _assert_realtime_collection_date(_market_data_date)
            snapshot = StockUniverse().get_market_snapshot(use_cache=True)
            logger.info(f"  行情快照: {len(snapshot)} 只")
            _assert_snapshot_authority(snapshot, _market_data_date)
            _save_snapshots(db, snapshot, target_date=_market_data_date)
            stage_cache.set("market_data_date", str(_market_data_date))
            stage_cache.set("snapshot", snapshot)

        # ── Step 4b: 综合报告（summary / risks / operations，依赖行情） ──
        if (stage_cache.has("summary") and stage_cache.has("risks")
                and stage_cache.has("operations")):
            summary = stage_cache.get("summary")
            risks = stage_cache.get("risks")
            operations = stage_cache.get("operations")
            _pipeline_state.update(current_step="生成综合报告", progress=68)
            logger.info("[B3/8] 缓存命中：复用综合报告（summary/risks/operations）")
        else:
            from app.services.quant_topn import is_quant_mode as _is_quant_mode
            _quant_mode = _is_quant_mode(db)
            if pipeline_ai_mode == "manual" and not _quant_mode:
                from app.services.manual_ai_service import (
                    TASK_PIPELINE_DECISION,
                    build_pipeline_decision_input,
                    create_task,
                    mark_run_manual_waiting,
                )
                task = create_task(
                    db,
                    TASK_PIPELINE_DECISION,
                    run_id=run.id,
                    input_ref={
                        "stage_cache_path": stage_cache.path,
                        "analyzed_news_count": len(analyzed_news),
                        "snapshot_count": len(snapshot or {}),
                    },
                    input_json=build_pipeline_decision_input(db, run.id),
                    dedupe_active=True,
                )
                message = f"行情快照完成，等待手动 AI 综合决策（task#{task.id}）"
                logger.info(f"[B3/8] {message}")
                mark_run_manual_waiting(
                    db, run, task,
                    phase="after_market_snapshot",
                    message=message,
                    progress=65,
                )
                return {
                    "status": "manual_waiting",
                    "task_id": task.id,
                    "task_type": TASK_PIPELINE_DECISION,
                    "phase": "after_market_snapshot",
                }
            from app.services.scoring_terminal import exposure_block_reason
            if exposure_block_reason(db, analyzed_news):
                raise ValueError("Unresolved scoring evidence requires manual research decision; automatic report/exposure upgrades blocked")
            _pipeline_state.update(current_step="生成综合报告", progress=65)
            logger.info("[B3/8] 生成综合报告（summary/risks/operations）...")
            # B1：实例级 cache。三次提取共享同一 analyzer 实例的内存 cache，
            # 不互染其它并发请求。
            if _quant_mode:
                # 量化模式：综合报告用规则生成，不调用 LLM，也不创建人工决策任务
                from app.services.quant_topn import rule_report
                summary, risks, operations = rule_report(analyzed_news)
            else:
                analyzer = ClaudeAnalyzer()
                analyzer._disk_cache_path = ai_cache_path
                summary = analyzer.generate_summary(analyzed_news, market_data)
                risks = analyzer.generate_risks(analyzed_news, market_data)
                operations = analyzer.generate_operation_table(analyzed_news)
            _save_analysis(db, run_id, analyzed_news, summary, risks, operations)
            stage_cache.set("summary", summary)
            stage_cache.set("risks", risks)
            stage_cache.set("operations", operations)

        # ── Step 5: 持仓追踪 + 股票推荐 ──
        # 该阶段会写 tracker JSON（有副作用），所以缓存命中时整段跳过。
        from app.repositories import position_repo
        position_repo.require_tracker_state_ready(db, operation="主流程持仓追踪")
        tracker = PositionTracker()
        _restore_db_positions_into_tracker(db, tracker)
        _restore_db_closed_positions_into_tracker(db, tracker)
        recommender = StockRecommender()

        if stage_cache.has("rec_result") and stage_cache.has("review_result"):
            rec_result = stage_cache.get("rec_result")
            review_result = stage_cache.get("review_result")
            review_input_positions = stage_cache.get("review_input_positions")
            _pipeline_state.update(current_step="持仓追踪与推荐", progress=75)
            logger.info("[B4/8] 缓存命中：复用持仓追踪与推荐结果")
            # 行情价格每次都刷新（不算副作用，只是更新内存中的持仓当前价）
            try:
                tracker.update_prices(snapshot)
            except Exception as e:
                logger.warning(f"  tracker.update_prices 失败（忽略）: {e}")
            if review_input_positions is None:
                review_input_positions = _clone_positions(tracker.get_open_positions())
            today_is_trading = is_trading_day()
            next_td = next_trading_day()
        else:
            _pipeline_state.update(current_step="持仓追踪与推荐", progress=65)
            logger.info("[B4/8] 持仓追踪 + 股票推荐...")

            tracker.update_prices(snapshot)

            # Phase 3 统一短线离场规则（量化模式，模拟盘按收盘价执行并记录原因）
            try:
                from app.services.quant_topn import is_quant_mode as _iqm
                if _iqm(db):
                    from app.services.short_strategy import (apply_exit_rules, load_strategy, price_features,
                                                             recent_negative_codes, should_load_ma_features)
                    _scfg = load_strategy(db)
                    _feat, _xneg = {}, set()
                    _open = tracker.get_open_positions()
                    _asof = _market_data_date or run.run_date
                    if _open and should_load_ma_features(_scfg, _open, allow_parseable_thesis=True):
                        _feat = price_features(db, [p.get("code") for p in _open], _asof, snapshot)
                    if _open and int(_scfg.get("negative_news_veto_days") or 0) > 0:
                        _xneg = recent_negative_codes(db, [(p.get("code"), p.get("name")) for p in _open], _asof, 1,
                                                      _scfg["negative_news_min_score"])
                    if _open and _scfg.get("supply_chain"):
                        try:
                            from app.services.supply_chain import news_links as _scl
                            _scn = {c for c, l in _scl(analyzed_news, min_score=float(_scfg["negative_news_min_score"]))["neg"].items()
                                    if l["weight"] >= float(_scfg.get("supply_chain_min_weight") or 0.5)}
                            _xneg = set(_xneg or ()) | (_scn & {p.get("code") for p in _open})
                        except Exception as e:
                            logger.warning(f"  [供应链] 利空传导失败（忽略）: {e}")
                    # p7 B5（D6 影子日志，仅记录不改离场）：若利空离场窗口与入场否决同为 negative_news_veto_days，
                    # 会额外触发离场的持仓。holdout 结束后据此评估是否统一窗口。
                    try:
                        _wd = int(_scfg.get("negative_news_veto_days") or 0)
                        if _open and _wd > 1:
                            _shadow = recent_negative_codes(db, [(p.get("code"), p.get("name")) for p in _open], _asof, _wd,
                                                            _scfg["negative_news_min_score"]) - set(_xneg or ())
                            if _shadow:
                                logger.warning(f"  [影子离场] 利空窗口={_wd}日时将额外离场（仅记录，未执行）: {sorted(_shadow)}")
                    except Exception as e:
                        logger.warning(f"  [影子离场] 计算失败（忽略）: {e}")
                    from app.services.daily_exit_policy import apply_official_close_review
                    _queued_exits = apply_official_close_review(
                        tracker, snapshot, analyzed_news, cfg=_scfg, features=_feat,
                        extra_negative_codes=_xneg, decision_date=_asof)
                    for _failure in getattr(_queued_exits, 'failures', []):
                        logger.error('[收盘逐票评估失败] %s', _failure)
                    for _x in _queued_exits:
                        logger.info(f"  [收盘离场待执行] {_x['code']} 决策日={_x['decision_date']}：{_x['reason']}；等待交易时段官方开盘价")

            except Exception as e:
                logger.error(f"  每日离场评估失败，拒绝继续记为成功: {e}")
                raise

            # 先计算是否交易日，买卖都要共享这个判断
            today_is_trading = is_trading_day()
            next_td = next_trading_day()

            # 复盘学习闭环：把最近 5 天的复盘反思+关注事件喂给 review/buy 两次 AI
            try:
                from app.services.retrospect_context import build_retrospect_context
                retrospect_ctx = build_retrospect_context(
                    db, days=5, max_records=3, as_of_date=_run_date
                )
                if retrospect_ctx:
                    logger.info(f"  [学习闭环] 注入最近复盘上下文 {len(retrospect_ctx)} 字符")
            except Exception as e:
                logger.warning(f"  [学习闭环] 复盘上下文构造失败（不影响流程）: {e}")
                retrospect_ctx = ""

            open_positions = tracker.get_open_positions()
            review_input_positions = _clone_positions(open_positions)
            # 因子层先本地落库并释放 SQLite，再统一预取候选资金流/财务。
            factor_map = {}
            candidate_codes = []
            factor_error = ""
            ranking_meta = {
                "ranking_mode": "unavailable",
                "remote_complete_count": 0,
                "remote_expected_count": 0,
            }
            enrichment_meta = {
                "money_flow_complete_count": 0,
                "money_flow_missing_count": 0,
                "money_flow_missing_reasons": {},
                "finance_complete_count": 0,
                "finance_missing_count": 0,
                "finance_missing_reasons": {},
            }
            try:
                from app.services.factor_service import (
                    _enrichment_summary,
                    build_enriched_factor_map,
                    ranking_factor_map,
                )
                open_codes = [p.get("code", "") for p in open_positions if p.get("code")]
                watch_codes = [
                    w.get("code", "")
                    for w in tracker.get_watchlist()
                    if w.get("code")
                ]
                forced_codes = list(dict.fromkeys(open_codes + watch_codes))
                candidate_codes = recommender.select_candidate_codes(
                    snapshot,
                    analyzed_news,
                    forced_codes=forced_codes,
                )
                factor_codes = list(dict.fromkeys(open_codes + candidate_codes))
                local_factor_map, factor_map, remote_enrichment_meta = build_enriched_factor_map(
                    factor_codes,
                    snapshot=snapshot,
                    target_date=_market_data_date,
                )
                enrichment_meta.update(remote_enrichment_meta or {})
                ranking_map, ranking_meta = ranking_factor_map(
                    local_factor_map, factor_map, candidate_codes,
                )
                # 因子仅对首轮入围池构建；二次排序限定在同一池中，避免最终 prompt
                # 混入没有因子的另一批股票。远程补源不全时整批用本地因子排序，
                # 避免已补到资金/财务的股票与缺失股票发生不公平混排。
                candidate_snapshot = {
                    code: snapshot[code]
                    for code in candidate_codes
                    if code in snapshot
                }
                candidate_codes = recommender.select_candidate_codes(
                    candidate_snapshot,
                    analyzed_news,
                    factor_map=ranking_map,
                    forced_codes=forced_codes,
                )
                # 诊断口径是最终候选池，不把仅用于持仓分析的额外代码计入覆盖率。
                enrichment_meta.update(_enrichment_summary(
                    factor_map, candidate_codes,
                    build_errors=enrichment_meta.get("factor_build_errors"),
                ))
                logger.info(
                    "  [因子层] 已构建 %s 只股票的结构化因子，排序=%s（远程完整 %s/%s）",
                    len(factor_map), ranking_meta["ranking_mode"],
                    ranking_meta["remote_complete_count"], ranking_meta["remote_expected_count"],
                )
            except Exception as e:
                factor_error = f"{type(e).__name__}: {e}"
                logger.warning(f"  [因子层] 构建失败（降级为无因子，不影响主流程）: {e}")
            candidate_data_health = classify_candidate_data_health({
                "selected_count": len(candidate_codes),
                "industry_covered": sum(
                    1 for code in candidate_codes if (snapshot.get(code) or {}).get("industry")
                ),
                "valuation_covered": sum(
                    1 for code in candidate_codes
                    if float((snapshot.get(code) or {}).get("pe") or 0) != 0
                    and float((snapshot.get(code) or {}).get("pb") or 0) != 0
                ),
                "factor_covered": sum(1 for code in candidate_codes if factor_map.get(code)),
                "factor_full": sum(
                    1 for code in candidate_codes
                    if (factor_map.get(code) or {}).get("data_quality") == "full"
                ),
                **enrichment_meta,
                **ranking_meta,
            }, error=factor_error, full_enrichment_limit=len(candidate_codes))
            stage_cache.set("candidate_data_health", candidate_data_health)
            record_operational_health("candidate_factors", candidate_data_health, run_id=run.id)
            _pipeline_state.update(candidate_data_health=candidate_data_health)
            logger.info(f"  [候选数据覆盖] {candidate_data_health}")
            review_result = {}
            from app.services.llm_guard import paid_llm_enabled as _paid_llm_enabled
            from app.services.quant_topn import is_quant_mode as _is_quant_mode2
            _llm_review_allowed = not (_is_quant_mode2(db) and not _paid_llm_enabled())
            if open_positions and not _llm_review_allowed:
                logger.info("  [持仓评估] 量化模式且付费 LLM 关闭：跳过 AI 持仓评估，由止损/待卖规则监控")
            if open_positions and _llm_review_allowed:
                review_result = recommender.review_positions(
                    review_input_positions, analyzed_news, snapshot,
                    retrospect_context=retrospect_ctx,
                    factor_map=factor_map,
                )

                # ── 卖出建议（高紧迫度）：统一进待卖区，由盘中分钟监控触发执行 ──
                for sell in review_result.get("sell_recommendations", []):
                    if sell.get("urgency") != "high":
                        continue
                    code = sell.get("code", "")
                    pos_id = next(
                        (p["id"] for p in open_positions if p["code"] == code), None
                    )
                    if not pos_id:
                        continue
                    actual_exit = _snapshot_exit_price_or_block(sell, snapshot, code, "卖出")
                    if actual_exit <= 0:
                        continue
                    tracker.add_to_pending_sells(
                        position_id=pos_id,
                        code=code,
                        name=sell.get("name", ""),
                        exit_price=actual_exit,
                        exit_reason=sell.get("exit_reason", "AI推荐止损"),
                        urgency=sell.get("urgency", "high"),
                        is_reduce=False,
                        trigger_condition=sell.get("trigger_condition", ""),
                        execute_on_next_quote=_strict_bool(sell.get("execute_on_next_quote")),
                        exit_reason_category=sell.get("exit_reason_category", ""),
                    )

                # ── 减仓建议：统一进待卖区（is_reduce=True），由盘中分钟监控触发执行 ──
                sell_codes = {
                    str(r.get("code") or "").strip()
                    for r in review_result.get("sell_recommendations", [])
                    if isinstance(r, dict)
                }
                reduce_list = [
                    r for r in review_result.get("reduce_recommendations", [])
                    if isinstance(r, dict) and str(r.get("code") or "").strip() not in sell_codes
                ]
                explicit_reduce_codes = {
                    str(r.get("code") or "").strip() for r in reduce_list
                }
                # hold_reviews 里 action 含"减仓"的也算减仓信号
                for r in review_result.get("hold_reviews", []):
                    code = str(r.get("code") or "").strip() if isinstance(r, dict) else ""
                    if (
                        isinstance(r, dict)
                        and "减仓" in str(r.get("action", ""))
                        and code not in sell_codes
                        and code not in explicit_reduce_codes
                    ):
                        reduce_list.append(r)
                for rec in reduce_list:
                    code = rec.get("code", "")
                    pos_id = next(
                        (p["id"] for p in open_positions if p["code"] == code), None
                    )
                    if not pos_id:
                        continue
                    reduce_to = rec.get("reduce_to") or rec.get("target_size") or ""
                    reason = rec.get("reduce_reason") or rec.get("suggestion") or rec.get("action") or "AI建议减仓"
                    actual_exit = _snapshot_exit_price_or_block(rec, snapshot, code, "减仓")
                    if actual_exit <= 0:
                        continue
                    tracker.add_to_pending_sells(
                        position_id=pos_id,
                        code=code,
                        name=rec.get("name", ""),
                        exit_price=actual_exit,
                        exit_reason=reason,
                        urgency=rec.get("urgency", "medium"),
                        is_reduce=True,
                        reduce_to=reduce_to,
                        trigger_condition=rec.get("trigger_condition", ""),
                        execute_on_next_quote=_strict_bool(rec.get("execute_on_next_quote")),
                        exit_reason_category=rec.get("exit_reason_category", ""),
                    )

            _pipeline_state.update(current_step="生成买入推荐", progress=75)
            from app.services.config_service import get_config as _get_cfg
            if str(_get_cfg(db, "admission.mode") or "").strip().lower() == "quant_topn":
                # 量化 TopN 准入：不调用 LLM 选股，旧的人工研究准入门禁被配置旁路（代码保留）
                from app.services.quant_topn import quant_topn
                _cand_snapshot = {c: snapshot[c] for c in candidate_codes if c in snapshot} or snapshot
                _details = recommender.select_candidate_details(
                    _cand_snapshot, analyzed_news, factor_map=factor_map,
                )
                _existing = [p.get("code") for p in tracker.get_open_positions()] + [
                    w.get("code") for w in tracker.get_watchlist()
                ]
                try:
                    _top_n = int(_get_cfg(db, "admission.top_n") or 5)
                except (TypeError, ValueError):
                    _top_n = 5
                from app.services.short_strategy import load_strategy as _ls
                _st = _ls(db)
                _qcfg = {**_st, "top_n": _top_n, "signal_date": str(_market_data_date or run.run_date or "")}
                _regime = None
                if str(_st.get("regime_filter") or "off").strip().lower() == "slots":
                    try:
                        from app.services.market_regime import compute_regime, regime_slots, regime_text
                        _regime = compute_regime(db, _market_data_date or run.run_date, int(_st["regime_index_ma"]),
                                                 float(_st["regime_breadth_min"]))
                        _slots = regime_slots(_regime, _st)
                        _occ = {str(p.get("code") or "") for p in tracker.get_open_positions()} | {
                            str(w.get("code") or "") for w in tracker.get_watchlist()}
                        _occ.discard("")
                        _avail = max(0, _slots - len(_occ))
                        _qcfg["top_n"] = min(int(_qcfg["top_n"]), _avail)
                        _regime.update(slots=_slots, occupied=len(_occ), available=_avail)
                        logger.info(f"  [大盘环境] {regime_text(_regime)}"
                                    + ("" if _regime.get("breadth") is not None else "（数据缺失，按环境不利处理）"))
                    except Exception as e:
                        logger.warning(f"  [大盘环境] 计算失败，按不利（{_st.get('regime_slots_unfavorable')}仓）处理: {e}")
                        _qcfg["top_n"] = min(int(_qcfg["top_n"]), int(_st.get("regime_slots_unfavorable") or 2))
                try:
                    from app.services.short_strategy import price_features as _pfeat
                    _pf = _pfeat(db, [d.get("code") for d in _details], _market_data_date or run.run_date, snapshot)
                except Exception as e:
                    logger.warning(f"  [量化TopN] 价格特征计算失败（不过滤）: {e}")
                    _pf = {}
                _neg = set()
                try:
                    from app.services.short_strategy import negative_codes_from_news, recent_negative_codes
                    _pairs = [(d.get("code"), (d.get("info") or {}).get("name", "")) for d in _details]
                    _neg = negative_codes_from_news(analyzed_news, [{"code": c, "name": n} for c, n in _pairs],
                                                    _st["negative_news_min_score"])
                    if int(_st.get("negative_news_veto_days") or 0) > 0:
                        _neg |= recent_negative_codes(db, _pairs, _market_data_date or run.run_date,
                                                      int(_st["negative_news_veto_days"]), _st["negative_news_min_score"])
                except Exception as e:
                    logger.warning(f"  [量化TopN] 利空否决计算失败（不否决）: {e}")
                if _st.get("supply_chain"):
                    try:
                        from app.services.supply_chain import augment_candidates
                        _details, _scneg, _scst = augment_candidates(
                            _details, analyzed_news, snapshot, boost=bool(_st.get("supply_chain_boost")),
                            min_weight=float(_st.get("supply_chain_min_weight") or 0.5),
                            min_score=float(_st["negative_news_min_score"]))
                        _neg |= _scneg
                        _pf.update(_pfeat(db, [d.get("code") for d in _details if d.get("code") not in _pf],
                                          _market_data_date or run.run_date, snapshot))
                        logger.info(f"  [供应链] {_scst}")
                    except Exception as e:
                        logger.warning(f"  [供应链] 传导失败（忽略）: {e}")
                rec_result = quant_topn(_details, existing_codes=_existing, config=_qcfg, factor_map=factor_map,
                                        price_features=_pf, negative_codes=_neg)
                logger.info(f"  [量化TopN] {rec_result.get('admission_stats')}")
                try:  # 影子组合对照：只落盘 quant_topn 输入，不影响 live
                    from app.services.shadow_portfolios import capture_live_pool
                    capture_live_pool(market_date=_market_data_date or run.run_date, run_id=run.id, details=_details,
                                      factor_map=factor_map, price_feats=_pf, negative_codes=_neg, regime=_regime,
                                      analyzed_news=analyzed_news, strategy_config=_st, top_n=_qcfg.get("top_n", 5),
                                      recs=rec_result.get("buy_recommendations") if isinstance(rec_result, dict) else None)
                except Exception as e:
                    logger.warning(f"  [影子组合] 候选池落盘跳过: {e}")
                if _regime is not None and isinstance(rec_result, dict):
                    from app.services.market_regime import regime_text as _rt
                    rec_result["market_regime"] = _regime
                    rec_result["market_view"] = _rt(_regime) + "。" + str(rec_result.get("market_view") or "")
            else:
                rec_result = recommender.recommend_buys(
                    analyzed_news=analyzed_news,
                    snapshot=snapshot,
                    positions_summary=tracker.get_summary(),
                    market_data=market_data,
                    retrospect_context=retrospect_ctx,
                    factor_map=factor_map,
                    candidate_codes=candidate_codes,
                )

            # ── 价格回填：AI schema 已不再输出 entry_price/exit_price，
            # 但下游消费方（钉钉模板/前端旧模板/Recommendation 落库）仍按
            # 这两个字段读价格。统一在这里用 snapshot 真实市场价 + tracker 持仓现价
            # 回填到原 dict，让所有消费方都拿到正确数字。
            _backfill_prices_into_rec(rec_result, snapshot)
            _backfill_prices_into_review(review_result, snapshot, tracker)

            if today_is_trading:
                # 第二批：事件驱动 watchlist 自动降级。每个 watching 项有
                # max_active_days，超期未激活的归档到 watchlist_archive。
                # 每天 pipeline 跑一次，幂等。
                try:
                    archived = tracker.archive_stale_watchlist(_run_date_str)
                    sync_archived_tracker_candidates(db, tracker.get_watchlist_archive())
                    if archived:
                        logger.info(f"  [待买区归档] {len(archived)} 只超期未触发，已归档")
                except Exception as e:
                    logger.warning(f"  [待买区归档] 失败（不影响流程）: {e}")
                # 顺势回撤：收盘后按最新 MA 重算买入价；趋势破坏/利空 -> 取消（归档，可逆）
                try:
                    from app.services.short_strategy import refresh_pullback_watchlist
                    _rf = refresh_pullback_watchlist(tracker, db, _market_data_date or run.run_date, snapshot,
                                                     analyzed_news=analyzed_news)
                    if _rf.get("archived"):
                        sync_archived_tracker_candidates(db, _rf["archived"])
                    for _a in _rf.get("archived", []):
                        logger.info(f"  [回撤买单取消] {_a.get('name')}({_a.get('code')}): {_a.get('archive_reason')}")
                    for _u in _rf.get("updated", []):
                        logger.info(f"  [回撤买单重算] {_u['name']}({_u['code']}) 限价{_u['buy_price']} 有效至{_u['valid_until']}")
                except Exception as e:
                    logger.warning(f"  [回撤买单复核] 失败（不影响流程）: {e}")

                logger.info("  [待买/待卖区] 交易日不再由流程直接激活，交给盘中待触发监控执行")

            _apply_candidate_lifecycle_reviews(db, tracker, rec_result, run_id=run.id)

            def _mark_buy_candidate(
                rec: dict,
                status: str,
                *,
                reason: str = "",
                watch_item: dict = None,
                live_candidate=None,
                position_id: str = "",
            ):
                rec["candidate_status"] = status
                if reason:
                    rec["skip_reason"] = reason
                if watch_item:
                    rec["watchlist_item_id"] = watch_item.get("id", "")
                if live_candidate is not None:
                    rec["live_candidate_id"] = getattr(live_candidate, "id", None)
                if position_id:
                    rec["position_id"] = position_id

            for rec in rec_result.get("buy_recommendations", []):
                code = rec.get("code", "")
                if not code:
                    _mark_buy_candidate(rec, "skipped_no_code", reason="缺少股票代码")
                    continue
                snapshot_ref_price = _snap_price(snapshot, code)
                if snapshot_ref_price <= 0:
                    _mark_buy_candidate(
                        rec, "skipped_missing_snapshot",
                        reason="当日行情快照缺失，禁止使用 AI/client entry_price",
                    )
                    continue
                admission_rec = dict(rec)
                admission_rec["ref_price"] = snapshot_ref_price
                rule_issue = candidate_automation_issue(
                    admission_rec, _trigger_rule_from_rec(rec),
                )
                if rule_issue:
                    _mark_buy_candidate(
                        rec,
                        "skipped_invalid_trigger_rule",
                        reason=rule_issue,
                    )
                    logger.warning("  [买入候选] %s(%s) 未入池: %s", rec.get("name"), code, rule_issue)
                    continue
                is_add = _strict_bool(rec.get("is_add_position", False))
                if is_add:
                    existing = next((p for p in tracker.get_open_positions() if p["code"] == code), None)
                    if not existing:
                        # 没有原持仓就当新建仓走下面流程
                        pass
                    else:
                        # 加仓建议也不再交易日立即执行；统一进入待触发池。
                        ref_price = snapshot_ref_price
                        if today_is_trading:
                            logger.info(
                                f"  [加仓候选] {rec.get('name', code)}({code}) 进入待触发池，"
                                "不在流程中立即加仓"
                            )
                        watch_item = tracker.add_to_watchlist(
                            code=code, name=rec.get("name", code),
                            ref_price=ref_price,
                            reason=rec.get("reason", "AI建议加仓"),
                            target_price=rec.get("target_price", 0) or existing.get("target_price", 0),
                            stop_loss=rec.get("stop_loss", 0) or existing.get("stop_loss", 0),
                            position_size=rec.get("position_size", ""),
                            holding_type=rec.get("holding_type", existing.get("holding_type", "")),
                            news_title=rec.get("related_news", ""),
                            recommend_date=_run_date_str,
                            catalyst=rec.get("catalyst", ""),
                            is_add_position=True,
                            target_position_id=existing["id"],
                            trigger_condition=_trigger_condition_from_rec(rec),
                            invalidate_condition=rec.get("invalidate_condition", ""),
                            catalyst_eta_days=rec.get("catalyst_eta_days", 0) or 0,
                            max_active_days=rec.get("max_active_days", 21) or 21,
                            candidate_valid_days=rec.get("candidate_valid_days", 0) or 0,
                            holding_plan=rec,
                            run_id=run.id,
                            trigger_rule=_trigger_rule_from_rec(rec),
                            lifecycle_status=_candidate_lifecycle_from_rec(rec)[0],
                            lifecycle_reason=_candidate_lifecycle_from_rec(rec)[1],
                            evidence_level=_evidence_level_from_rec(rec),
                            strategy_version=tracker_position_strategy_version(run.strategy_version or ""),
                        )
                        if watch_item:
                            live_candidate = upsert_live_trigger_candidate(db, watch_item, run_id=run.id)
                            _mark_buy_candidate(
                                rec, "accepted",
                                watch_item=watch_item,
                                live_candidate=live_candidate,
                            )
                        else:
                            _mark_buy_candidate(
                                rec, "skipped_duplicate_watchlist",
                                reason="同一持仓已有加仓待触发候选",
                            )
                        continue

                in_open = any(p["code"] == code for p in tracker.get_open_positions())
                # 新建仓的去重不算加仓待买项
                existing_watch = next(
                    (
                        w for w in tracker.get_watchlist()
                        if (not _strict_bool(w.get("is_add_position"))) and w["code"] == code
                    ),
                    None,
                )
                in_watchlist = existing_watch is not None
                if in_open:
                    _mark_buy_candidate(rec, "skipped_existing_position", reason="标的已在持仓中")
                    continue
                if in_watchlist:
                    _mark_buy_candidate(
                        rec, "skipped_duplicate_watchlist",
                        reason="标的已在待触发池中",
                        watch_item=existing_watch,
                    )
                    continue

                # 价格取值策略（AI schema 已去掉 entry_price，全部用市场快照价）：
                #   交易日：用 snapshot 真实当日价。无快照则跳过——不允许 AI 价兜底。
                #   非交易日：用 snapshot 最新价；缺则跳过（无市场价不能下单）。
                snap_price = snapshot.get(code, {}).get("price", 0) or 0
                if not snap_price:
                    logger.warning(f"  [买入] {code} 当日行情快照缺失，跳过以防 entry_price 失真")
                    _mark_buy_candidate(rec, "skipped_missing_snapshot", reason="当日行情快照缺失")
                    continue
                ref_price = snap_price

                # 盘中触发改造：无论交易日/非交易日，tracker buy 都先进入待触发池。
                # 只有后续 trigger_monitor 明确判定突破/回踩/放量等条件满足时，才转持仓。
                if today_is_trading:
                    logger.info(
                        f"  [买入候选] {rec.get('name', code)}({code}) 进入待触发池，"
                        "不在早盘流程中立即开仓"
                    )
                watch_item = tracker.add_to_watchlist(
                    code=code, name=rec.get("name", code), ref_price=ref_price,
                    reason=rec.get("reason", ""),
                    target_price=rec.get("target_price", ref_price * 1.2),
                    stop_loss=rec.get("stop_loss", ref_price * 0.92),
                    position_size=rec.get("position_size", "轻仓5%"),
                    holding_type=rec.get("holding_type", "中线3-6月"),
                    news_title=rec.get("related_news", ""),
                    recommend_date=_run_date_str,
                    catalyst=rec.get("catalyst", ""),
                    # 第二批：事件驱动语义
                    trigger_condition=_trigger_condition_from_rec(rec),
                    invalidate_condition=rec.get("invalidate_condition", ""),
                    catalyst_eta_days=rec.get("catalyst_eta_days", 0) or 0,
                    max_active_days=rec.get("max_active_days", 21) or 21,
                    candidate_valid_days=rec.get("candidate_valid_days", 0) or 0,
                    holding_plan=rec,
                    run_id=run.id,
                    trigger_rule=_trigger_rule_from_rec(rec),
                    lifecycle_status=_candidate_lifecycle_from_rec(rec)[0],
                    lifecycle_reason=_candidate_lifecycle_from_rec(rec)[1],
                    evidence_level=_evidence_level_from_rec(rec),
                    strategy_version=tracker_position_strategy_version(run.strategy_version or ""),
                )
                if watch_item and rec.get("entry_mode") == "pullback_ma":
                    # 待买池显式展示：回撤限价、有效期、止损、离场规则
                    watch_item = tracker.update_watchlist_item(
                        watch_item.get("id", ""), buy_price=rec.get("buy_price"), valid_until=rec.get("valid_until"),
                        exit_plan=rec.get("exit_plan"), entry_mode="pullback_ma", entry_trigger_type="pullback",
                        hard_stop_loss=rec.get("hard_stop_loss") or rec.get("stop_loss"),
                        intraday_hard_stop_pct=rec.get("intraday_hard_stop_pct") or 0,
                    ) or watch_item
                if watch_item:
                    live_candidate = upsert_live_trigger_candidate(db, watch_item, run_id=run.id)
                    _mark_buy_candidate(
                        rec, "accepted",
                        watch_item=watch_item,
                        live_candidate=live_candidate,
                    )
                else:
                    _mark_buy_candidate(rec, "skipped_duplicate_watchlist", reason="待触发池已存在该标的")

            # 复盘闭环：买入推荐先标记 accepted/skipped，再落库 outcome。
            # 这样 outcome 只对真正进入待触发池的候选保持 pending；被去重/缺价跳过的推荐不参与交易盈亏。
            _save_recommendations(
                db, run_id, rec_result, review_result,
                rec_date=run.run_date or local_today(),
                snapshot=snapshot,
                sector_lookup=lambda code, name: _lookup_sector(db, code, name),
            )

            _sync_positions_to_db(db, tracker, review_result=review_result, sync_date=_run_date)
            stage_cache.set("rec_result", rec_result)
            stage_cache.set("review_result", review_result)
            stage_cache.set("review_input_positions", review_input_positions)

        current_open_positions = tracker.get_open_positions()
        tracking_positions, new_tracking_positions = _build_tracking_context(
            review_input_positions,
            current_open_positions,
        )

        # PDF 模块已停用：保留分析、实盘建议、钉钉推送等下游流程不变。
        output_path = None
        logger.info("[B5/7] PDF 模块已停用，跳过报告文件生成")

        # 先标记完成：让后续 Step 7（实盘建议）能在"高价值新闻"查询里
        # 命中本次 run（generate_live_advice 过滤 status==completed 的 run）
        run.status = "completed"
        run.completed_at = local_now()
        run.total_news = len(analyzed_news)
        run.high_value_count = len(high_value)
        run.mid_value_count = len(mid_value)
        run.pdf_path = output_path
        run.error_msg = None
        db.commit()

        # ── Step 7: 实盘运营 AI 建议（账户存在才生成；失败不影响流程完成）──
        _pipeline_state.update(current_step="生成实盘 AI 建议", progress=92)
        live_advice = None
        try:
            if _live_advice_llm_skip_reason(db, "") == "trading.mode=paper":
                logger.info("[B6/7] 模拟盘模式：跳过实盘 AI 建议（不建任务、不调 LLM）")
            elif live_advice_mode == "manual":
                from app.services.manual_ai_service import (
                    TASK_LIVE_ADVICE,
                    build_manual_state_audit,
                    create_task,
                    get_manual_workflow_guardrails,
                    get_task_schema,
                    mark_run_manual_waiting,
                )
                from app.api.live_trading import ACCOUNT_ID, _account_payload, _build_advice_prompt
                from app.models.live_trading import LiveAccount
                acc = db.query(LiveAccount).filter(LiveAccount.id == ACCOUNT_ID).first()
                if acc:
                    payload = _account_payload(db, acc)
                    prompt, ctx = _build_advice_prompt(db, acc, payload, run_id=run.id)
                    task = create_task(
                        db,
                        TASK_LIVE_ADVICE,
                        run_id=run.id,
                        input_ref={"source": "pipeline", "run_id": run.id},
                        input_json={
                            "source": "pipeline",
                            "run_id": run.id,
                            "prompt": prompt,
                            "context": ctx,
                            "account_payload": payload,
                            "workflow_guardrails": get_manual_workflow_guardrails(TASK_LIVE_ADVICE),
                            "state_audit": build_manual_state_audit(
                                db,
                                run.id,
                                task_type=TASK_LIVE_ADVICE,
                            ),
                            "output_schema": get_task_schema(TASK_LIVE_ADVICE),
                        },
                        dedupe_active=True,
                    )
                    logger.info(f"[B6/7] 实盘建议为 manual 模式，已创建 task#{task.id}")
                    # API 主流程 + 手动实盘建议时，不能提前清缓存或推送日报。
                    # 等 task 应用后由 finalize_manual_pipeline_after_live_advice 统一发完整日报。
                    run.completed_at = None
                    mark_run_manual_waiting(
                        db,
                        run,
                        task,
                        phase="after_pipeline_decision",
                        message=f"等待手动 AI 实盘建议（task#{task.id}）",
                        progress=95,
                    )
                    return {
                        "status": "manual_waiting",
                        "task_id": task.id,
                        "task_type": TASK_LIVE_ADVICE,
                        "phase": "after_pipeline_decision",
                    }
                else:
                    logger.info("[B6/7] 实盘账户未初始化，跳过 AI 建议")
            elif _live_advice_llm_skip_reason(db, pipeline_ai_mode):
                logger.info(f"[B6/7] 跳过实盘 AI 建议（不发起 LLM 请求）：{_live_advice_llm_skip_reason(db, pipeline_ai_mode)}")
            else:
                from app.api.live_trading import generate_live_advice
                live_advice = generate_live_advice(db, source="pipeline", run_id=run.id)
                if live_advice:
                    logger.info(f"[B6/7] 实盘 AI 建议已生成 (id={live_advice['id']}, "
                                f"continuity={live_advice['continuity']}, "
                                f"actions={len(live_advice['actions'])})")
                else:
                    logger.info("[B6/7] 实盘账户未初始化，跳过 AI 建议")
        except Exception as e:
            logger.warning(f"  实盘 AI 建议生成失败（不影响流程）: {e}")

        # ── Step 8: 钉钉推送（含实盘建议；失败不影响流程完成）──
        _pipeline_state.update(current_step="钉钉推送", progress=97)
        try:
            notifier = DingTalkNotifier()
            if notifier.has_targets:
                logger.info("[B7/7] 推送钉钉通知...")
                notifier.send_daily_report(
                    rec_result=rec_result,
                    open_positions=tracking_positions,
                    review_result=review_result, operations=operations,
                    tracker_stats=tracker.get_stats(),
                    watchlist=tracker.get_watchlist(),
                    is_trading_day=today_is_trading,
                    next_trading_day=str(next_td),
                    report_date=_run_date_str,
                    live_advice=live_advice,
                    new_positions_count=len(new_tracking_positions),
                )
            else:
                logger.info("[B7/7] 未配置 DINGTALK_WEBHOOK，跳过推送")
        except Exception as e:
            logger.warning(f"  钉钉推送失败: {e}")

        # ── 推荐结果回填（复盘闭环）──
        # 把今天能算的 outcome 都填一遍：今天产出的推荐还没出 1d，但可以
        # 顺便把过去几天的 pnl_3d/5d/10d 填完。失败不影响流程。
        try:
            from app.services import outcome_backfill
            stats = outcome_backfill.run_for_today(db)
            logger.info(
                f"  [outcome 回填] 扫描 {stats['scanned']} / 更新 {stats['updated']} / "
                f"近 30 天已完成 {stats['fully_done']}"
            )
        except Exception as e:
            logger.warning(f"  [outcome 回填] 失败（不影响流程）: {e}")
        try:
            from app.services import post_exit_review
            stats = post_exit_review.run_for_today(db)
            logger.info(
                f"  [卖后复盘] 扫描 {stats['scanned']} / 更新 {stats['updated']} / "
                f"10d完成 {stats['done_10d']}"
            )
        except Exception as e:
            logger.warning(f"  [卖后复盘] 失败（不影响流程）: {e}")

        # ── Phase C：收盘后自动创建手动复盘任务（幂等；空池/缺数不阻断）──
        try:
            from app.services.manual_ai_service import ensure_post_close_phase_c_task
            _review_date = market_snapshot_date_for_run(run) or run.run_date or local_today()
            phase_c_ensure = ensure_post_close_phase_c_task(
                db,
                review_date=_review_date,
                run_id=run.id,
                run_date=run.run_date or local_today(),
                reason="post_close_phase_b",
            )
            logger.info(f"  [phase-c] ensure {phase_c_ensure}")
        except Exception as e:
            logger.warning(f"  [phase-c] ensure 失败（不影响流程）: {e}")

        # 成功完成 → 清除本次 run 的所有缓存（阶段缓存 + AI 批次缓存）。
        # 注意：manual live advice 分支会在上面提前 return，缓存需留给最终收尾推送。
        try:
            stage_cache.clear()
        except Exception as e:
            logger.warning(f"清除阶段缓存失败: {e}")
        try:
            ClaudeAnalyzer.clear_cache(ai_cache_path)
        except Exception:
            pass

        _record_completed_trigger_execution_audit(db, run)

        _pipeline_state.update(
            running=False, current_step="完成", progress=100,
            interrupted_run_id=None,
        )
        logger.info("=" * 60)
        logger.info("流程完成")
        set_current_run_id(None)

        return {"status": "completed", "pdf_path": None}

    except AIAnalysisInterrupted as e:
        # AI 多次重试失败 → 保留缓存，标记为 interrupted，允许后续续跑
        logger.error(f"Pipeline 在 AI 阶段中断: {e}")
        meta = {
            "__interrupted__": True,
            "cache_path": e.cache_path,
            "stage":      e.stage,
            "done":       e.done,
            "total":      e.total,
            "reason":     e.reason,
            "at":         local_now_iso(),
        }
        run.status       = "interrupted"
        run.error_msg    = json.dumps(meta, ensure_ascii=False)
        run.completed_at = local_now()
        db.commit()
        _pipeline_state.update(
            running=False,
            current_step=f"已中断（{e.stage} {e.done}/{e.total}）",
            progress=0,
            interrupted_run_id=run_id,
        )
        set_current_run_id(None)
        # 不再 raise，让线程优雅退出——中断是预期路径
        return {"status": "interrupted", "meta": meta}

    except Exception as e:
        logger.error(f"Pipeline 执行失败: {e}", exc_info=True)
        run.status = "failed"
        run.error_msg = str(e)
        run.completed_at = local_now()
        db.commit()
        _pipeline_state.update(running=False, current_step="失败", progress=0)
        set_current_run_id(None)
        raise


def apply_manual_pipeline_decision(
    db: Session,
    run_id: int,
    payload: dict,
    *,
    decision_task_id: int,
    push_dingtalk: bool = True,
) -> dict:
    """应用手动 pipeline 决策输出。

    该函数只服务 manual 模式：Phase A/B 的采集、评分、行情快照已经在
    StageCache 中，人工提交 summary/risks/operations/review/rec 后，仍由
    服务端执行价格回填、待触发池、持仓同步、outcome 和钉钉推送。
    """
    from app.services.historical_research_contract import reject_historical_execution_payload
    reject_historical_execution_payload(payload)
    init_legacy_path()
    from utils.trading_calendar import is_trading_day, next_trading_day
    from tracker.position_tracker import PositionTracker
    from notifier.dingtalk import DingTalkNotifier
    from app.services.config_service import get_notification_config_dict
    from app.repositories import position_repo

    position_repo.require_tracker_state_ready(db, operation="应用手动综合决策")

    run = db.get(AnalysisRun, run_id)
    if not run:
        raise ValueError("关联 run 不存在")

    stage_cache = StageCache(_stage_cache_path(run_id))
    analyzed_news = stage_cache.get("analyzed_news", [])
    market_data = stage_cache.get("market_data", {})
    snapshot = stage_cache.get("snapshot", {})

    today_is_trading = is_trading_day()
    next_td = next_trading_day()
    run_date = run.run_date or local_today()
    run_date_str = run_date.strftime("%Y-%m-%d")
    market_data_date = (
        _parse_date(stage_cache.get("market_data_date"))
        or market_snapshot_date_for_run(run)
        or latest_trading_day_on_or_before(run_date)
    )
    _set_run_market_snapshot_date(run, market_data_date)
    if not analyzed_news:
        analyzed_news, _, _, _ = _analysis_from_db(db, run_id)
        if analyzed_news:
            logger.warning(f"[manual-ai] stage_cache 缺少 analyzed_news，已从 DB 恢复 {len(analyzed_news)} 条")
    if not snapshot:
        snapshot = _snapshot_from_db(db, market_data_date)
        if snapshot:
            logger.warning(f"[manual-ai] stage_cache 缺少 snapshot，已从 DB 恢复 {len(snapshot)} 条")
    if not analyzed_news:
        raise ValueError("缺少 analyzed_news，请先完成手动新闻评分")
    from app.services.scoring_terminal import reject_exposure_upgrade
    reject_exposure_upgrade(db, payload, analyzed_news)
    if not snapshot:
        raise ValueError("缺少 snapshot，请先让流程跑到行情快照阶段")
    _ensure_indices_persisted(db, market_data, market_data_date)
    _ensure_snapshot_persisted(db, snapshot, market_data_date)

    summary = payload.get("summary") or []
    risks = payload.get("risks") or []
    operations = payload.get("operations") or []
    review_result = payload.get("review_result") or {}
    rec_result = payload.get("rec_result") or {}
    if not isinstance(review_result, dict):
        raise ValueError("review_result 必须是 object")
    if not isinstance(rec_result, dict):
        raise ValueError("rec_result 必须是 object")

    tracker = PositionTracker()
    _restore_db_positions_into_tracker(db, tracker)
    _restore_db_closed_positions_into_tracker(db, tracker)
    try:
        tracker.update_prices(snapshot)
    except Exception as e:
        logger.warning(f"[manual-ai] tracker.update_prices 失败（忽略）: {e}")
    open_positions = tracker.get_open_positions()
    review_input_positions = _clone_positions(open_positions)

    def _market_price(code: str) -> float:
        return _snap_price(snapshot, code)

    # 手动 review_result 仍按持仓口径落入待卖区，不让人工 JSON 绕过盘中触发规则。
    for sell in review_result.get("sell_recommendations", []) or []:
        if not isinstance(sell, dict) or sell.get("urgency") != "high":
            continue
        code = sell.get("code", "")
        pos_id = next((p.get("id") for p in open_positions if p.get("code") == code), None)
        if not pos_id:
            continue
        actual_exit = _snapshot_exit_price_or_block(sell, snapshot, code, "手动卖出")
        if actual_exit <= 0:
            continue
        tracker.add_to_pending_sells(
            position_id=pos_id,
            code=code,
            name=sell.get("name", ""),
            exit_price=actual_exit,
            exit_reason=sell.get("exit_reason", "手动AI推荐止损"),
            urgency=sell.get("urgency", "high"),
            is_reduce=False,
            trigger_condition=sell.get("trigger_condition", ""),
            execute_on_next_quote=_strict_bool(sell.get("execute_on_next_quote")),
            exit_reason_category=sell.get("exit_reason_category", ""),
        )

    sell_codes = {
        str(r.get("code") or "").strip()
        for r in review_result.get("sell_recommendations", []) or []
        if isinstance(r, dict)
    }
    reduce_list = [
        r for r in review_result.get("reduce_recommendations", []) or []
        if isinstance(r, dict) and str(r.get("code") or "").strip() not in sell_codes
    ]
    explicit_reduce_codes = {str(r.get("code") or "").strip() for r in reduce_list}
    for r in review_result.get("hold_reviews", []) or []:
        code = str(r.get("code") or "").strip() if isinstance(r, dict) else ""
        if (
            isinstance(r, dict)
            and "减仓" in str(r.get("action", ""))
            and code not in sell_codes
            and code not in explicit_reduce_codes
        ):
            reduce_list.append(r)
    for rec in reduce_list:
        if not isinstance(rec, dict):
            continue
        code = rec.get("code", "")
        pos_id = next((p.get("id") for p in open_positions if p.get("code") == code), None)
        if not pos_id:
            continue
        reduce_to = rec.get("reduce_to") or rec.get("target_size") or ""
        reason = rec.get("reduce_reason") or rec.get("suggestion") or rec.get("action") or "手动AI建议减仓"
        actual_exit = _snapshot_exit_price_or_block(rec, snapshot, code, "手动减仓")
        if actual_exit <= 0:
            continue
        tracker.add_to_pending_sells(
            position_id=pos_id,
            code=code,
            name=rec.get("name", ""),
            exit_price=actual_exit,
            exit_reason=reason,
            urgency=rec.get("urgency", "medium"),
            is_reduce=True,
            reduce_to=reduce_to,
            trigger_condition=rec.get("trigger_condition", ""),
            execute_on_next_quote=_strict_bool(rec.get("execute_on_next_quote")),
            exit_reason_category=rec.get("exit_reason_category", ""),
        )

    _backfill_prices_into_rec(rec_result, snapshot)
    _backfill_prices_into_review(review_result, snapshot, tracker)

    if today_is_trading:
        try:
            archived = tracker.archive_stale_watchlist(run_date_str)
            sync_archived_tracker_candidates(db, tracker.get_watchlist_archive())
            if archived:
                logger.info(f"[manual-ai] 待买区归档 {len(archived)} 只")
        except Exception as e:
            logger.warning(f"[manual-ai] 待买区归档失败（忽略）: {e}")
        logger.info("[manual-ai] 待卖区交给盘中待触发监控执行")

    _apply_candidate_lifecycle_reviews(db, tracker, rec_result, run_id=run.id)

    def _mark_buy_candidate(
        rec: dict,
        status: str,
        *,
        reason: str = "",
        watch_item: dict = None,
        live_candidate=None,
        position_id: str = "",
    ):
        rec["candidate_status"] = status
        if reason:
            rec["skip_reason"] = reason
        if watch_item:
            rec["watchlist_item_id"] = watch_item.get("id", "")
        if live_candidate is not None:
            rec["live_candidate_id"] = getattr(live_candidate, "id", None)
        if position_id:
            rec["position_id"] = position_id

    for rec in rec_result.get("buy_recommendations", []) or []:
        if not isinstance(rec, dict):
            continue
        code = rec.get("code", "")
        if not code:
            _mark_buy_candidate(rec, "skipped_no_code", reason="缺少股票代码")
            continue
        snapshot_ref_price = _market_price(code)
        if snapshot_ref_price <= 0:
            _mark_buy_candidate(
                rec, "skipped_missing_snapshot",
                reason="当日行情快照缺失，禁止使用 AI/client entry_price",
            )
            continue
        admission_rec = dict(rec)
        admission_rec["ref_price"] = snapshot_ref_price
        rule_issue = candidate_automation_issue(admission_rec, _trigger_rule_from_rec(rec))
        if rule_issue:
            _mark_buy_candidate(
                rec,
                "skipped_invalid_trigger_rule",
                reason=rule_issue,
            )
            logger.warning("[manual-ai] 买入候选 %s(%s) 未入池: %s", rec.get("name"), code, rule_issue)
            continue

        is_add = _strict_bool(rec.get("is_add_position"))
        if is_add:
            existing = next((p for p in tracker.get_open_positions() if p.get("code") == code), None)
            if existing:
                existing_add_watch = next(
                    (
                        w for w in tracker.get_watchlist()
                        if _strict_bool(w.get("is_add_position"))
                        and w.get("target_position_id") == existing.get("id")
                        and int(w.get("run_id") or 0) == run.id
                    ),
                    None,
                )
                if existing_add_watch:
                    live_candidate = upsert_live_trigger_candidate(db, existing_add_watch, run_id=run.id)
                    _mark_buy_candidate(
                        rec, "accepted", watch_item=existing_add_watch, live_candidate=live_candidate,
                    )
                    continue
                ref_price = snapshot_ref_price
                watch_item = tracker.add_to_watchlist(
                    code=code,
                    name=rec.get("name", code),
                    ref_price=ref_price,
                    reason=rec.get("reason", "手动AI建议加仓"),
                    target_price=rec.get("target_price", 0) or existing.get("target_price", 0),
                    stop_loss=rec.get("stop_loss", 0) or existing.get("stop_loss", 0),
                    position_size=rec.get("position_size", ""),
                    holding_type=rec.get("holding_type", existing.get("holding_type", "")),
                    news_title=rec.get("related_news", ""),
                    recommend_date=run_date_str,
                    catalyst=rec.get("catalyst", ""),
                    is_add_position=True,
                    target_position_id=existing.get("id"),
                    trigger_condition=_trigger_condition_from_rec(rec),
                    invalidate_condition=rec.get("invalidate_condition", ""),
                    catalyst_eta_days=rec.get("catalyst_eta_days", 0) or 0,
                    max_active_days=rec.get("max_active_days", 21) or 21,
                    candidate_valid_days=rec.get("candidate_valid_days", 0) or 0,
                    holding_plan=rec,
                    run_id=run.id,
                    trigger_rule=_trigger_rule_from_rec(rec),
                    lifecycle_status=_candidate_lifecycle_from_rec(rec)[0],
                    lifecycle_reason=_candidate_lifecycle_from_rec(rec)[1],
                    evidence_level=_evidence_level_from_rec(rec),
                    strategy_version=tracker_position_strategy_version(run.strategy_version or ""),
                )
                if watch_item:
                    live_candidate = upsert_live_trigger_candidate(db, watch_item, run_id=run.id)
                    _mark_buy_candidate(rec, "accepted", watch_item=watch_item, live_candidate=live_candidate)
                else:
                    _mark_buy_candidate(rec, "skipped_duplicate_watchlist", reason="同一持仓已有加仓待触发候选")
                continue

        if any(p.get("code") == code for p in tracker.get_open_positions()):
            _mark_buy_candidate(rec, "skipped_existing_position", reason="标的已在持仓中")
            continue
        existing_watch = next(
            (
                w for w in tracker.get_watchlist()
                if (not _strict_bool(w.get("is_add_position"))) and w.get("code") == code
            ),
            None,
        )
        if existing_watch:
            if int(existing_watch.get("run_id") or 0) == run.id:
                live_candidate = upsert_live_trigger_candidate(db, existing_watch, run_id=run.id)
                _mark_buy_candidate(
                    rec, "accepted", watch_item=existing_watch, live_candidate=live_candidate,
                )
                continue
            _mark_buy_candidate(
                rec,
                "skipped_duplicate_watchlist",
                reason="标的已在待触发池中",
                watch_item=existing_watch,
            )
            continue

        snap_price = snapshot_ref_price
        if snap_price <= 0:
            logger.warning(f"[manual-ai] 买入候选 {code} 缺少 snapshot 现价，跳过")
            _mark_buy_candidate(rec, "skipped_missing_snapshot", reason="当日行情快照缺失")
            continue

        watch_item = tracker.add_to_watchlist(
            code=code,
            name=rec.get("name", code),
            ref_price=snap_price,
            reason=rec.get("reason", ""),
            target_price=rec.get("target_price", snap_price * 1.2),
            stop_loss=rec.get("stop_loss", snap_price * 0.92),
            position_size=rec.get("position_size", "轻仓5%"),
            holding_type=rec.get("holding_type", "中线3-6月"),
            news_title=rec.get("related_news", ""),
            recommend_date=run_date_str,
            catalyst=rec.get("catalyst", ""),
            trigger_condition=_trigger_condition_from_rec(rec),
            invalidate_condition=rec.get("invalidate_condition", ""),
            catalyst_eta_days=rec.get("catalyst_eta_days", 0) or 0,
            max_active_days=rec.get("max_active_days", 21) or 21,
            candidate_valid_days=rec.get("candidate_valid_days", 0) or 0,
            holding_plan=rec,
            run_id=run.id,
            trigger_rule=_trigger_rule_from_rec(rec),
            lifecycle_status=_candidate_lifecycle_from_rec(rec)[0],
            lifecycle_reason=_candidate_lifecycle_from_rec(rec)[1],
            evidence_level=_evidence_level_from_rec(rec),
            strategy_version=tracker_position_strategy_version(run.strategy_version or ""),
        )
        if watch_item:
            live_candidate = upsert_live_trigger_candidate(db, watch_item, run_id=run.id)
            _mark_buy_candidate(rec, "accepted", watch_item=watch_item, live_candidate=live_candidate)
        else:
            _mark_buy_candidate(rec, "skipped_duplicate_watchlist", reason="待触发池已存在该标的")

    # Only this decision task's candidates that entered the tracker pool may
    # reuse the frozen factor snapshot in the following live-advice stage.
    accepted_candidate_codes = sorted({
        str(rec.get("code") or "").strip()
        for rec in rec_result.get("buy_recommendations", []) or []
        if isinstance(rec, dict)
        and rec.get("candidate_status") == "accepted"
        and str(rec.get("code") or "").strip()
    })

    # 手动任务可能因钉钉/后续步骤失败后重试。应用前先清同 run 的分析产物，
    # 避免 AnalyzedNews/AISummary/Recommendation/Outcome 重复落库。
    try:
        from app.models.recommendation_outcome import RecommendationOutcome
        db.query(AnalyzedNews).filter(AnalyzedNews.run_id == run_id).delete(synchronize_session=False)
        db.query(AISummary).filter(AISummary.run_id == run_id).delete(synchronize_session=False)
        db.query(Recommendation).filter(Recommendation.run_id == run_id).delete(synchronize_session=False)
        db.query(RecommendationOutcome).filter(RecommendationOutcome.run_id == run_id).delete(synchronize_session=False)
        db.commit()
    except Exception as e:
        db.rollback()
        raise ValueError(f"清理旧手动分析产物失败: {e}")

    _save_analysis(db, run_id, analyzed_news, summary, risks, operations)
    _save_recommendations(
        db, run_id, rec_result, review_result,
        rec_date=run.run_date or local_today(),
        snapshot=snapshot,
        sector_lookup=lambda code, name: _lookup_sector(db, code, name),
        model_name_override=MANUAL_OUTCOME_MODEL_NAME,
    )
    _sync_positions_to_db(db, tracker, review_result=review_result, sync_date=run_date)

    stage_cache.set("summary", summary)
    stage_cache.set("risks", risks)
    stage_cache.set("operations", operations)
    stage_cache.set("rec_result", rec_result)
    stage_cache.set("review_result", review_result)
    stage_cache.set("review_input_positions", review_input_positions)

    from app.services.run_scoring_policy import thresholds_for_run
    high_th, mid_th = thresholds_for_run(db, run)
    high_value = [n for n in analyzed_news if numeric_score(n) is not None and numeric_score(n) >= high_th]
    mid_value = [n for n in analyzed_news if numeric_score(n) is not None and mid_th <= numeric_score(n) < high_th]

    tracking_positions, new_tracking_positions = _build_tracking_context(
        review_input_positions,
        tracker.get_open_positions(),
    )

    from app.services.manual_ai_service import get_ai_mode
    _skip_live = _live_advice_llm_skip_reason(db, "")
    manual_live_advice = get_ai_mode(db, "live_advice") == "manual" and _skip_live != "trading.mode=paper"
    run.status = "manual_waiting" if manual_live_advice else "completed"
    run.total_news = len(analyzed_news)
    run.high_value_count = len(high_value)
    run.mid_value_count = len(mid_value)
    run.pdf_path = None
    _set_run_market_snapshot_date(run, market_data_date)
    run.error_msg = None
    db.commit()

    live_advice = None
    if manual_live_advice:
        from app.services.manual_ai_service import (
            TASK_LIVE_ADVICE,
            build_manual_state_audit,
            create_task,
            get_manual_workflow_guardrails,
            get_task_schema,
            mark_run_manual_waiting,
        )
        from app.api.live_trading import ACCOUNT_ID, _account_payload, _build_advice_prompt
        from app.models.live_trading import LiveAccount

        acc = db.query(LiveAccount).filter(LiveAccount.id == ACCOUNT_ID).first()
        if not acc:
            raise ValueError("实盘建议为 manual 模式，但实盘账户尚未初始化")
        account_payload = _account_payload(db, acc)
        prompt, ctx = _build_advice_prompt(
            db,
            acc,
            account_payload,
            run_id=run.id,
            decision_task_id=decision_task_id,
            accepted_candidate_codes=accepted_candidate_codes,
        )
        task = create_task(
            db,
            TASK_LIVE_ADVICE,
            run_id=run.id,
            input_ref={
                "source": "pipeline",
                "run_id": run.id,
                "decision_task_id": decision_task_id,
                "accepted_candidate_codes": accepted_candidate_codes,
            },
            input_json={
                "source": "pipeline",
                "run_id": run.id,
                "prompt": prompt,
                "context": ctx,
                "account_payload": account_payload,
                "workflow_guardrails": get_manual_workflow_guardrails(TASK_LIVE_ADVICE),
                "state_audit": build_manual_state_audit(db, run.id, task_type=TASK_LIVE_ADVICE),
                "output_schema": get_task_schema(TASK_LIVE_ADVICE),
            },
            dedupe_active=True,
        )
        logger.info(f"[manual-ai] 实盘建议 manual 模式，已创建 task#{task.id}")
        mark_run_manual_waiting(
            db,
            run,
            task,
            phase="after_pipeline_decision",
            message=f"等待手动 AI 实盘建议（task#{task.id}）",
            progress=95,
        )
        return {
            "run_id": run.id,
            "status": "manual_waiting",
            "phase": "after_pipeline_decision",
            "manual_task_id": task.id,
            "manual_task_type": TASK_LIVE_ADVICE,
            "total_news": len(analyzed_news),
            "high_value": len(high_value),
            "mid_value": len(mid_value),
            "buy_count": len(rec_result.get("buy_recommendations", []) or []),
            "live_advice": None,
        }

    try:
        if _skip_live:
            raise _SkipLiveAdvice(_skip_live)
        from app.api.live_trading import generate_live_advice
        live_advice = generate_live_advice(
            db,
            source="pipeline",
            run_id=run.id,
            decision_task_id=decision_task_id,
            accepted_candidate_codes=accepted_candidate_codes,
        )
    except _SkipLiveAdvice as e:
        logger.info(f"[manual-ai] 跳过实盘 AI 建议（不调 LLM）：{e}")
    except Exception as e:
        logger.warning(f"[manual-ai] API 实盘建议生成失败（不影响主流程完成）: {e}")

    run.status = "completed"
    run.completed_at = local_now()
    run.error_msg = None
    db.commit()
    _record_completed_trigger_execution_audit(db, run)

    if push_dingtalk:
        try:
            patch_legacy_config(notification_config=get_notification_config_dict(db))
            notifier = DingTalkNotifier()
            if notifier.has_targets:
                notifier.send_daily_report(
                    rec_result=rec_result,
                    open_positions=tracking_positions,
                    review_result=review_result,
                    operations=operations,
                    tracker_stats=tracker.get_stats(),
                    watchlist=tracker.get_watchlist(),
                    is_trading_day=today_is_trading,
                    next_trading_day=str(next_td),
                    report_date=run_date_str,
                    live_advice=live_advice,
                    new_positions_count=len(new_tracking_positions),
                )
        except Exception as e:
            logger.warning(f"[manual-ai] 钉钉推送失败（不影响入库）: {e}")

    try:
        from app.services import outcome_backfill
        outcome_backfill.run_for_today(db)
    except Exception as e:
        logger.warning(f"[manual-ai] outcome 回填失败（不影响流程）: {e}")
    try:
        from app.services import post_exit_review
        post_exit_review.run_for_today(db)
    except Exception as e:
        logger.warning(f"[manual-ai] 卖后复盘回填失败（不影响流程）: {e}")

    try:
        stage_cache.clear()
    except Exception:
        pass

    update_pipeline_state_for_run(
        run.id,
        running=False,
        current_step="完成（手动AI）",
        progress=100,
        manual_task_id=None,
        manual_task_type=None,
        interrupted_run_id=None,
    )
    return {
        "run_id": run.id,
        "status": "completed",
        "total_news": len(analyzed_news),
        "high_value": len(high_value),
        "mid_value": len(mid_value),
        "buy_count": len(rec_result.get("buy_recommendations", []) or []),
        "candidate_review_results": rec_result.get("candidate_review_results", []),
        "live_advice": live_advice,
    }


def finalize_manual_pipeline_after_live_advice(
    db: Session,
    run_id: int,
    live_advice: dict,
    *,
    push_dingtalk: bool = True,
    notification_before=None,
    notification_after=None,
) -> dict:
    """手动实盘建议完成后，收尾主流程并发送完整日报。

    manual 主流程分成 task1/news scoring、task2/pipeline decision、task3/live
    advice。task2 只能保存主分析并创建 task3；完整钉钉日报必须等 task3
    产生 live_advice 后再发，否则“实盘建议”消息块天然缺失。
    """
    init_legacy_path()
    from utils.trading_calendar import is_trading_day, next_trading_day
    from tracker.position_tracker import PositionTracker
    from notifier.dingtalk import DingTalkNotifier
    from app.services.config_service import get_notification_config_dict, get_config
    from app.repositories import position_repo

    position_repo.require_tracker_state_ready(db, operation="完成手动流程")

    run = db.get(AnalysisRun, run_id)
    if not run:
        raise ValueError("关联 run 不存在")

    stage_cache = StageCache(_stage_cache_path(run_id))
    analyzed_news = stage_cache.get("analyzed_news", [])
    market_data = stage_cache.get("market_data", {})
    summary = stage_cache.get("summary", [])
    operations = stage_cache.get("operations", [])
    rec_result = stage_cache.get("rec_result", {})
    review_result = stage_cache.get("review_result", {})
    review_input_positions = stage_cache.get("review_input_positions", [])
    snapshot = stage_cache.get("snapshot", {})
    run_date = run.run_date or local_today()
    run_date_str = run_date.strftime("%Y-%m-%d")
    market_data_date = (
        _parse_date(stage_cache.get("market_data_date"))
        or market_snapshot_date_for_run(run)
        or latest_trading_day_on_or_before(run_date)
    )

    if not analyzed_news or not summary or not operations:
        db_news, db_summary, db_risks, db_operations = _analysis_from_db(db, run_id)
        if not analyzed_news and db_news:
            analyzed_news = db_news
            logger.warning(f"[manual-ai] 收尾 stage_cache 缺少 analyzed_news，已从 DB 恢复 {len(analyzed_news)} 条")
        if not summary and db_summary:
            summary = db_summary
        if not operations and db_operations:
            operations = db_operations
    if not rec_result and not review_result:
        rec_result, review_result = _recommendations_from_db(db, run_id)
        if rec_result.get("buy_recommendations") or any(review_result.values()):
            logger.warning("[manual-ai] 收尾 stage_cache 缺少推荐结果，已从 DB 恢复")
    if not snapshot:
        snapshot = _snapshot_from_db(db, market_data_date)
        if snapshot:
            logger.warning(f"[manual-ai] 收尾 stage_cache 缺少 snapshot，已从 DB 恢复 {len(snapshot)} 条")

    from app.services.run_scoring_policy import thresholds_for_run
    high_th, mid_th = thresholds_for_run(db, run)
    high_value = [n for n in analyzed_news if numeric_score(n) is not None and numeric_score(n) >= high_th]
    mid_value = [n for n in analyzed_news if numeric_score(n) is not None and mid_th <= numeric_score(n) < high_th]

    tracker = PositionTracker()
    _restore_db_positions_into_tracker(db, tracker)
    _restore_db_closed_positions_into_tracker(db, tracker)
    try:
        if snapshot:
            tracker.update_prices(snapshot)
    except Exception as e:
        logger.warning(f"[manual-ai] 收尾 tracker.update_prices 失败（忽略）: {e}")
    if not review_input_positions:
        review_input_positions = _clone_positions(tracker.get_open_positions())

    tracking_positions, new_tracking_positions = _build_tracking_context(
        review_input_positions,
        tracker.get_open_positions(),
    )
    _ensure_indices_persisted(db, market_data, market_data_date)
    _ensure_snapshot_persisted(db, snapshot, market_data_date)

    run.status = "completed"
    run.completed_at = local_now()
    run.total_news = len(analyzed_news) if analyzed_news else run.total_news
    run.high_value_count = len(high_value) if analyzed_news else run.high_value_count
    run.mid_value_count = len(mid_value) if analyzed_news else run.mid_value_count
    run.pdf_path = None
    _set_run_market_snapshot_date(run, market_data_date)
    run.error_msg = None
    db.commit()
    _record_completed_trigger_execution_audit(db, run)

    try:
        from app.services.manual_ai_service import ensure_post_close_phase_c_task
        _review_date = market_snapshot_date_for_run(run) or run.run_date or local_today()
        phase_c_ensure = ensure_post_close_phase_c_task(
            db,
            review_date=_review_date,
            run_id=run.id,
            run_date=run.run_date or local_today(),
            reason="post_close_after_live_advice",
        )
        logger.info(f"[manual-ai] phase-c ensure {phase_c_ensure}")
    except Exception as e:
        logger.warning(f"[manual-ai] phase-c ensure 失败（不影响收尾）: {e}")

    if push_dingtalk:
        patch_legacy_config(notification_config=get_notification_config_dict(db))
        notifier = DingTalkNotifier()
        if notifier.has_targets:
            if notification_before:
                notification_before()
            delivery = notifier.send_daily_report(
                rec_result=rec_result,
                open_positions=tracking_positions,
                review_result=review_result,
                operations=operations,
                tracker_stats=tracker.get_stats(),
                watchlist=tracker.get_watchlist(),
                is_trading_day=is_trading_day(),
                next_trading_day=str(next_trading_day()),
                report_date=run_date_str,
                live_advice=live_advice,
                new_positions_count=len(new_tracking_positions),
            )
            if isinstance(delivery, dict):
                delivered = int(delivery.get("delivered") or 0)
                expected = int(delivery.get("expected") or 0)
                if expected <= 0 or delivered != expected:
                    raise RuntimeError(f"钉钉投递不完整：{delivered}/{expected}")
            elif not delivery:
                raise RuntimeError("钉钉未确认任何消息投递")
            if notification_after:
                notification_after("sent")
        elif notification_after:
            notification_after("skipped")
    elif notification_after:
        notification_after("skipped")

    try:
        from app.services import outcome_backfill
        outcome_backfill.run_for_today(db)
    except Exception as e:
        logger.warning(f"[manual-ai] outcome 回填失败（不影响流程）: {e}")
    try:
        from app.services import post_exit_review
        post_exit_review.run_for_today(db)
    except Exception as e:
        logger.warning(f"[manual-ai] 卖后复盘回填失败（不影响流程）: {e}")

    try:
        stage_cache.clear()
    except Exception:
        pass

    update_pipeline_state_for_run(
        run.id,
        running=False,
        current_step="完成（手动AI）",
        progress=100,
        manual_task_id=None,
        manual_task_type=None,
        interrupted_run_id=None,
    )
    set_current_run_id(None)
    return {
        "run_id": run.id,
        "status": "completed",
        "total_news": run.total_news,
        "high_value": run.high_value_count,
        "mid_value": run.mid_value_count,
        "buy_count": len((rec_result or {}).get("buy_recommendations", []) or []),
        "live_advice_id": live_advice.get("id") if isinstance(live_advice, dict) else None,
    }


def _position_identity(position: dict) -> str:
    """追踪持仓比对用的稳定主键。优先 id，缺失时回退 code。"""
    if not isinstance(position, dict):
        return ""
    return str(position.get("id") or position.get("code") or "")


def _clone_positions(positions: list | None) -> list:
    """复制持仓快照，避免后续交易动作覆盖 review 前的展示语义。"""
    return [deepcopy(p) for p in (positions or []) if isinstance(p, dict)]


def _build_tracking_context(
    review_input_positions: list | None,
    current_open_positions: list | None,
) -> tuple[list, list]:
    """构建持仓追踪展示上下文。

    - tracking_positions：本次 review 实际评估过的持仓（交易前快照）
    - new_positions：review 之后新开出来、应留待下一次评估的持仓
    """
    tracking_positions = _clone_positions(review_input_positions)
    tracked_ids = {
        _position_identity(p) for p in tracking_positions if _position_identity(p)
    }
    new_positions = []
    for pos in current_open_positions or []:
        ident = _position_identity(pos)
        if ident and ident not in tracked_ids:
            new_positions.append(deepcopy(pos))
    return tracking_positions, new_positions


def _parse_position_pct(size_str: str) -> float:
    """从 '轻仓5%' / '累计25%' / '剩余3%' 中抽出仓位百分比。"""
    import re as _re
    m = _re.search(r"(\d+(?:\.\d+)?)", str(size_str or ""))
    return float(m.group(1)) if m else 0.0


def _format_position_pct(pct: float) -> str:
    """统一累计仓位展示格式。"""
    if pct <= 0:
        return ""
    rounded = round(float(pct), 1)
    if abs(rounded - round(rounded)) < 1e-9:
        return f"累计{int(round(rounded))}%"
    return f"累计{rounded:.1f}%"


def _merge_reopened_same_code_positions(
    db: Session,
    tracker,
    open_positions: list,
    *,
    sync_date: date | None = None,
) -> int:
    """把同代码历史遗留 open 行并入当前 open 持仓，避免被简单打成 stale。

    触发条件：
    - DB 中仍是 open（尚未被清理）
    - tracker JSON 当前 open 里存在同代码新仓
    - 旧行与新行 id 不同

    合并规则：
    - entry_price：按 position_size 百分比做加权平均
    - position_size：百分比累加
    - unrealized_pnl：按新均价重算
    - 旧行状态改为 merged，保留审计痕迹
    """
    tracker_open_by_code = {
        str(p.get("code") or ""): p
        for p in (open_positions or [])
        if isinstance(p, dict) and p.get("code")
    }
    if not tracker_open_by_code:
        return 0

    db_open_by_code = {}
    for row in db.query(Position).filter(Position.status == "open").all():
        if row.id in {_position_identity(p) for p in open_positions if _position_identity(p)}:
            db_open_by_code[row.code] = row

    merged = 0
    business_date = sync_date or local_today()
    today_str = business_date.strftime("%Y-%m-%d")
    for old_row in db.query(Position).filter(Position.status.in_(["open", "stale"])).all():
        current_json = tracker_open_by_code.get(old_row.code)
        current_db = db_open_by_code.get(old_row.code)
        if not current_json or not current_db:
            continue
        current_id = _position_identity(current_json)
        if not current_id or old_row.id == current_id or current_db.id != current_id:
            continue

        old_pct = _parse_position_pct(old_row.position_size or "")
        cur_pct = _parse_position_pct(current_json.get("position_size", ""))
        total_pct = old_pct + cur_pct
        if total_pct <= 0:
            continue

        old_entry = float(old_row.entry_price or 0)
        current_json = tracker.merge_reopened_position(
            current_id,
            {
                "id": old_row.id,
                "entry_price": old_entry,
                "position_size": old_row.position_size or "",
                "highest_price": float(old_row.highest_price or 0),
                "entry_date": str(old_row.entry_date) if old_row.entry_date else "",
                "report_date": str(old_row.report_date or old_row.entry_date or ""),
            },
            today_str,
        )
        if not current_json:
            continue

        current_db.entry_price = current_json["entry_price"]
        current_db.position_size = current_json["position_size"]
        current_db.unrealized_pnl = current_json["unrealized_pnl"]
        current_db.highest_price = current_json.get("highest_price", current_db.highest_price)
        current_db.entry_date = _parse_date(current_json.get("entry_date")) or current_db.entry_date
        current_db.report_date = _parse_date(current_json.get("report_date")) or current_db.report_date
        current_db.add_position_notes = json.dumps(current_json.get("add_position_notes", []), ensure_ascii=False)

        old_row.status = "merged"
        old_row.last_updated = business_date
        old_row.exit_reason = f"merged_into:{current_id}"
        merged += 1

        logger.warning(
            f"[positions-sync] 合并同代码历史仓位 {old_row.code}: "
            f"{old_row.id} ({old_pct:.0f}%) -> {current_id} ({cur_pct:.0f}%=>{total_pct:.0f}%)"
        )

    return merged


def _restore_db_positions_into_tracker(db: Session, tracker) -> int:
    """把 DB 中未明确结束的持仓补回 tracker JSON open。

    业务规则：
    - 只要没有明确平仓，就应继续追踪
    - JSON 缺仓视为同步丢失，不视为业务结束

    恢复范围：
    - DB status == open
    - DB status == stale 且没有 exit_date，且不是 merged 产物
    """
    tracker_open = tracker.get_open_positions()
    existing_ids = {
        _position_identity(p) for p in tracker_open if _position_identity(p)
    }
    restored = 0
    for row in db.query(Position).filter(Position.status.in_(["open", "stale"])).all():
        if row.id in existing_ids:
            if row.status == "stale":
                row.status = "open"
                restored += 1
            continue
        if row.status == "stale":
            if row.exit_date or (row.exit_reason or "").startswith("merged_into:"):
                continue
            row.status = "open"

        notes = []
        if row.add_position_notes:
            try:
                notes = json.loads(row.add_position_notes)
            except Exception:
                notes = []

        record = {
            "id": row.id,
            "code": row.code,
            "name": row.name or "",
            "entry_price": float(row.entry_price or 0),
            "entry_date": str(row.entry_date) if row.entry_date else "",
            "report_date": str(row.report_date) if row.report_date else "",
            "reason": row.reason or "",
            "news_title": row.news_title or "",
            "target_price": float(row.target_price or 0),
            "stop_loss": float(row.stop_loss or 0),
            "position_size": row.position_size or "",
            "initial_position_pct": float(row.initial_position_pct or 0),
            "holding_type": row.holding_type or "",
            "horizon": row.horizon or "",
            "planned_min_trading_days": int(row.planned_min_trading_days or 0),
            "planned_max_trading_days": int(row.planned_max_trading_days or 0),
            "review_interval_trading_days": int(row.review_interval_trading_days or 0),
            "hard_stop_loss": float(row.hard_stop_loss or row.stop_loss or 0),
            "soft_stop_loss": float(row.soft_stop_loss or 0),
            "thesis_invalidation": row.thesis_invalidation or "",
            "max_total_position_pct": float(row.max_total_position_pct or 0),
            "status": "open",
            "current_price": float(row.current_price or row.entry_price or 0),
            "current_price_at": str(row.current_price_at) if row.current_price_at else "",
            "current_price_source": row.current_price_source or "",
            "highest_price": float(row.highest_price or row.current_price or row.entry_price or 0),
            "unrealized_pnl": float(row.unrealized_pnl or 0),
            "days_held": int(row.days_held or 0),
            "last_updated": str(row.last_updated) if row.last_updated else "",
            "exit_price": None,
            "exit_date": None,
            "exit_reason": None,
            "realized_pnl": None,
            "add_position_notes": notes,
            "source_watchlist_item_id": row.source_watchlist_item_id or "",
        }
        added = tracker.restore_position_record("open", record)
        if not added:
            continue
        existing_ids.add(row.id)
        restored += 1

    if restored:
        logger.warning(
            f"[positions-restore] 从 DB 补回 {restored} 只未明确平仓的持仓到 tracker JSON"
        )
    return restored


def _restore_db_closed_positions_into_tracker(db: Session, tracker) -> int:
    """把 DB 中已平仓历史补回 tracker JSON closed。

    DB positions 表是平台持仓生命周期真值源；tracker JSON 是运行时执行缓存。
    历史 bug 会让 DB 里有 closed，但 JSON closed 缺失，导致钉钉/AI 看到的
    "已平仓战绩"比前端看板少很多。这里在 pipeline 入口把 closed 历史补齐。
    """
    tracker_closed = tracker.get_closed_positions() if hasattr(tracker, "get_closed_positions") else []
    tracker_open = tracker.get_open_positions() if hasattr(tracker, "get_open_positions") else []
    existing_ids = {
        _position_identity(p)
        for p in list(tracker_closed or []) + list(tracker_open or [])
        if _position_identity(p)
    }

    restored = 0
    for row in db.query(Position).filter(Position.status == "closed").all():
        if row.id in existing_ids:
            continue
        notes = []
        if row.add_position_notes:
            try:
                notes = json.loads(row.add_position_notes)
            except Exception:
                notes = []
        record = {
            "id": row.id,
            "code": row.code,
            "name": row.name or "",
            "entry_price": float(row.entry_price or 0),
            "entry_date": str(row.entry_date) if row.entry_date else "",
            "report_date": str(row.report_date) if row.report_date else "",
            "reason": row.reason or "",
            "news_title": row.news_title or "",
            "target_price": float(row.target_price or 0),
            "stop_loss": float(row.stop_loss or 0),
            "position_size": row.position_size or "",
            "initial_position_pct": float(row.initial_position_pct or 0),
            "holding_type": row.holding_type or "",
            "horizon": row.horizon or "",
            "planned_min_trading_days": int(row.planned_min_trading_days or 0),
            "planned_max_trading_days": int(row.planned_max_trading_days or 0),
            "review_interval_trading_days": int(row.review_interval_trading_days or 0),
            "hard_stop_loss": float(row.hard_stop_loss or row.stop_loss or 0),
            "soft_stop_loss": float(row.soft_stop_loss or 0),
            "thesis_invalidation": row.thesis_invalidation or "",
            "max_total_position_pct": float(row.max_total_position_pct or 0),
            "status": "closed",
            "current_price": float(row.current_price or row.exit_price or row.entry_price or 0),
            "current_price_at": str(row.current_price_at) if row.current_price_at else "",
            "current_price_source": row.current_price_source or "",
            "highest_price": float(row.highest_price or row.current_price or row.entry_price or 0),
            "unrealized_pnl": float(row.unrealized_pnl or 0),
            "realized_pnl": float(row.realized_pnl or 0),
            "simple_exit_pnl": float(row.simple_exit_pnl) if row.simple_exit_pnl is not None else None,
            "closed_position_weight_pct": float(row.closed_position_weight_pct or 0),
            "realized_account_contribution_pct": (
                float(row.realized_account_contribution_pct)
                if row.realized_account_contribution_pct is not None else None
            ),
            "performance_confidence": row.performance_confidence or "",
            "performance_basis": row.performance_basis or "",
            "days_held": int(row.days_held or 0),
            "last_updated": str(row.last_updated) if row.last_updated else "",
            "exit_price": float(row.exit_price or row.current_price or 0),
            "exit_date": str(row.exit_date) if row.exit_date else "",
            "exit_reason": row.exit_reason or "",
            "exit_reason_category": row.exit_reason_category or "",
            "actual_trading_days": int(row.actual_trading_days or row.days_held or 0),
            "premature_exit": bool(row.premature_exit),
            "add_position_notes": notes,
            "source_watchlist_item_id": row.source_watchlist_item_id or "",
        }
        added = tracker.restore_position_record("closed", record)
        if not added:
            continue
        existing_ids.add(row.id)
        restored += 1

    if restored:
        logger.warning(
            f"[positions-restore] 从 DB 补回 {restored} 笔已平仓历史到 tracker JSON"
        )
    return restored


def _sync_positions_to_db(
    db: Session,
    tracker,
    review_result: dict = None,
    *,
    sync_date: date | None = None,
):
    """同步 JSON 持仓到数据库，附带板块和仓位调整记录"""
    business_date = sync_date or local_today()

    def horizon_payload(source: dict) -> dict:
        return {
            "horizon": source.get("horizon", ""),
            "planned_min_trading_days": source.get("planned_min_trading_days"),
            "planned_max_trading_days": source.get("planned_max_trading_days"),
            "review_interval_trading_days": source.get("review_interval_trading_days"),
            "hard_stop_loss": source.get("hard_stop_loss") or source.get("stop_loss"),
            "soft_stop_loss": source.get("soft_stop_loss"),
            "thesis_invalidation": source.get("thesis_invalidation", ""),
            "max_total_position_pct": source.get("max_total_position_pct"),
        }

    def apply_horizon(row: Position, source: dict, *, closed: bool = False) -> None:
        for key, value in horizon_payload(source).items():
            if value not in (None, ""):
                setattr(row, key, value)
        if closed:
            row.exit_reason_category = source.get("exit_reason_category", "")
            row.actual_trading_days = source.get("actual_trading_days") or source.get("days_held")
            row.premature_exit = bool(source.get("premature_exit"))

    def _quote_time(value):
        if isinstance(value, datetime):
            return value.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) if value.tzinfo else value
        text = str(value or "").strip()
        if "T" not in text and " " not in text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            return None

    def _complete_quote_tuple(price, observed_at, source):
        try:
            price = float(price)
        except (TypeError, ValueError):
            return None
        observed_at = _quote_time(observed_at)
        source = str(source or "").strip()
        return (price, observed_at, source) if price > 0 and observed_at and source else None

    def _tracker_quote_tuple(position: dict):
        return _complete_quote_tuple(
            position.get("current_price"),
            position.get("current_price_at"),
            position.get("current_price_source"),
        )

    def _historical_snapshot_tuple(position: dict, meta: dict):
        """Only backfill old tracker rows when snapshot price proves the same quote."""
        try:
            tracker_price = float(position.get("current_price") or 0)
            snapshot_price = float(meta.get("price") or 0)
        except (TypeError, ValueError):
            return None
        if tracker_price <= 0 or abs(tracker_price - snapshot_price) > max(0.0001, tracker_price * 1e-6):
            return None
        return _complete_quote_tuple(snapshot_price, meta.get("as_of"), meta.get("source"))

    def _can_advance_db_quote(row: Position, quote_tuple) -> bool:
        """Never let a slower pipeline overwrite a newer minute-monitor quote."""
        if not quote_tuple:
            return False
        existing_at = _quote_time(row.current_price_at)
        incoming_at = quote_tuple[1]
        if existing_at is None:
            return True
        if incoming_at > existing_at:
            return True
        if incoming_at < existing_at:
            return False
        # At the same observation time, only fill missing DB provenance/value;
        # do not let source ordering produce non-deterministic price changes.
        return not row.current_price or not str(row.current_price_source or "").strip()

    # —— 先做一次全局板块异常检测 ——
    # 若 >50% open 持仓共享同一 sector，说明整批都被老 bug 污染，全部强制重查
    open_positions = tracker.get_open_positions()
    closed_positions = tracker.get_closed_positions() if hasattr(tracker, "get_closed_positions") else []
    sector_bulk_suspicious = False
    if len(open_positions) >= 4:
        from collections import Counter
        db_opens = db.query(Position).filter(Position.status == "open").all()
        sector_counts = Counter((p.sector or "") for p in db_opens)
        if sector_counts:
            top_sector, top_n = sector_counts.most_common(1)[0]
            if top_sector and top_n >= max(4, len(db_opens) // 2 + 1):
                sector_bulk_suspicious = True
                logger.warning(
                    f"[sector-anomaly] 检测到 {top_n}/{len(db_opens)} 只持仓共享板块 {top_sector!r}，"
                    f"判定为历史脏数据，将对所有 open 持仓强制重查行业"
                )

    # —— 行业批量预热（C2 优化）——
    # 之前每只可疑持仓在 _lookup_sector 内串行调外网（同花顺 HTML 解析 ~3-5s/只），
    # 一次 pipeline 卡 30-50s。改为先批量预热到缓存，再让 _lookup_sector 直接命中。
    try:
        from app.services.pipeline.industry import _prefetch_industries_batch
        suspicious_codes = [
            p["code"] for p in open_positions
            if sector_bulk_suspicious or _is_suspicious_sector(
                next((q.sector for q in db.query(Position).filter_by(id=p["id"]).all()), None)
            )
        ]
        if suspicious_codes:
            _prefetch_industries_batch(list(set(suspicious_codes)))
    except Exception as e:
        logger.warning(f"[industry] 批量预热失败（不影响流程）: {e}")

    # 注：加仓/减仓是否落地由 tracker JSON 决定；
    # 现在买入/卖出/减仓都先进入待触发池，由 trigger_monitor 分钟监控执行。
    # 这里只把 tracker JSON 里的 add_position_notes 同步到 DB。
    tracker_open = tracker.get_open_positions()
    price_info = snapshot_price_info_map(
        db,
        [p.get("code") for p in [*tracker_open, *closed_positions]],
        as_of_date=business_date,
    )
    for p in tracker_open:
        meta = price_info.get(str(p.get("code") or ""), {})
        price_tuple = _tracker_quote_tuple(p) or _historical_snapshot_tuple(p, meta)
        existing = db.query(Position).filter_by(id=p["id"]).first()
        if existing:
            existing.status = "open"
            if _can_advance_db_quote(existing, price_tuple):
                existing.current_price, existing.current_price_at, existing.current_price_source = price_tuple
            existing.highest_price = p.get("highest_price", 0)
            existing.unrealized_pnl = p.get("unrealized_pnl", 0)
            existing.days_held = p.get("days_held", 0)
            existing.last_updated = business_date
            # 同步 position_size（可能被 apply_add/apply_reduce 更新）
            if p.get("position_size"):
                existing.position_size = p["position_size"]
            if p.get("initial_position_pct") is not None:
                existing.initial_position_pct = p.get("initial_position_pct")
            # —— 入场信息回写（tracker JSON = source of truth） ——
            # 修正历史脏数据场景：fix_position_prices 等脚本改了 JSON 的 entry_price /
            # target_price 等，下次 pipeline 必须把修正同步进 DB，否则前端一直读到旧值。
            if p.get("entry_price") is not None:
                existing.entry_price = p.get("entry_price") or existing.entry_price
            ed = _parse_date(p.get("entry_date"))
            if ed:
                existing.entry_date = ed
            rd = _parse_date(p.get("report_date"))
            if rd:
                existing.report_date = rd
            if p.get("target_price") is not None:
                existing.target_price = p.get("target_price")
            if p.get("stop_loss") is not None:
                existing.stop_loss = p.get("stop_loss")
            if p.get("holding_type"):
                existing.holding_type = p.get("holding_type")
            if p.get("reason"):
                existing.reason = p.get("reason")
            if p.get("news_title"):
                existing.news_title = p.get("news_title")
            if p.get("source_watchlist_item_id"):
                existing.source_watchlist_item_id = p.get("source_watchlist_item_id")
            if p.get("evidence_level"):
                existing.evidence_level = p.get("evidence_level")
            if p.get("entry_trigger_type"):
                existing.entry_trigger_type = p.get("entry_trigger_type")
            if p.get("strategy_version"):
                existing.strategy_version = p.get("strategy_version")
            apply_horizon(existing, p)
            # 同步仓位调整记录
            raw_notes = p.get("add_position_notes")
            try:
                notes_list: list = (
                    raw_notes if isinstance(raw_notes, list)
                    else json.loads(raw_notes) if raw_notes
                    else []
                )
            except Exception:
                notes_list = []
            if notes_list:
                existing.add_position_notes = json.dumps(notes_list, ensure_ascii=False)
            # 补充/纠正板块：
            #   - 原为空 / "其他" / 含"金融"的宽类目 → 可疑脏数据，强制重查
            #   - 全局异常检测触发时（>50% 持仓共享同一板块）→ 所有 open 都重查
            needs_refresh = sector_bulk_suspicious or _is_suspicious_sector(existing.sector)
            if needs_refresh:
                new_sector = _lookup_sector(db, p["code"], p.get("name", ""))
                # 仅当查到了一个"更具体"的板块时才覆盖；查不到就保持原状
                if new_sector and new_sector != "其他" and new_sector != existing.sector:
                    existing.sector = new_sector
        else:
            sector = _lookup_sector(db, p["code"], p.get("name", ""))
            db.add(Position(
                id=p["id"], code=p["code"], name=p.get("name", ""),
                entry_price=p.get("entry_price", 0),
                entry_date=_parse_date(p.get("entry_date")),
                report_date=_parse_date(p.get("report_date")),
                reason=p.get("reason", ""),
                target_price=p.get("target_price", 0),
                stop_loss=p.get("stop_loss", 0),
                position_size=p.get("position_size", ""),
                initial_position_pct=p.get("initial_position_pct"),
                holding_type=p.get("holding_type", ""),
                **horizon_payload(p),
                sector=sector,
                status="open",
                current_price=price_tuple[0] if price_tuple else None,
                current_price_at=price_tuple[1] if price_tuple else None,
                current_price_source=price_tuple[2] if price_tuple else "",
                highest_price=p.get("highest_price", 0),
                unrealized_pnl=p.get("unrealized_pnl", 0),
                days_held=p.get("days_held", 0),
                last_updated=business_date,
                source_watchlist_item_id=p.get("source_watchlist_item_id", ""),
                evidence_level=p.get("evidence_level", ""),
                entry_trigger_type=p.get("entry_trigger_type", ""),
                strategy_version=p.get("strategy_version", ""),
            ))

    for p in closed_positions:
        existing = db.query(Position).filter_by(id=p["id"]).first()
        if existing:
            existing.status = "closed"
            existing.exit_price = p.get("exit_price", 0)
            existing.exit_date = _parse_date(p.get("exit_date"))
            existing.last_updated = business_date
            existing.exit_reason = p.get("exit_reason", "")
            existing.realized_pnl = p.get("realized_pnl", 0)
            existing.simple_exit_pnl = p.get("simple_exit_pnl")
            existing.initial_position_pct = p.get("initial_position_pct")
            existing.closed_position_weight_pct = p.get("closed_position_weight_pct")
            existing.realized_account_contribution_pct = p.get("realized_account_contribution_pct")
            existing.performance_confidence = p.get("performance_confidence")
            existing.performance_basis = p.get("performance_basis")
            raw_notes = p.get("add_position_notes")
            try:
                notes_list = raw_notes if isinstance(raw_notes, list) else json.loads(raw_notes) if raw_notes else []
            except Exception:
                notes_list = []
            if notes_list:
                existing.add_position_notes = json.dumps(notes_list, ensure_ascii=False)
            # —— 入场信息回写（同 open 分支：修脏数据要能传导到 DB） ——
            if p.get("entry_price") is not None:
                existing.entry_price = p.get("entry_price") or existing.entry_price
            ed = _parse_date(p.get("entry_date"))
            if ed:
                existing.entry_date = ed
            if p.get("days_held") is not None:
                try:
                    existing.days_held = int(p.get("days_held") or 0)
                except (TypeError, ValueError):
                    pass
            if p.get("source_watchlist_item_id"):
                existing.source_watchlist_item_id = p.get("source_watchlist_item_id")
            if p.get("evidence_level"):
                existing.evidence_level = p.get("evidence_level")
            if p.get("entry_trigger_type"):
                existing.entry_trigger_type = p.get("entry_trigger_type")
            if p.get("strategy_version"):
                existing.strategy_version = p.get("strategy_version")
            apply_horizon(existing, p, closed=True)
        else:
            # 当天开当天关、或 CLI 时代累积的 closed 持仓，从未作为 open 入过库
            # 必须补插一条 closed 行，否则平台"股票买卖"页的胜率/总收益会对不上 JSON
            closed_price_tuple = _tracker_quote_tuple(p) or _historical_snapshot_tuple(
                p, price_info.get(str(p.get("code") or ""), {})
            )
            db.add(Position(
                id=p["id"], code=p["code"], name=p.get("name", ""),
                entry_price=p.get("entry_price", 0),
                entry_date=_parse_date(p.get("entry_date")),
                report_date=_parse_date(p.get("report_date")),
                reason=p.get("reason", ""),
                news_title=p.get("news_title", ""),
                target_price=p.get("target_price", 0),
                stop_loss=p.get("stop_loss", 0),
                position_size=p.get("position_size", ""),
                initial_position_pct=p.get("initial_position_pct"),
                holding_type=p.get("holding_type", ""),
                **horizon_payload(p),
                status="closed",
                current_price=closed_price_tuple[0] if closed_price_tuple else None,
                current_price_at=closed_price_tuple[1] if closed_price_tuple else None,
                current_price_source=closed_price_tuple[2] if closed_price_tuple else "",
                highest_price=p.get("highest_price", 0),
                unrealized_pnl=p.get("unrealized_pnl", 0),
                realized_pnl=p.get("realized_pnl", 0),
                simple_exit_pnl=p.get("simple_exit_pnl"),
                closed_position_weight_pct=p.get("closed_position_weight_pct"),
                realized_account_contribution_pct=p.get("realized_account_contribution_pct"),
                performance_confidence=p.get("performance_confidence"),
                performance_basis=p.get("performance_basis"),
                days_held=p.get("days_held", 0),
                last_updated=_parse_date(p.get("last_updated")) or business_date,
                exit_price=p.get("exit_price", 0),
                exit_date=_parse_date(p.get("exit_date")),
                exit_reason=p.get("exit_reason", ""),
                exit_reason_category=p.get("exit_reason_category", ""),
                actual_trading_days=p.get("actual_trading_days") or p.get("days_held", 0),
                premature_exit=bool(p.get("premature_exit")),
                add_position_notes=json.dumps(
                    p.get("add_position_notes") or [], ensure_ascii=False
                ),
                source_watchlist_item_id=p.get("source_watchlist_item_id", ""),
                evidence_level=p.get("evidence_level", ""),
                entry_trigger_type=p.get("entry_trigger_type", ""),
                strategy_version=p.get("strategy_version", ""),
            ))

    merged_same_code = _merge_reopened_same_code_positions(
        db, tracker, open_positions, sync_date=business_date
    )
    if merged_same_code:
        logger.warning(
            f"[positions-sync] 合并 {merged_same_code} 条同代码历史残留仓位到当前 open"
        )

    db.commit()


# ──────────────────────────────────────────────────────────
# 价格回填（AI schema 已不输出价格字段，统一在 pipeline 层用真实市场价补齐）
# ──────────────────────────────────────────────────────────
def _snap_price(snapshot: dict, code: str) -> float:
    """从 snapshot 取真实当日价，缺失返回 0。"""
    if not snapshot or not code:
        return 0.0
    info = snapshot.get(code) or {}
    try:
        return float(info.get("price") or 0)
    except (TypeError, ValueError):
        return 0.0


def _backfill_prices_into_rec(rec_result: dict, snapshot: dict):
    """对 buy_recommendations 中每条 dict 写入真实 entry_price。

    AI 现在不输出 entry_price，但消费方（钉钉/落库）按此字段读取——
    没有就显示 0。这里用 snapshot 当日真实价回填。
    缺市场价时保留 AI 给的（如果还残留）作为最后兜底。
    """
    if not isinstance(rec_result, dict):
        return
    for rec in rec_result.get("buy_recommendations", []) or []:
        if not isinstance(rec, dict):
            continue
        code = rec.get("code", "")
        market = _snap_price(snapshot, code)
        if market > 0:
            rec["entry_price"] = market
        else:
            # 兜底：保留旧值或 0（下游有 0 容错日志）
            rec.setdefault("entry_price", float(rec.get("entry_price") or 0))


def _snapshot_exit_price_or_block(record: dict, snapshot: dict, code: str, label: str) -> float:
    """Return only an authoritative snapshot price, otherwise preserve a block reason."""
    price = _snap_price(snapshot, code)
    if price > 0:
        return price
    record["exit_price"] = 0.0
    record["execution_status"] = "blocked"
    record["execution_block_reason"] = (
        "当日行情快照缺少有效价格，未创建新的待卖动作；既有待卖监控保持不变"
    )
    record["snapshot_price_status"] = "missing"
    logger.warning("  [%s] %s 当日快照缺少有效价格，已阻断新待卖动作", label, code)
    return 0.0


def _backfill_prices_into_review(review_result: dict, snapshot: dict, tracker):
    """对 review_result 三组（hold/reduce/sell）每条 dict 写入真实价。

    - sell_recommendations[*].exit_price → 当日 snapshot 真实价（卖出参考）
    - reduce_recommendations[*].exit_price → 同上（用于钉钉提示卖价）
    - hold_reviews[*].current_price → 当日 snapshot 价（前端兼容）
    snapshot 缺失时明确阻断卖出/减仓，不回退 AI 或持仓价格。
    """
    if not isinstance(review_result, dict):
        return
    def _resolve(code: str) -> float:
        return _snap_price(snapshot, code)

    for sell in review_result.get("sell_recommendations", []) or []:
        if isinstance(sell, dict):
            p = _resolve(sell.get("code", ""))
            if p > 0:
                sell["exit_price"] = p
            else:
                _snapshot_exit_price_or_block(sell, snapshot, sell.get("code", ""), "卖出")

    for red in review_result.get("reduce_recommendations", []) or []:
        if isinstance(red, dict):
            p = _resolve(red.get("code", ""))
            if p > 0:
                red["exit_price"] = p
            else:
                _snapshot_exit_price_or_block(red, snapshot, red.get("code", ""), "减仓")

    for hold in review_result.get("hold_reviews", []) or []:
        if isinstance(hold, dict):
            p = _resolve(hold.get("code", ""))
            if p > 0:
                hold["current_price"] = p


