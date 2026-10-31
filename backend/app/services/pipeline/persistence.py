"""各阶段结果落库（指数/快照/分析/推荐）。"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime

from sqlalchemy import and_, or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import settings
from legacy.collectors.range_52w import sanitize_52w
from app.models.analysis import AnalysisRun, AnalyzedNews, AISummary
from app.models.snapshot import StockSnapshot, DailyIndex
from app.models.stock_analysis import Recommendation
from app.models.recommendation_outcome import RecommendationOutcome

from app.services.pipeline.parsers import _parse_pub_time
from app.services.market_data import quote_metadata
from app.utils.trading_dates import (
    is_trading_day_safe,
    market_snapshot_date_for_run,
    next_trading_day_safe,
)
from app.utils.time_utils import local_today
from app.utils.quote_quality import is_trusted_quote_time_quality

logger = logging.getLogger(__name__)

# 2026-10-31：新写入的手动归因用 manual/grok；历史 manual/codex 行保持原样（含 database.py v7 迁移字面量），不做展示映射。
MANUAL_OUTCOME_MODEL_NAME = "manual/grok"
LEGACY_MANUAL_OUTCOME_MODEL_NAMES = ("manual/codex",)


def _quote_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def compose_strategy_version(
    base_version: str,
    model_name: str,
    high_threshold: float,
    mid_threshold: float,
) -> str:
    """Freeze decision and measurement assumptions into one cohort key."""
    base = str(base_version or settings.STRATEGY_VERSION or "tracker-v2").strip()
    model = str(model_name or "unknown-model").strip().replace("|", "/")
    return (
        f"{base}|{model}|h{high_threshold:g}|m{mid_threshold:g}|"
        f"{settings.TRACKER_METRIC_VERSION}|{settings.TRACKER_COST_POLICY}|"
        f"{settings.TRACKER_BENCHMARK_POLICY}"
    )[:120]


def _save_indices(db: Session, market_data: dict, target_date: date = None):
    """
    保存指数到数据库。

    AkshareCollector._get_indices() 返回的字典形如：
        {"上证指数": {"price":3280.0,"change":0.32,"volume":0,"amount":0}, ...}
    字段名用的是 `change`（百分比），不是 `change_pct`；兼容两者。
    """
    today = target_date or local_today()
    meta = quote_metadata(today, source="market_index")
    raw = market_data.get("indices", {}) or {}

    items: list = []
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        for r in raw:
            if isinstance(r, dict):
                items.append((r.get("name", ""), r))

    for name, data in items:
        if not isinstance(data, dict) or not name:
            continue
        existing = db.query(DailyIndex).filter_by(
            date=today, index_name=name
        ).first()
        if existing:
            existing.price = float(data.get("price", 0) or 0)
            existing.change_pct = float(data.get("change_pct", data.get("change", 0)) or 0)
            existing.volume = float(data.get("volume", 0) or 0)
            existing.amount = float(data.get("amount", 0) or 0)
            for key, value in meta.items():
                setattr(existing, key, value)
        else:
            db.add(DailyIndex(
                date=today,
                index_name=name,
                price=float(data.get("price", 0) or 0),
                change_pct=float(data.get("change_pct", data.get("change", 0)) or 0),
                volume=float(data.get("volume", 0) or 0),
                amount=float(data.get("amount", 0) or 0),
                **meta,
            ))
    db.commit()


def _save_snapshots(db: Session, snapshot: dict, target_date: date = None):
    """保存股票快照到数据库。"""
    today = target_date or local_today()
    default_meta = quote_metadata(today, source="market_snapshot")
    batch = []
    for code, data in snapshot.items():
        if not isinstance(data, dict):
            continue
        quote_at = _quote_datetime(data.get("quote_at"))
        captured_at = _quote_datetime(data.get("captured_at"))
        time_quality = str(data.get("time_quality") or "unknown")
        # A snapshot without an upstream market timestamp cannot establish that
        # this price belongs to the requested trading day.  Do not synthesize a
        # close timestamp here: downstream execution and outcome logic treats
        # persisted snapshots as the single trusted price source.
        if quote_at is None or not is_trusted_quote_time_quality(time_quality):
            logger.warning(
                "[snapshot] reject quote without trusted market timestamp: "
                "code=%s target_date=%s source=%s quality=%s",
                code,
                today,
                data.get("quote_source") or data.get("source") or "unknown",
                time_quality,
            )
            continue
        # Do not relabel an upstream stale quote as this run's close.  Keeping it
        # out of the target-day snapshot is safer than making a historical price
        # look tradeable for the requested day.
        if quote_at and quote_at.date() != today:
            logger.warning(
                "[snapshot] reject quote with mismatched market date: code=%s "
                "quote_at=%s target_date=%s source=%s",
                code,
                quote_at.isoformat(timespec="seconds"),
                today,
                data.get("quote_source") or data.get("source") or "unknown",
            )
            continue
        has_final = "is_final" in data
        item_meta = {
            **default_meta,
            "quote_at": quote_at,
            "captured_at": captured_at or default_meta["captured_at"],
            "source": str(data.get("quote_source") or data.get("source") or default_meta["source"]),
            "market_phase": str(data.get("market_phase") or default_meta["market_phase"]),
            "is_final": bool(data.get("is_final")) if has_final else default_meta["is_final"],
        }
        range_info = sanitize_52w(data)
        batch.append({
            "date": today, "code": code, "name": data.get("name", ""),
            "price": data.get("price", 0), "change_pct": data.get("change_pct", 0),
            "volume": data.get("volume", 0), "turnover": data.get("turnover", 0),
            "mkt_cap": data.get("mkt_cap", 0), "pe": data.get("pe", 0),
            "pb": data.get("pb", 0), "high_52w": range_info["high_52w"],
            "low_52w": range_info["low_52w"], **item_meta,
        })

    if db.get_bind().dialect.name == "sqlite":
        # SQLite defaults to 999 bind variables.  Stay below that limit while
        # preserving one transaction and one final commit for the whole batch.
        column_count = len(batch[0]) if batch else 1
        chunk_size = max(1, 900 // column_count)
        mutable_columns = tuple(
            key for key in batch[0]
            if key not in {"date", "code", "created_at", "id"}
        ) if batch else ()
        for offset in range(0, len(batch), chunk_size):
            statement = sqlite_insert(StockSnapshot).values(batch[offset:offset + chunk_size])
            statement = statement.on_conflict_do_update(
                index_elements=("date", "code"),
                set_={key: getattr(statement.excluded, key) for key in mutable_columns},
                # A final close must never be downgraded by an intraday quote.
                # ``REPLACE`` is intentionally avoided because it changes id and created_at.
                where=and_(
                    or_(
                        StockSnapshot.quote_at.is_(None),
                        statement.excluded.quote_at >= StockSnapshot.quote_at,
                    ),
                    or_(
                        StockSnapshot.is_final.is_(False),
                        statement.excluded.is_final.is_(True),
                    ),
                ),
            )
            db.execute(statement)
    else:
        # Non-SQLite engines retain a single read, with the same freshness and
        # finality guard as the SQLite conditional upsert.
        with db.no_autoflush:
            existing_by_code = {
                row.code: row
                for row in db.query(StockSnapshot).filter(StockSnapshot.date == today).all()
            }
        for item in batch:
            existing = existing_by_code.get(item["code"])
            if existing is None:
                db.add(StockSnapshot(**item))
                continue
            if (
                (existing.quote_at is None or item["quote_at"] >= existing.quote_at)
                and (not existing.is_final or item["is_final"])
            ):
                for key, value in item.items():
                    if key not in {"date", "code", "created_at", "id"}:
                        setattr(existing, key, value)
    db.commit()


def _save_analysis(db: Session, run_id: int, analyzed_news: list, summary, risks, operations):
    """保存分析结果到数据库。"""
    db.query(AnalyzedNews).filter(AnalyzedNews.run_id == run_id).delete(synchronize_session=False)
    db.query(AISummary).filter(AISummary.run_id == run_id).delete(synchronize_session=False)
    db.flush()

    from app.services.scoring_terminal import AUDIT_FIELDS
    for news in analyzed_news:
        try:
            source_count = max(1, int(news.get("source_count") or 1))
        except (TypeError, ValueError):
            source_count = 1
        db.add(AnalyzedNews(
            run_id=run_id, title=news.get("title", ""),
            content=news.get("content", ""), source=news.get("source", ""),
            source_type=news.get("source_type", ""),
            trust_level=news.get("trust_level", ""),
            merged_sources=json.dumps(news.get("merged_sources") or [], ensure_ascii=False),
            source_count=source_count,
            pub_time=_parse_pub_time(news.get("pub_time")), url=news.get("url", ""),
            score=news.get("score"), sector=news.get("sector", ""),
            scoring_metadata_json=json.dumps({key: news[key] for key in AUDIT_FIELDS if key in news}, ensure_ascii=False),
            sentiment=news.get("sentiment", ""), brief=news.get("brief", ""),
            market_direction=news.get("market_direction", ""),
            market_stance=news.get("market_stance", ""),
            facts=news.get("facts", ""), inference=news.get("inference", ""),
            core_logic=news.get("core_logic", ""), operation=news.get("operation", ""),
            risk=news.get("risk", ""),
        ))

    db.add(AISummary(
        run_id=run_id,
        summary_json=json.dumps(summary, ensure_ascii=False) if summary else "[]",
        risks_json=json.dumps(risks, ensure_ascii=False) if risks else "[]",
        operations_json=json.dumps(operations, ensure_ascii=False) if operations else "[]",
    ))
    db.commit()


def _canonical_review_records(review_result: dict) -> list[tuple[dict, str]]:
    """Return one effective review action per stock.

    ``hold_reviews`` contains the narrative assessment for every holding, even
    when the same stock also has a reduce/sell action. Persisting all three as
    independent outcomes double-counts one decision and can let a later hold row
    hide a sell signal. Keep the assessment inside the effective action payload,
    while enforcing sell > reduce > hold for outcome/statistics semantics.
    """
    groups = (
        ("sell_recommendations", "sell"),
        ("reduce_recommendations", "reduce"),
        ("hold_reviews", "hold"),
    )
    hold_by_code = {
        str(item.get("code") or "").strip(): item
        for item in (review_result.get("hold_reviews") or [])
        if isinstance(item, dict) and str(item.get("code") or "").strip()
    }
    selected: list[tuple[dict, str]] = []
    seen_codes: set[str] = set()
    for key, rec_type in groups:
        for raw in review_result.get(key, []) or []:
            if not isinstance(raw, dict):
                continue
            payload = dict(raw)
            code = str(payload.get("code") or "").strip()
            if code and code in seen_codes:
                continue
            if code:
                seen_codes.add(code)
                if rec_type != "hold" and code in hold_by_code:
                    payload.setdefault("holding_assessment", hold_by_code[code])
            selected.append((payload, rec_type))
    return selected


def _save_recommendations(
    db: Session,
    run_id: int,
    rec_result: dict,
    review_result: dict,
    *,
    rec_date: date = None,
    snapshot: dict = None,
    sector_lookup=None,
    model_name_override: str | None = None,
):
    """保存推荐到数据库，并同步写入 RecommendationOutcome 流水。

    新增（复盘闭环）：每条 buy 以及每只持仓的唯一有效动作保存后立即追加
    一行 outcome（pnl 列暂空，由 outcome_backfill 异步回填）。同一标的若同时
    有 hold 评估和 sell/reduce 动作，按 sell > reduce > hold 只保存一条动作；
    hold 评估嵌入动作 payload 的 holding_assessment，避免丢失分析上下文。
    推荐时价只从已落库的目标市场日快照读取；
    sector_lookup 是个 callable(code, name)→str，用于补全板块字段。

    向后兼容：snapshot 参数保留给既有调用方，缺少已落库快照时 outcome
    保持价格缺失，不会回退到 AI/client payload。
    """
    rec_date = rec_date or local_today()
    db.query(RecommendationOutcome).filter(
        RecommendationOutcome.run_id == run_id
    ).delete(synchronize_session=False)
    db.query(Recommendation).filter(
        Recommendation.run_id == run_id
    ).delete(synchronize_session=False)
    db.flush()

    # 一次性 flush 所有 Recommendation 拿到自增主键，再批量写 outcome
    pending_outcomes = []  # (rec_obj, payload, rec_type, reduce_target)

    for rec in rec_result.get("buy_recommendations", []):
        obj = Recommendation(
            run_id=run_id, rec_type="buy",
            code=rec.get("code", ""), name=rec.get("name", ""),
            rec_json=json.dumps(rec, ensure_ascii=False),
        )
        db.add(obj)
        pending_outcomes.append((obj, rec, "buy"))
    for rec, rec_type in _canonical_review_records(review_result):
        obj = Recommendation(
            run_id=run_id, rec_type=rec_type,
            code=rec.get("code", ""), name=rec.get("name", ""),
            rec_json=json.dumps(rec, ensure_ascii=False),
        )
        db.add(obj)
        pending_outcomes.append((obj, rec, rec_type))

    # 先 flush 拿主键
    db.flush()

    # ── 同步写 outcome 流水 ──
    try:
        _save_outcomes(db, pending_outcomes, run_id=run_id, rec_date=rec_date,
                       snapshot=snapshot, sector_lookup=sector_lookup,
                       model_name_override=model_name_override)
    except Exception as e:
        # outcome 写入失败不影响主推荐落库（核心功能优先）
        logger.warning(f"[outcome] 写入失败（不影响推荐保存）: {type(e).__name__} {e}")

    db.commit()


def _save_outcomes(
    db: Session,
    pending: list,
    *,
    run_id: int,
    rec_date: date,
    snapshot: dict,
    sector_lookup,
    model_name_override: str | None = None,
):
    """根据 pending 列表落 outcome 流水。"""
    # 读取当时配置快照（模型/阈值），失败容忍
    model_name = (model_name_override or "").strip()
    high_th = mid_th = 0.0
    try:
        from app.utils.legacy_bridge import init_legacy_path
        init_legacy_path()
        import config as legacy_config
        if not model_name:
            model_name = getattr(legacy_config, "MODEL_NAME", "") or ""
        high_th    = float(getattr(legacy_config, "HIGH_VALUE_THRESHOLD", 0) or 0)
        mid_th     = float(getattr(legacy_config, "MID_VALUE_THRESHOLD", 0) or 0)
    except Exception:
        pass

    run = db.query(AnalysisRun).filter(AnalysisRun.id == run_id).first()
    market_data_date = market_snapshot_date_for_run(run) or rec_date
    effective_date = rec_date if is_trading_day_safe(rec_date) else next_trading_day_safe(rec_date)
    base_strategy_version = (
        str(getattr(run, "strategy_version", "") or "").strip()
        or settings.STRATEGY_VERSION
    )
    if run and not run.strategy_version:
        run.strategy_version = base_strategy_version
    strategy_version = compose_strategy_version(
        base_strategy_version,
        model_name,
        high_th,
        mid_th,
    )

    def target_snapshot_price(code: str) -> float | None:
        if not code:
            return None
        row = (
            db.query(StockSnapshot.price)
              .filter(StockSnapshot.date == market_data_date, StockSnapshot.code == code)
              .first()
        )
        if not row or row[0] is None:
            return None
        try:
            price = float(row[0])
        except (TypeError, ValueError):
            return None
        return price if price > 0 else None

    for rec_obj, payload, rec_type in pending:
        code = rec_obj.code or ""
        # The passed stage-cache dict is not evidence by itself: it may be stale
        # or have failed persistence.  Only the target-day DB snapshot may set
        # the outcome basis; AI/client entry_price and exit_price never may.
        entry_price = target_snapshot_price(code)
        missing_snapshot = entry_price is None
        sector = ""
        if sector_lookup and code:
            try:
                sector = sector_lookup(code, payload.get("name", "")) or ""
            except Exception:
                sector = ""

        # related_news / catalyst 提取关键词作信号源归因（粗粒度）
        kws = []
        for k in ("related_news", "catalyst", "reason"):
            v = payload.get(k)
            if isinstance(v, str) and v.strip():
                kws.append(v.strip()[:60])
        source_keywords = " | ".join(kws)[:200]

        candidate_status = str(payload.get("candidate_status") or "").strip()
        skip_reason = str(payload.get("skip_reason") or "").strip()
        watchlist_item_id = str(payload.get("watchlist_item_id") or "").strip() or None
        position_id = str(payload.get("position_id") or "").strip() or None
        try:
            live_candidate_id = int(payload.get("live_candidate_id") or 0) or None
        except (TypeError, ValueError):
            live_candidate_id = None

        if rec_type == "buy":
            if candidate_status == "accepted":
                execution_status = "pending"
                execution_source = "tracker_trigger_pool"
                note = "pending_execution: buy 推荐已进入待触发池，真实建仓前不计算交易盈亏"
            else:
                candidate_status = candidate_status or "skipped_unaccepted"
                execution_status = "skipped"
                execution_source = "tracker_trigger_pool"
                note = f"skipped_execution: {skip_reason or candidate_status}"
        else:
            candidate_status = "signal"
            execution_status = "signal"
            execution_source = "signal_review"
            note = None

        if missing_snapshot:
            missing_note = f"missing_target_snapshot: {code or 'unknown'} @ {market_data_date}"
            note = f"{note}; {missing_note}" if note else missing_note

        db.add(RecommendationOutcome(
            rec_id=rec_obj.id,
            run_id=run_id,
            code=code,
            name=rec_obj.name or "",
            rec_type=rec_type,
            rec_date=rec_date,
            market_data_date=market_data_date,
            effective_date=effective_date,
            evaluation_price_source=(
                "missing_target_snapshot" if missing_snapshot
                else "signal_snapshot" if effective_date == rec_date else "next_session_pending"
            ),
            entry_price=entry_price,
            target_price=float(payload.get("target_price") or 0) or None,
            stop_loss=float(payload.get("stop_loss") or 0) or None,
            sector=sector,
            holding_type=payload.get("holding_type") or "",
            execution_status=execution_status,
            execution_source=execution_source,
            candidate_status=candidate_status,
            skip_reason=skip_reason or None,
            watchlist_item_id=watchlist_item_id,
            position_id=position_id,
            live_candidate_id=live_candidate_id,
            live_execution_status="pending" if live_candidate_id else None,
            live_execution_source="live_trigger_pool" if live_candidate_id else None,
            note=note,
            model_name=model_name,
            high_threshold=high_th or None,
            mid_threshold=mid_th or None,
            strategy_version=strategy_version,
            source_keywords=source_keywords,
            envelope_source="snapshot_close",
        ))
