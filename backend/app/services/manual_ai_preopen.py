"""Monday 08:30 pre-open policy scoring run (lightweight).

Collects news since last collection, builds a pipeline_scoring task whose
must_score is policy-class + holdings/watchlist/pending keyword hits, applies
scores on submit into the DB, pushes one DingTalk summary, and does NOT run
Phase B or consume the post-close run_guard scored/phase_b slots.

Guard key: run_guard.phase = 'preopen_scored' (per trading day).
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
from app.utils.trading_dates import is_trading_day_safe

logger = logging.getLogger(__name__)

PREOPEN_PHASE = "preopen_scored"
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


def record_preopen_guard(db: Session, run: AnalysisRun, scoring_hash: Optional[str], forced: bool = False, note: str = "") -> None:
    from app.services import run_guard as rg
    rg.record(db, run.id, str(run.run_date), PREOPEN_PHASE, rg.config_hash(db), scoring_hash, forced, note or "preopen")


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


def build_preopen_dingtalk(analyzed: List[dict], *, market_view: str = "") -> Tuple[str, str]:
    """Title + markdown body for the Monday 08:30 push. Never sends itself."""
    from app.services.policy_beneficiary import suggest_beneficiary_sectors, extract_beneficiaries_from_item
    from app.services.sentiment import is_veto

    title = "盘前政策打分（周一 08:30）"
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
    body.append("### 盘面一句")
    body.append(market_view.strip() or "（请人工补一句市场观点）")
    body.append("")
    body.append("_本消息来自盘前政策打分；不创建订单、不跑 Phase B。利空计入既有 3 日否决/离场窗口。_")
    return title, "\n".join(body)


def push_preopen_dingtalk(title: str, content: str, *, enabled: bool) -> dict:
    """Send only when enabled=True. Tests/rehearsal pass enabled=False."""
    if not enabled:
        return {"pushed": False, "reason": "no_push", "title": title, "content": content}
    from notifier.dingtalk import DingTalkNotifier
    notifier = DingTalkNotifier()
    delivered = notifier._send_markdown(title, content)
    return {"pushed": bool(delivered), "delivered": delivered, "title": title}


def create_preopen_run(db: Session, *, force: bool = False, force_reason: str = "") -> dict:
    """Collect since last cursor, create lean scoring task, pause. No Phase B."""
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
    try:
        bind_manual_news(stage_cache, db=db, run_id=run.id, task_id=task.id)
    except Exception as e:
        logger.warning("[preopen] bind_manual_news: %s", e)
    mark_run_manual_waiting(db, run.id, task.id, TASK_PIPELINE_SCORING)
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
