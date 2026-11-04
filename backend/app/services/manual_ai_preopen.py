"""Trading-day 08:30 pre-open policy scoring + Phase-B-like pool update.

Collects news since last collection, builds a pipeline_scoring task whose
must_score is policy-class + holdings/watchlist/pending keyword hits, applies
scores on submit into the DB, then (still pre-open) may update the observation
pool / pending pullback buys using LAST trading day's closed market data —
same entry/exit/regime rules as post-close Phase B (no parameter retune).
Pushes one DingTalk summary. Does NOT consume the post-close run_guard
scored/phase_b slots.

Guard keys (per trading day, separate from post-close):
  run_guard.phase = 'preopen_scored'
  run_guard.phase = 'preopen_recs'   # after pool update
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun, AnalyzedNews
from app.utils.time_utils import local_now, local_today
from app.utils.trading_dates import is_trading_day_safe, pipeline_market_date

logger = logging.getLogger(__name__)

PREOPEN_PHASE = "preopen_scored"
PREOPEN_RECS_PHASE = "preopen_recs"
PREOPEN_TRIGGER = "preopen"


def _title_key(title: str) -> str:
    return re.sub(r"[\s\W_]+", "", str(title or ""), flags=re.UNICODE).lower()


def refuse_if_not_trading_day(day=None) -> None:
    day = day or local_today()
    if not is_trading_day_safe(day):
        raise RuntimeError(f"preopen 仅交易日可跑（{day} 非交易日）")


def preopen_already_done(db: Session, run_date: str) -> List[int]:
    from app.services import run_guard as rg
    rg.ensure_table(db)
    from sqlalchemy import text
    rows = db.execute(
        text("select distinct run_id from run_guard where run_date=:d and phase=:p"),
        {"d": str(run_date)[:10], "p": PREOPEN_PHASE},
    ).fetchall()
    return [int(r[0]) for r in rows]


def preopen_recs_already_done(db: Session, run_date: str) -> List[int]:
    from app.services import run_guard as rg
    rg.ensure_table(db)
    from sqlalchemy import text
    rows = db.execute(
        text("select distinct run_id from run_guard where run_date=:d and phase=:p"),
        {"d": str(run_date)[:10], "p": PREOPEN_RECS_PHASE},
    ).fetchall()
    return [int(r[0]) for r in rows]


def record_preopen_guard(db: Session, run: AnalysisRun, scoring_hash: Optional[str], forced: bool = False, note: str = "") -> None:
    from app.services import run_guard as rg
    rg.record(db, run.id, str(run.run_date), PREOPEN_PHASE, rg.config_hash(db), scoring_hash, forced, note or "preopen")


def record_preopen_recs_guard(db: Session, run: AnalysisRun, scoring_hash: Optional[str], forced: bool = False, note: str = "") -> None:
    from app.services import run_guard as rg
    rg.record(db, run.id, str(run.run_date), PREOPEN_RECS_PHASE, rg.config_hash(db), scoring_hash, forced, note or "preopen_recs")


def prescored_title_keys(db: Session, *, on_date: str) -> Dict[str, dict]:
    """Titles already scored by a preopen run on this trading day → keep their scores."""
    from sqlalchemy import text
    # Find preopen run ids for the day
    run_ids = [r[0] for r in db.execute(
        text("select id from analysis_runs where run_date=:d and trigger like :t"),
        {"d": on_date, "t": f"%{PREOPEN_TRIGGER}%"},
    ).fetchall()]
    # Also include runs recorded in preopen guard
    run_ids += preopen_already_done(db, on_date)
    run_ids = sorted(set(int(x) for x in run_ids))
    out: Dict[str, dict] = {}
    if not run_ids:
        return out
    q = db.query(AnalyzedNews).filter(AnalyzedNews.run_id.in_(run_ids))
    for n in q.all():
        key = _title_key(n.title)
        if not key:
            continue
        # Prefer explicit non-default scores
        meta = {}
        try:
            meta = json.loads(n.scoring_metadata_json or "{}")
        except Exception:
            meta = {}
        if meta.get("rule") == "manual_default_score":
            continue
        out[key] = {
            "title": n.title,
            "score": n.score,
            "sector": n.sector,
            "sentiment": n.sentiment,
            "brief": n.brief,
            "beneficiary_sectors": meta.get("beneficiary_sectors"),
            "scoring_metadata_json": n.scoring_metadata_json,
            "source": n.source,
            "pub_time": n.pub_time,
            "content": n.content,
            "url": n.url,
            "rule": meta.get("rule") or "preopen_prescored",
            "from_run_id": n.run_id,
        }
    return out


def split_prescored(raw_news: List[dict], prescored: Dict[str, dict]) -> Tuple[List[dict], List[dict]]:
    """Return (need_score, reused_scored_rows_as_analyzed_shaped)."""
    need, reused = [], []
    for item in raw_news or []:
        key = _title_key(item.get("title"))
        hit = prescored.get(key) if key else None
        if hit and hit.get("score") is not None:
            row = dict(item)
            row.update({
                "score": hit["score"],
                "sector": hit.get("sector") or item.get("sector") or "",
                "sentiment": hit.get("sentiment") or "中性",
                "brief": hit.get("brief") or str(item.get("title") or "")[:40],
                "rule": "preopen_prescored",
                "beneficiary_sectors": hit.get("beneficiary_sectors"),
            })
            reused.append(row)
        else:
            need.append(item)
    return need, reused


def build_preopen_dingtalk(
    analyzed: List[dict],
    *,
    market_view: str = "",
    recommendations: Optional[List[dict]] = None,
    market_data_date: str = "",
) -> Tuple[str, str]:
    """Title + markdown body for the trading-day 08:30 push. Never sends itself."""
    from app.services.policy_beneficiary import suggest_beneficiary_sectors, extract_beneficiaries_from_item
    from app.services.sentiment import is_veto

    title = "盘前政策打分（交易日 08:30）"
    policy_lines = []
    risk_lines = []
    for n in analyzed or []:
        t = str(n.get("title") or "")
        sc = n.get("score")
        try:
            scf = float(sc) if sc is not None else None
        except (TypeError, ValueError):
            scf = None
        snt = str(n.get("sentiment") or "")
        bens = extract_beneficiaries_from_item(n) or n.get("beneficiary_sectors") or suggest_beneficiary_sectors(t, str(n.get("brief") or ""))
        sec = n.get("sector") or ""
        k = str((n.get("_prefilter") or {}).get("hits") or n.get("k") or "")
        is_policy = "policy" in k or bool(bens) or sec in ("政策", "券商", "证券", "非银金融")
        if is_policy and scf is not None and scf >= 5.5:
            btxt = "/".join(bens) if bens else sec
            policy_lines.append(f"- [{scf:.1f}|{snt}] {t[:60]}  受益:{btxt}")
        if is_veto(snt) and scf is not None and scf >= 6.5:
            risk_lines.append(f"- [{scf:.1f}|{snt}] {t[:70]}")
    body = []
    body.append("### 关键政策")
    body.extend(policy_lines[:20] or ["- （无）"])
    body.append("")
    body.append("### 持仓/待买相关利空·风险（≥6.5）")
    body.extend(risk_lines[:15] or ["- （无）"])
    body.append("")
    body.append("### 盘前新推荐（基于上一交易日收盘）")
    if market_data_date:
        body.append(f"_行情日 {market_data_date}；不追今日开盘缺口，限价/均线均用前收。_")
    rec_lines = []
    for r in recommendations or []:
        if not isinstance(r, dict):
            continue
        if r.get("candidate_status") and r.get("candidate_status") != "accepted":
            continue
        code = r.get("code") or ""
        name = r.get("name") or ""
        buy = r.get("buy_price")
        vu = r.get("valid_until") or ""
        stop = r.get("stop_loss") or r.get("hard_stop_loss") or ""
        rec_lines.append(
            f"- {code} {name}  买入限价:{buy}  有效至:{vu}  止损:{stop}"
        )
    body.extend(rec_lines[:15] or ["- （无：趋势/仓位/否决未通过，属正常）"])
    body.append("")
    body.append("### 盘面一句")
    body.append(market_view.strip() or "（请人工补一句市场观点）")
    body.append("")
    body.append("_本消息来自盘前政策打分；推荐用上一交易日收盘数据做 Phase-B 同规则入库（观望/待买池），不占收盘 run_guard。利空计入既有 3 日否决/离场窗口。_")
    return title, "\n".join(body)


def push_preopen_dingtalk(title: str, content: str, *, enabled: bool) -> dict:
    """Send only when enabled=True. Tests/rehearsal pass enabled=False."""
    if not enabled:
        return {"pushed": False, "reason": "no_push", "title": title, "content": content}
    from notifier.dingtalk import DingTalkNotifier
    notifier = DingTalkNotifier()
    delivered = notifier._send_markdown(title, content)
    return {"pushed": bool(delivered), "delivered": delivered, "title": title}


def _load_local_factor_map(db: Session, target_date, codes: List[str]) -> Dict[str, dict]:
    """Prior-close factors from DB only — no remote enrich (anti-chase / offline)."""
    from sqlalchemy import text
    if not codes:
        return {}
    out: Dict[str, dict] = {}
    # chunk IN lists
    uniq = [str(c) for c in dict.fromkeys(codes) if c]
    for i in range(0, len(uniq), 400):
        chunk = uniq[i:i + 400]
        placeholders = ",".join(f":c{j}" for j in range(len(chunk)))
        params = {"d": str(target_date)[:10], **{f"c{j}": chunk[j] for j in range(len(chunk))}}
        rows = db.execute(text(
            f"select code, technical_score, money_flow_score, valuation_score, quality_score, "
            f"composite_score, data_confidence, data_quality from stock_factors "
            f"where date=:d and code in ({placeholders})"
        ), params).mappings()
        for r in rows:
            out[str(r["code"])] = dict(r)
    return out


def run_preopen_pool_update(
    db: Session,
    run: AnalysisRun,
    *,
    force: bool = False,
    force_reason: str = "",
) -> dict:
    """Phase-B-like observation-pool / pending-pullback update using LAST session close.

    Same entry rules as post-close quant_topn (regime slots, MA filters, MA10×1.01,
    negative-news veto including just-submitted scores). Prices from DB snapshot of
    pipeline_market_date only — never live quotes (anti-chase today's open gap).
    Records run_guard phase=preopen_recs; does NOT touch scored/phase_b.
    """
    from app.services import run_guard as rg
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.pipeline_service import (
        _snapshot_from_db,
        _trigger_rule_from_rec,
        _trigger_condition_from_rec,
        _candidate_lifecycle_from_rec,
        _evidence_level_from_rec,
    )
    from app.services.pipeline.persistence import _save_recommendations
    from app.services.pipeline.industry import _lookup_sector
    from app.services.trigger_monitor import (
        upsert_live_trigger_candidate,
        candidate_automation_issue,
        sync_archived_tracker_candidates,
    )
    from app.services.quant_topn import quant_topn
    from app.services.short_strategy import (
        load_strategy,
        price_features,
        negative_codes_from_news,
        recent_negative_codes,
        refresh_pullback_watchlist,
    )
    from app.services.config_service import get_config
    from app.config import tracker_position_strategy_version
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    from tracker.position_tracker import PositionTracker
    from tracker.stock_recommender import StockRecommender

    today = str(run.run_date or local_today())[:10]
    dup = preopen_recs_already_done(db, today)
    if dup and not force:
        raise RuntimeError(f"今日已跑过 preopen 推荐入库：run {dup}；如需重跑加 --force \"原因\"")

    market_date = pipeline_market_date(run.run_date, run.started_at)
    if hasattr(run, "market_snapshot_date"):
        run.market_snapshot_date = market_date
        db.commit()

    stage_cache = StageCache(_stage_cache_path(run.id))
    analyzed_news = stage_cache.get("analyzed_news", []) or []
    if not analyzed_news:
        raise RuntimeError(f"run {run.id} 无 analyzed_news，无法做盘前推荐入库")

    snapshot = _snapshot_from_db(db, market_date)
    if len(snapshot) < 1000:
        raise RuntimeError(
            f"上一交易日 {market_date} 收盘快照不足（{len(snapshot)} 只），拒绝用实时行情补写（防追缺口）"
        )

    tracker = PositionTracker()
    recommender = StockRecommender()
    st = load_strategy(db)
    try:
        top_n = int(get_config(db, "admission.top_n") or 5)
    except (TypeError, ValueError):
        top_n = 5

    # Refresh existing pullback pending buys on prior close (same as Phase B)
    refresh_info = {"archived": [], "updated": []}
    try:
        refresh_info = refresh_pullback_watchlist(
            tracker, db, market_date, snapshot, analyzed_news=analyzed_news, cfg=st,
        ) or refresh_info
        if refresh_info.get("archived"):
            sync_archived_tracker_candidates(db, refresh_info["archived"])
    except Exception as e:
        logger.warning("[preopen_recs] refresh_pullback_watchlist failed: %s", e)

    open_codes = [p.get("code", "") for p in tracker.get_open_positions() if p.get("code")]
    watch_codes = [w.get("code", "") for w in tracker.get_watchlist() if w.get("code")]
    forced_codes = list(dict.fromkeys(open_codes + watch_codes))
    candidate_codes = recommender.select_candidate_codes(
        snapshot, analyzed_news, forced_codes=forced_codes,
    )
    factor_map = _load_local_factor_map(db, market_date, list(dict.fromkeys(open_codes + candidate_codes)))
    if factor_map:
        candidate_codes = recommender.select_candidate_codes(
            {c: snapshot[c] for c in candidate_codes if c in snapshot},
            analyzed_news,
            factor_map=factor_map,
            forced_codes=forced_codes,
        )

    cand_snapshot = {c: snapshot[c] for c in candidate_codes if c in snapshot} or snapshot
    details = recommender.select_candidate_details(
        cand_snapshot, analyzed_news, factor_map=factor_map,
    )
    existing = [p.get("code") for p in tracker.get_open_positions()] + [
        w.get("code") for w in tracker.get_watchlist()
    ]
    qcfg = {**st, "top_n": top_n, "signal_date": str(market_date)}
    regime = None
    if str(st.get("regime_filter") or "off").strip().lower() == "slots":
        try:
            from app.services.market_regime import compute_regime, regime_slots, regime_text
            regime = compute_regime(db, market_date, int(st["regime_index_ma"]),
                                    float(st["regime_breadth_min"]))
            slots = regime_slots(regime, st)
            occ = {str(p.get("code") or "") for p in tracker.get_open_positions()} | {
                str(w.get("code") or "") for w in tracker.get_watchlist()}
            occ.discard("")
            avail = max(0, slots - len(occ))
            qcfg["top_n"] = min(int(qcfg["top_n"]), avail)
            regime.update(slots=slots, occupied=len(occ), available=avail)
            logger.info("[preopen_recs] regime %s", regime_text(regime))
        except Exception as e:
            logger.warning("[preopen_recs] regime failed, unfavorable slots: %s", e)
            qcfg["top_n"] = min(int(qcfg["top_n"]), int(st.get("regime_slots_unfavorable") or 2))

    try:
        pf = price_features(db, [d.get("code") for d in details], market_date, snapshot)
    except Exception as e:
        logger.warning("[preopen_recs] price_features failed: %s", e)
        pf = {}

    neg: Set[str] = set()
    try:
        pairs = [(d.get("code"), (d.get("info") or {}).get("name", "")) for d in details]
        neg = negative_codes_from_news(
            analyzed_news,
            [{"code": c, "name": n} for c, n in pairs],
            st["negative_news_min_score"],
        )
        if int(st.get("negative_news_veto_days") or 0) > 0:
            neg |= recent_negative_codes(
                db, pairs, market_date,
                int(st["negative_news_veto_days"]), st["negative_news_min_score"],
            )
    except Exception as e:
        logger.warning("[preopen_recs] negative veto failed: %s", e)

    if st.get("supply_chain"):
        try:
            from app.services.supply_chain import augment_candidates
            details, scneg, scst = augment_candidates(
                details, analyzed_news, snapshot, boost=bool(st.get("supply_chain_boost")),
                min_weight=float(st.get("supply_chain_min_weight") or 0.5),
                min_score=float(st["negative_news_min_score"]),
            )
            neg |= scneg
            pf.update(price_features(
                db, [d.get("code") for d in details if d.get("code") not in pf],
                market_date, snapshot,
            ))
            logger.info("[preopen_recs] supply_chain %s", scst)
        except Exception as e:
            logger.warning("[preopen_recs] supply_chain failed: %s", e)

    rec_result = quant_topn(
        details, existing_codes=existing, config=qcfg,
        factor_map=factor_map, price_features=pf, negative_codes=neg,
    )
    if regime is not None and isinstance(rec_result, dict):
        from app.services.market_regime import regime_text as _rt
        rec_result["market_regime"] = regime
        rec_result["market_view"] = _rt(regime) + "。" + str(rec_result.get("market_view") or "")
        rec_result["preopen_prior_close"] = True
        rec_result["market_data_date"] = str(market_date)

    def _mark(rec, status, *, reason="", watch_item=None):
        rec["candidate_status"] = status
        if reason:
            rec["skip_reason"] = reason
        if watch_item:
            rec["watchlist_item_id"] = watch_item.get("id", "")

    new_accepted: List[dict] = []
    run_date_str = str(run.run_date or local_today())[:10]
    for rec in rec_result.get("buy_recommendations", []) or []:
        code = rec.get("code", "")
        if not code:
            _mark(rec, "skipped_no_code", reason="缺少股票代码")
            continue
        snap_price = float((snapshot.get(code) or {}).get("price") or 0)
        if snap_price <= 0:
            _mark(rec, "skipped_missing_snapshot", reason="上一交易日收盘快照缺失")
            continue
        admission = dict(rec)
        admission["ref_price"] = snap_price
        rule_issue = candidate_automation_issue(admission, _trigger_rule_from_rec(rec))
        if rule_issue:
            _mark(rec, "skipped_invalid_trigger_rule", reason=rule_issue)
            continue
        if any(p.get("code") == code for p in tracker.get_open_positions()):
            _mark(rec, "skipped_existing_position", reason="标的已在持仓中")
            continue
        existing_watch = next(
            (w for w in tracker.get_watchlist()
             if (not bool(w.get("is_add_position"))) and w.get("code") == code),
            None,
        )
        if existing_watch is not None:
            _mark(rec, "skipped_duplicate_watchlist", reason="标的已在待触发池中",
                  watch_item=existing_watch)
            continue

        watch_item = tracker.add_to_watchlist(
            code=code, name=rec.get("name", code), ref_price=snap_price,
            reason=rec.get("reason", ""),
            target_price=rec.get("target_price", snap_price * 1.2),
            stop_loss=rec.get("stop_loss", snap_price * 0.92),
            position_size=rec.get("position_size", "轻仓5%"),
            holding_type=rec.get("holding_type", "短线≤5个交易日"),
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
        if watch_item and rec.get("entry_mode") == "pullback_ma":
            watch_item = tracker.update_watchlist_item(
                watch_item.get("id", ""), buy_price=rec.get("buy_price"),
                valid_until=rec.get("valid_until"),
                exit_plan=rec.get("exit_plan"), entry_mode="pullback_ma",
                entry_trigger_type="pullback",
                hard_stop_loss=rec.get("hard_stop_loss") or rec.get("stop_loss"),
                intraday_hard_stop_pct=rec.get("intraday_hard_stop_pct") or 0,
            ) or watch_item
        if watch_item:
            upsert_live_trigger_candidate(db, watch_item, run_id=run.id)
            _mark(rec, "accepted", watch_item=watch_item)
            new_accepted.append(dict(rec))
        else:
            _mark(rec, "skipped_duplicate_watchlist", reason="待触发池已存在该标的")

    review_result: dict = {}
    try:
        _save_recommendations(
            db, run.id, rec_result, review_result,
            rec_date=run.run_date or local_today(),
            snapshot=snapshot,
            sector_lookup=lambda code, name: _lookup_sector(db, code, name),
        )
    except Exception as e:
        logger.warning("[preopen_recs] save_recommendations failed: %s", e)

    stage_cache.set("rec_result", rec_result)
    stage_cache.set("preopen_recs", {
        "market_data_date": str(market_date),
        "accepted": [
            {"code": r.get("code"), "name": r.get("name"), "buy_price": r.get("buy_price"),
             "valid_until": r.get("valid_until"), "stop_loss": r.get("stop_loss") or r.get("hard_stop_loss")}
            for r in new_accepted
        ],
        "admission_stats": (rec_result or {}).get("admission_stats"),
        "refreshed": {
            "archived": len(refresh_info.get("archived") or []),
            "updated": len(refresh_info.get("updated") or []),
        },
        "prior_close_only": True,
    })
    stage_cache.set("market_data_date", str(market_date))

    sc = rg.scoring_hash(db, run.id)
    record_preopen_recs_guard(db, run, sc, bool(force), force_reason or "preopen_recs")

    return {
        "run_id": run.id,
        "market_data_date": str(market_date),
        "accepted": new_accepted,
        "accepted_count": len(new_accepted),
        "buy_recommendations": rec_result.get("buy_recommendations") or [],
        "admission_stats": rec_result.get("admission_stats"),
        "market_view": rec_result.get("market_view") or "",
        "refresh": {
            "archived": len(refresh_info.get("archived") or []),
            "updated": len(refresh_info.get("updated") or []),
        },
        "prior_close_only": True,
        "guard_phase": PREOPEN_RECS_PHASE,
    }


def create_preopen_run(db: Session, *, force: bool = False, force_reason: str = "") -> dict:
    """Collect since last cursor, create lean scoring task, pause. Pool update happens on submit."""
    refuse_if_not_trading_day()
    today = str(local_today())
    dup = preopen_already_done(db, today)
    if dup and not force:
        raise RuntimeError(f"今日已跑过 preopen：run {dup}；如需重跑加 --force \"原因\"")

    from app.config import settings
    from app.services.config_service import (
        get_ai_config_dict, get_news_config_dict, get_api_keys_dict,
        get_scoring_config_dict, get_notification_config_dict,
    )
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.pipeline_service import _news_collection_window
    from app.services.manual_ai_lean import prepare_manual_scoring, must_score_indices, load_focus_stocks
    from app.services.manual_ai_service import (
        TASK_PIPELINE_SCORING, create_task, mark_run_manual_waiting, build_pipeline_scoring_input,
    )
    from app.services.manual_stage_freeze import bind_manual_news
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from collectors.news_collector import NewsCollector
    from app.services.news_collection_cursor import set_last_window

    run = AnalysisRun(
        run_date=local_today(),
        status="running",
        started_at=local_now(),
        trigger=PREOPEN_TRIGGER,
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    stage_cache = StageCache(_stage_cache_path(run.id))
    if stage_cache.data:
        # SQLite may reuse a run id after a rehearsal row was removed; never let a
        # stale cache (old preopen_recs / rec_result / analyzed_news) leak in.
        import shutil, os
        stale = f"{stage_cache.path}.stale_{local_now().strftime('%Y%m%d%H%M%S')}"
        try:
            shutil.copy2(stage_cache.path, stale)
        except Exception as e:
            logger.warning("[preopen] stale cache backup failed: %s", e)
        logger.warning("[preopen] stale stage cache for run %s (keys=%s) backed up to %s and cleared",
                       run.id, list(stage_cache.data.keys()), stale)
        stage_cache.clear()
    news_window_start, news_window_end = _news_collection_window(db, run)
    logger.info("[preopen] collect window %s -> %s", news_window_start, news_window_end)
    collector = NewsCollector()
    raw_news = collector.collect(window_start=news_window_start, window_end=news_window_end)
    stage_cache.set("raw_news", raw_news)
    stage_cache.set("news_source_health", getattr(collector, "last_health", {}))
    stage_cache.set("raw_news_collected_at", time.time())
    stage_cache.set("raw_news_window_start", news_window_start.isoformat(timespec="seconds"))
    stage_cache.set("raw_news_window_end", news_window_end.isoformat(timespec="seconds"))
    stage_cache.set("preopen", True)
    try:
        set_last_window(db, news_window_start, news_window_end, run_id=run.id, note="preopen_collect")
    except Exception as e:
        logger.warning("[preopen] cursor update failed: %s", e)

    raw_news, lean_input = prepare_manual_scoring(db, run.id, raw_news, stage_cache)
    # Annotate must_score into lean input for dump/check
    if isinstance(lean_input, dict):
        focus = load_focus_stocks(db)
        # sources for must_score: lean rows already have k; also pass through
        must = must_score_indices(lean_input.get("news") or [], focus)
        lean_input["must_score"] = [{"i": i, "why": w} for i, w in sorted(must.items())]
        lean_input["mode"] = "preopen"
        # attach bsec hints on dump-like rows
        try:
            from app.services.policy_beneficiary import enrich_dump_news_row
            lean_input["news"] = [enrich_dump_news_row(r) for r in (lean_input.get("news") or [])]
        except Exception:
            pass

    task = create_task(
        db,
        TASK_PIPELINE_SCORING,
        run_id=run.id,
        input_ref={
            "stage_cache_path": stage_cache.path,
            "raw_news_count": len(raw_news),
            "lean": lean_input is not None,
            "mode": "preopen",
        },
        input_json=lean_input if lean_input is not None else build_pipeline_scoring_input(run.id, raw_news, db=db),
        dedupe_active=True,
    )
    if lean_input is None:  # same as pipeline_service: lean channel writes no freeze receipt
        try:
            bind_manual_news(stage_cache, task, run.id)
        except Exception as e:
            logger.warning("[preopen] bind_manual_news: %s", e)
    mark_run_manual_waiting(
        db, run, task,
        phase="preopen_scoring",
        message=f"盘前新闻采集完成，等待手动打分（task#{task.id}）",
        progress=25,
    )
    run.status = "paused"
    run.error_msg = json.dumps({
        "__paused__": True,
        "phase": "preopen_scoring",
        "manual_task_id": task.id,
        "at": local_now().isoformat(timespec="seconds"),
    }, ensure_ascii=False)
    db.commit()
    return {
        "run_id": run.id,
        "task_id": task.id,
        "raw_news": len(raw_news),
        "must_score": len((lean_input or {}).get("must_score") or []),
        "window_start": news_window_start.isoformat(timespec="seconds"),
        "window_end": news_window_end.isoformat(timespec="seconds"),
        "force": bool(force),
        "force_reason": force_reason or "",
    }
