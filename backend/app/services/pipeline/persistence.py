"""各阶段结果落库（指数/快照/分析/推荐）。"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.models.analysis import AnalyzedNews, AISummary
from app.models.snapshot import StockSnapshot, DailyIndex
from app.models.stock_analysis import Recommendation
from app.models.recommendation_outcome import RecommendationOutcome

from app.services.pipeline.parsers import _parse_pub_time

logger = logging.getLogger(__name__)

MANUAL_OUTCOME_MODEL_NAME = "manual/codex"


def _save_indices(db: Session, market_data: dict, target_date: date = None):
    """
    保存指数到数据库。

    AkshareCollector._get_indices() 返回的字典形如：
        {"上证指数": {"price":3280.0,"change":0.32,"volume":0,"amount":0}, ...}
    字段名用的是 `change`（百分比），不是 `change_pct`；兼容两者。
    """
    today = target_date or date.today()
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
        else:
            db.add(DailyIndex(
                date=today,
                index_name=name,
                price=float(data.get("price", 0) or 0),
                change_pct=float(data.get("change_pct", data.get("change", 0)) or 0),
                volume=float(data.get("volume", 0) or 0),
                amount=float(data.get("amount", 0) or 0),
            ))
    db.commit()


def _save_snapshots(db: Session, snapshot: dict, target_date: date = None):
    """保存股票快照到数据库。"""
    today = target_date or date.today()
    batch = []
    for code, data in snapshot.items():
        batch.append(StockSnapshot(
            date=today, code=code, name=data.get("name", ""),
            price=data.get("price", 0), change_pct=data.get("change_pct", 0),
            volume=data.get("volume", 0), turnover=data.get("turnover", 0),
            mkt_cap=data.get("mkt_cap", 0), pe=data.get("pe", 0),
            pb=data.get("pb", 0), high_52w=data.get("high_52w", 0),
            low_52w=data.get("low_52w", 0),
        ))
    for item in batch:
        existing = db.query(StockSnapshot).filter_by(date=today, code=item.code).first()
        if existing:
            existing.name = item.name
            existing.price = item.price
            existing.change_pct = item.change_pct
            existing.volume = item.volume
            existing.turnover = item.turnover
            existing.mkt_cap = item.mkt_cap
            existing.pe = item.pe
            existing.pb = item.pb
            existing.high_52w = item.high_52w
            existing.low_52w = item.low_52w
        else:
            db.add(item)
    db.commit()


def _save_analysis(db: Session, run_id: int, analyzed_news: list, summary, risks, operations):
    """保存分析结果到数据库。"""
    for news in analyzed_news:
        db.add(AnalyzedNews(
            run_id=run_id, title=news.get("title", ""),
            content=news.get("content", ""), source=news.get("source", ""),
            pub_time=_parse_pub_time(news.get("pub_time")), url=news.get("url", ""),
            score=news.get("score", 0), sector=news.get("sector", ""),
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

    新增（复盘闭环）：每条 buy / sell / reduce / hold 推荐保存后立即追加
    一行 outcome（pnl 列暂空，由 outcome_backfill 异步回填）。
    传入 snapshot 用于补全 entry_price（推荐时价快照）；
    sector_lookup 是个 callable(code, name)→str，用于补全板块字段。

    向后兼容：snapshot 和 sector_lookup 均可省略，省略时 outcome 仅记录基础字段。
    """
    rec_date = rec_date or date.today()
    snapshot = snapshot or {}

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
    for rec in review_result.get("sell_recommendations", []):
        obj = Recommendation(
            run_id=run_id, rec_type="sell",
            code=rec.get("code", ""), name=rec.get("name", ""),
            rec_json=json.dumps(rec, ensure_ascii=False),
        )
        db.add(obj)
        pending_outcomes.append((obj, rec, "sell"))
    for rec in review_result.get("reduce_recommendations", []):
        obj = Recommendation(
            run_id=run_id, rec_type="reduce",
            code=rec.get("code", ""), name=rec.get("name", ""),
            rec_json=json.dumps(rec, ensure_ascii=False),
        )
        db.add(obj)
        pending_outcomes.append((obj, rec, "reduce"))
    for rec in review_result.get("hold_reviews", []):
        obj = Recommendation(
            run_id=run_id, rec_type="hold",
            code=rec.get("code", ""), name=rec.get("name", ""),
            rec_json=json.dumps(rec, ensure_ascii=False),
        )
        db.add(obj)
        pending_outcomes.append((obj, rec, "hold"))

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

    for rec_obj, payload, rec_type in pending:
        code = rec_obj.code or ""
        # entry_price 优先用 snapshot 真实当日价；fallback 到 AI 给的 entry_price
        snap = snapshot.get(code, {}) if snapshot else {}
        entry_price = (
            float(snap.get("price") or 0)
            or float(payload.get("entry_price") or payload.get("exit_price") or 0)
        )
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

        db.add(RecommendationOutcome(
            rec_id=rec_obj.id,
            run_id=run_id,
            code=code,
            name=rec_obj.name or "",
            rec_type=rec_type,
            rec_date=rec_date,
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
            note=note,
            model_name=model_name,
            high_threshold=high_th or None,
            mid_threshold=mid_th or None,
            source_keywords=source_keywords,
        ))
