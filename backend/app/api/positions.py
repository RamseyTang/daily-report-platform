"""持仓 API"""

import json
from collections import Counter, defaultdict
from statistics import median
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from sqlalchemy import desc, asc

from app.config import settings, tracker_position_strategy_version
from app.database import get_db
from app.models.position import Position
from app.models.kline import StockKline
from app.models.snapshot import StockSnapshot
from app.services.market_data import newest_price, snapshot_price_info_map
from app.services.tracker_accounting_coverage import build_accounting_coverage
from app.schemas.common import ApiResponse
from app.repositories import position_repo
from app.utils.auth import require_admin

router = APIRouter(prefix="/api/positions", tags=["Positions"])


@router.get('/exit-queue')
def exit_queue():
    from app.services.daily_exit_policy import target_fill_day
    from app.utils.trading_dates import verified_trading_day
    data = position_repo.load_full()
    positions = {p['id']:p for p in data.get('open',[]) + data.get('closed',[])}
    rows = []
    for item in data.get('post_close_exit_queue',[]):
        row = dict(item)
        row['enqueued_at'] = item.get('enqueued_at')
        row['enqueued_at_status'] = 'known' if item.get('enqueued_at') else 'unknown_legacy'
        try:
            row['target_fill_day'] = item.get('target_fill_day') or target_fill_day(item['decision_date'],
                positions[item['position_id']]['entry_date'],lambda d:verified_trading_day(d)[0]).isoformat()
        except (KeyError,ValueError,TypeError) as error:
            row['target_fill_day']=None
            row['target_fill_day_error']=str(error)
        row.setdefault('awaiting_reason',None)
        row.setdefault('last_error',None)
        rows.append(row)
    return ApiResponse(data={'orders':rows,'post_close_review_failures':data.get('post_close_review_failures',[])[-100:]})


class PendingSellReplacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trigger_rule: dict
    reason: str = Field(min_length=1, max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(default=1, ge=1)
    max_active_days: int = Field(default=21, ge=1, le=60)
    dry_run: bool = True


@router.post("/pending-sells/{item_id}/replace", dependencies=[Depends(require_admin)])
def replace_pending_sell(item_id: str, body: PendingSellReplacement, db: Session = Depends(get_db)):
    _require_tracker_state(db, "版本化替换追踪待卖规则")
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.position_tracker import PositionTracker
    try:
        result = PositionTracker(normalize=False).replace_pending_sell(item_id, **body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ApiResponse(data=result)


def _require_tracker_state(db: Session, operation: str) -> dict:
    try:
        return position_repo.require_tracker_state_ready(db, operation=operation)
    except (
        position_repo.PositionStateCorruptionError,
        position_repo.PositionStateRecoveryRequiredError,
    ) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _num(value, default=None):
    try:
        if value is None or value == "":
            return default
        out = float(value)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def _performance_summary(rows: list[Position]) -> dict:
    pnls = [float(p.realized_pnl or 0) for p in rows]
    wins = [v for v in pnls if v > 0]
    losses = [v for v in pnls if v <= 0]
    contributions = [
        float(p.realized_account_contribution_pct)
        for p in rows
        if p.realized_account_contribution_pct is not None
    ]
    positive_contribution = sum(v for v in contributions if v > 0)
    negative_contribution = abs(sum(v for v in contributions if v < 0))
    without_top = list(pnls)
    if without_top:
        without_top.remove(max(without_top))
    return {
        "count": len(rows),
        "wins": len(wins),
        "win_rate": round(len(wins) / len(rows) * 100, 1) if rows else 0,
        "total_return_pct": round(sum(pnls), 2),
        "avg_return_pct": round(sum(pnls) / len(rows), 2) if rows else 0,
        "median_return_pct": round(median(pnls), 2) if pnls else 0,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
        "without_top_winner_avg_pct": (
            round(sum(without_top) / len(without_top), 2) if without_top else None
        ),
        "risk_budget_contribution_pct": round(sum(contributions), 2),
        "contribution_coverage_count": len(contributions),
        "missing_contribution_count": len(rows) - len(contributions),
        "positive_contribution_pct": round(positive_contribution, 2),
        "negative_contribution_pct": round(negative_contribution, 2),
        "contribution_profit_factor": (
            round(positive_contribution / negative_contribution, 2)
            if negative_contribution > 0 else None
        ),
    }


def _latest_snapshot_price_map(db: Session, codes) -> dict:
    return snapshot_price_info_map(db, codes)


def _position_attribution(db: Session, p: Position) -> dict:
    entry = float(p.entry_price or 0)
    start = p.entry_date
    end = p.exit_date if p.status == "closed" else p.last_updated
    if entry <= 0 or not start or not end:
        return {
            "quality": "missing",
            "mfe_pct": None,
            "mae_pct": None,
            "benchmark_return_pct": None,
            "excess_return_pct": None,
            "time_stop_warning": "",
        }

    rows = (
        db.query(StockKline)
        .filter(StockKline.code == p.code)
        .filter(StockKline.date > start, StockKline.date <= end)
        .order_by(StockKline.date.asc())
        .all()
    )
    highs = [float(r.high) for r in rows if r.high and r.high > 0]
    lows = [float(r.low) for r in rows if r.low and r.low > 0]
    last_market_date = rows[-1].date if rows else end
    observed_days = len(rows)
    quality = "daily_after_entry" if rows else "snapshot_only"
    snapshot_start = last_market_date if rows else start
    snapshots = (
        db.query(StockSnapshot)
        .filter(StockSnapshot.code == p.code)
        .filter(StockSnapshot.date > snapshot_start, StockSnapshot.date <= end)
        .filter(StockSnapshot.is_final.is_(True))
        .order_by(StockSnapshot.date.asc())
        .all()
    )
    snapshot_prices = [float(r.price) for r in snapshots if r.price and r.price > 0]
    highs.extend(snapshot_prices)
    lows.extend(snapshot_prices)
    if snapshots:
        last_market_date = snapshots[-1].date
        observed_days += len(snapshots)
        quality = "daily_high_low_mixed" if rows else "close_only"
    elif not rows:
        quality = "tracked_prices_only"

    tracked_high = float(p.highest_price or entry)
    terminal_price = float(p.exit_price or p.current_price or entry)
    high = max([entry, tracked_high, *highs])
    low = min([entry, terminal_price, *lows])
    mfe = round((high - entry) / entry * 100, 2)
    mae = round((low - entry) / entry * 100, 2)
    # Benchmark attribution must use the same entry-to-terminal interval. The
    # lifecycle-weighted realized return may contain partial exits on other dates.
    terminal_return = round((terminal_price - entry) / entry * 100, 2)

    from app.services.outcome_backfill import _benchmark_name_for_code, _benchmark_return
    benchmark_name = _benchmark_name_for_code(p.code)
    benchmark_return, benchmark_quality = _benchmark_return(db, benchmark_name, start, last_market_date)
    excess = round(terminal_return - benchmark_return, 2) if benchmark_return is not None else None
    warning = ""
    horizon = p.horizon or "medium"
    review_after = {"short": 3, "medium": 10, "long": 20}.get(horizon, 10)
    if p.status == "open" and observed_days >= review_after:
        if excess is not None and excess <= 0 and mfe < 2:
            warning = f"持有{observed_days}个交易日仍无正超额且MFE不足2%，建议复核时间止损"
        elif excess is None and observed_days >= 5 and terminal_return < 0 and mfe < 2:
            warning = f"持有{observed_days}个交易日仍未有效上涨，建议复核时间止损"

    return {
        "quality": quality,
        "mfe_pct": mfe,
        "mae_pct": mae,
        "benchmark_name": benchmark_name,
        "benchmark_return_pct": benchmark_return,
        "benchmark_quality": benchmark_quality,
        "terminal_return_pct": terminal_return,
        "excess_return_pct": excess,
        "observed_trading_days": observed_days,
        "time_stop_warning": warning,
    }


def _pos_dict(p: Position, attribution: dict | None = None) -> dict:
    notes = []
    if p.add_position_notes:
        try:
            notes = json.loads(p.add_position_notes)
        except Exception:
            pass
    return {
        "id": p.id,
        "code": p.code,
        "name": p.name,
        "sector": p.sector or "其他",
        "entry_price": p.entry_price,
        "entry_date": str(p.entry_date) if p.entry_date else "",
        "report_date": str(p.report_date) if p.report_date else "",
        "target_price": p.target_price,
        "stop_loss": p.stop_loss,
        "position_size": p.position_size,
        "holding_type": p.holding_type,
        "horizon": p.horizon or "",
        "planned_min_trading_days": p.planned_min_trading_days or 0,
        "planned_max_trading_days": p.planned_max_trading_days or 0,
        "review_interval_trading_days": p.review_interval_trading_days or 0,
        "hard_stop_loss": p.hard_stop_loss or p.stop_loss,
        "soft_stop_loss": p.soft_stop_loss or 0,
        "thesis_invalidation": p.thesis_invalidation or "",
        "max_total_position_pct": p.max_total_position_pct or 0,
        "status": p.status,
        "current_price": p.current_price,
        "current_price_at": str(p.current_price_at) if p.current_price_at else "",
        "current_price_source": p.current_price_source or "",
        "highest_price": p.highest_price,
        "unrealized_pnl": p.unrealized_pnl,
        "realized_pnl": p.realized_pnl,
        "simple_exit_pnl": p.simple_exit_pnl,
        "initial_position_pct": p.initial_position_pct,
        "closed_position_weight_pct": p.closed_position_weight_pct,
        "realized_account_contribution_pct": p.realized_account_contribution_pct,
        "performance_confidence": p.performance_confidence or "",
        "performance_basis": p.performance_basis or "",
        "evidence_level": p.evidence_level or "",
        "entry_trigger_type": p.entry_trigger_type or "",
        "strategy_version": p.strategy_version or "",
        "days_held": p.days_held,
        "reason": p.reason,           # 买入理由
        "news_title": p.news_title or "",
        "exit_price": p.exit_price,
        "exit_date": str(p.exit_date) if p.exit_date else "",
        "exit_reason": p.exit_reason or "",   # 卖出理由
        "exit_reason_category": p.exit_reason_category or "",
        "actual_trading_days": p.actual_trading_days or p.days_held or 0,
        "premature_exit": bool(p.premature_exit),
        "add_position_notes": notes,          # 加/减仓记录
        "attribution": attribution or {},
    }


@router.get("")
def get_positions(
    status: str = "open",
    page: int = 1,
    page_size: int = 20,
    sort_by: str = Query("entry_date", description="排序字段: entry_date | unrealized_pnl | realized_pnl | days_held"),
    sort_dir: str = Query("desc", description="asc | desc"),
    sector: str = Query("", description="按板块过滤，空=全部"),
    db: Session = Depends(get_db),
):
    """获取持仓列表（分页 + 排序 + 板块过滤）"""
    query = db.query(Position)
    if status != "all":
        query = query.filter(Position.status == status)
    if sector:
        query = query.filter(Position.sector == sector)

    total = query.count()

    # 排序
    sort_col_map = {
        "entry_date":     Position.entry_date,
        "unrealized_pnl": Position.unrealized_pnl,
        "realized_pnl":   Position.realized_pnl,
        "days_held":      Position.days_held,
        "current_price":  Position.current_price,
    }
    col = sort_col_map.get(sort_by, Position.entry_date)
    order = asc(col) if sort_dir == "asc" else desc(col)
    items = query.order_by(order).offset((page - 1) * page_size).limit(page_size).all()

    return ApiResponse(data={
        "items": [_pos_dict(p, _position_attribution(db, p)) for p in items],
        "total": total,
    })


@router.get("/sectors")
def get_position_sectors(status: str = "open", db: Session = Depends(get_db)):
    """
    按板块聚合持仓，返回分组摘要。

    返回格式：
    [
      { "sector": "银行", "count": 5, "avg_pnl": 3.5, "positions": [...] }
    ]
    """
    query = db.query(Position)
    if status != "all":
        query = query.filter(Position.status == status)
    all_positions = query.order_by(Position.sector, desc(Position.entry_date)).all()

    groups: dict = defaultdict(list)
    for p in all_positions:
        groups[p.sector or "其他"].append(_pos_dict(p, _position_attribution(db, p)))

    result = []
    for sector_name, pos_list in sorted(groups.items()):
        if status == "open":
            avg_pnl = round(
                sum(p["unrealized_pnl"] or 0 for p in pos_list) / len(pos_list), 2
            ) if pos_list else 0
        else:
            avg_pnl = round(
                sum(p["realized_pnl"] or 0 for p in pos_list) / len(pos_list), 2
            ) if pos_list else 0
        result.append({
            "sector": sector_name,
            "count": len(pos_list),
            "avg_pnl": avg_pnl,
            "positions": pos_list,
        })

    return ApiResponse(data=result)


@router.get("/watchlist")
def get_watchlist(db: Session = Depends(get_db)):
    """获取待买区（走 position_repo，单一数据源）

    同时返回 is_add_position / target_position_id，前端区分 "加仓待执行" vs "新建仓待执行"。
    """
    _require_tracker_state(db, "读取持仓追踪待买区")
    items = position_repo.list_watchlist(only_active=True)
    snapshot_prices = _latest_snapshot_price_map(db, [w.get("code") for w in items])
    # 用于补充加仓目标持仓的当前信息
    open_map = position_repo.open_id_index()
    result = []
    for w in items:
        is_add = w.get("is_add_position") is True or str(
            w.get("is_add_position") or ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        target_pid = w.get("target_position_id", "")
        target_pos = open_map.get(target_pid, {}) if is_add else {}
        snap = snapshot_prices.get(str(w.get("code") or "").strip(), {})
        selected_price = newest_price(
            {"price": w.get("current_price"), "as_of": w.get("current_price_at"), "source": "tracker"},
            {"price": w.get("last_trigger_price"), "as_of": w.get("last_trigger_check"), "source": "trigger_monitor"},
            ({"price": target_pos.get("current_price"), "as_of": target_pos.get("current_price_at"), "source": "tracker_position"} if is_add else None),
            snap,
        )
        current_price = selected_price.get("price")
        current_price_at = selected_price.get("as_of") or ""
        result.append({
            "id": w.get("id"),
            "code": w.get("code"),
            "name": w.get("name"),
            "ref_price": w.get("ref_price"),
            "current_price": current_price,
            "current_price_at": current_price_at,
            "current_price_source": selected_price.get("source", ""),
            "target_price": w.get("target_price"),
            "stop_loss": w.get("stop_loss"),
            "position_size": w.get("position_size"),
            "holding_type": w.get("holding_type"),
            "reason": w.get("reason"),
            "catalyst": w.get("catalyst"),
            "news_title": w.get("news_title", ""),
            "recommend_date": w.get("recommend_date", ""),
            "added_date": w.get("added_date", ""),
            "status": w.get("status", "watching"),
            # —— 加仓标记 ——
            "is_add_position": is_add,
            "target_position_id": target_pid,
            "current_position_size": target_pos.get("position_size", "") if is_add else "",
            "current_entry_price": target_pos.get("entry_price") if is_add else None,
            # —— 第二批：事件驱动语义（老 watchlist 项可能没有，前端用条件渲染 ——
            "trigger_condition":    w.get("trigger_condition", ""),
            "invalidate_condition": w.get("invalidate_condition", ""),
            "trigger_rule":         w.get("trigger_rule") or {},
            "trigger_rule_source":  (w.get("trigger_rule") or {}).get("source", "") if isinstance(w.get("trigger_rule"), dict) else "",
            "lifecycle_status":     w.get("lifecycle_status", w.get("status", "watching")),
            "lifecycle_reason":     w.get("lifecycle_reason", w.get("trigger_eval_note", "")),
            "trigger_eval_note":    w.get("trigger_eval_note", ""),
            "catalyst_eta_days":    w.get("catalyst_eta_days") or 0,
            "max_active_days":      w.get("max_active_days") or 21,
            "candidate_valid_days": w.get("candidate_valid_days") or w.get("max_active_days") or 21,
            "horizon":              w.get("horizon", ""),
            "planned_min_trading_days": w.get("planned_min_trading_days") or 0,
            "planned_max_trading_days": w.get("planned_max_trading_days") or 0,
            "review_interval_trading_days": w.get("review_interval_trading_days") or 0,
            "hard_stop_loss":       w.get("hard_stop_loss") or w.get("stop_loss") or 0,
            "soft_stop_loss":       w.get("soft_stop_loss") or 0,
            "thesis_invalidation":  w.get("thesis_invalidation", ""),
            "max_total_position_pct": w.get("max_total_position_pct") or 0,
            "requested_position_pct": w.get("requested_position_pct") or 0,
            "approved_position_pct": w.get("approved_position_pct") or 0,
            "position_adjustment_reason": w.get("position_adjustment_reason", ""),
            "evidence_level":       w.get("evidence_level", ""),
            "entry_trigger_type":   w.get("entry_trigger_type", ""),
            "strategy_version":     w.get("strategy_version", ""),
            "position_limit_warning": w.get("position_limit_warning", ""),
        })
    return ApiResponse(data=result)


from app.services.trigger_monitor import readonly_rule_evaluation


@router.get("/pending-sells")
@readonly_rule_evaluation()
def get_pending_sells(
    db: Session = Depends(get_db),
    expiry_warning_days: Annotated[int, Query(ge=0, le=60, description="Read-only warning when remaining trading days <= this value; default 1")] = 1,
):
    """严格只读展示持久化报价；不应用 pending_update，写回由分钟监控负责。"""
    _require_tracker_state(db, "读取持仓追踪待卖区")
    items = position_repo.list_pending_sells(only_pending=True)
    snapshot_prices = _latest_snapshot_price_map(db, [s.get("code") for s in items])
    # 同时返回对应持仓的额外信息
    open_map = position_repo.open_id_index()
    result = []
    for s in items:
        pos = open_map.get(s.get("position_id"), {})
        snap = snapshot_prices.get(str(s.get("code") or "").strip(), {})
        selected_price = newest_price(
            {"price": s.get("current_price"), "as_of": s.get("current_price_at"), "source": "tracker_pending_sell"},
            {"price": s.get("last_trigger_price"), "as_of": s.get("last_trigger_check"), "source": "trigger_monitor"},
            {"price": pos.get("current_price"), "as_of": pos.get("current_price_at"), "source": "tracker_position"},
            snap,
        )
        current_price = selected_price.get("price")
        current_price_at = selected_price.get("as_of") or ""
        from app.services.trigger_monitor import evaluate_pending_sell_candidate
        rule_state = evaluate_pending_sell_candidate(s, {"price": current_price, "ts": current_price_at})
        from app.services.pending_sell_lifecycle import pending_sell_lifecycle
        lifecycle = pending_sell_lifecycle(
            s, {"price": current_price, "ts": current_price_at}, warning_days=expiry_warning_days,
        )
        result.append({
            "id": s.get("id"),
            "position_id": s.get("position_id"),
            "code": s.get("code"),
            "name": s.get("name"),
            "exit_price": s.get("exit_price"),
            "exit_reason": s.get("exit_reason"),
            "urgency": s.get("urgency"),
            "added_date": s.get("added_date"),
            "entry_price": pos.get("entry_price"),
            "entry_date": pos.get("entry_date"),
            "current_price": current_price,
            "current_price_at": current_price_at,
            "current_price_source": selected_price.get("source", ""),
            "last_trigger_price": s.get("last_trigger_price"),
            "last_trigger_change_pct": s.get("last_trigger_change_pct"),
            "trigger_condition": s.get("trigger_condition", ""),
            "trigger_rule": s.get("trigger_rule"),
            "rule_version": s.get("rule_version", 1),
            "effective_at": s.get("effective_at"),
            "rule_status": rule_state.get("rule_status", "not_met"),
            "rule_status_reason": rule_state.get("reason", ""),
            "rule_lifecycle": lifecycle,
            "trigger_eval_note": s.get("trigger_eval_note", ""),
            "max_active_days": s.get("max_active_days") or 21,
            "candidate_valid_days": s.get("candidate_valid_days") or s.get("max_active_days") or 21,
            "unrealized_pnl": pos.get("unrealized_pnl"),
            "position_size": pos.get("position_size"),
            # —— 减仓标记 ——
            "is_reduce": bool(s.get("is_reduce")),
            "reduce_to": s.get("reduce_to", ""),
            "trigger_kind": s.get("trigger_kind", ""),
            "auto_stop_loss": bool(s.get("auto_stop_loss")),
            "execute_on_next_quote": (
                s.get("execute_on_next_quote") is True
                or str(s.get("execute_on_next_quote") or "").strip().lower() in {"1", "true", "yes", "on"}
            ),
            "exit_reason_category": s.get("exit_reason_category", ""),
            "early_exit_guard": bool(s.get("early_exit_guard")),
            "required_close_confirmations": s.get("required_close_confirmations") or 0,
            "exit_guard_confirm_dates": s.get("exit_guard_confirm_dates") or [],
            "actual_trading_days": s.get("actual_trading_days") or pos.get("days_held") or 0,
            "planned_min_trading_days": s.get("planned_min_trading_days") or pos.get("planned_min_trading_days") or 0,
            "last_eval": s.get("last_eval") or {},
        })
    return ApiResponse(data=result)


@router.get("/stats")
def get_stats(db: Session = Depends(get_db)):
    """获取持仓统计"""
    open_count = db.query(Position).filter(Position.status == "open").count()
    tracker_state = _require_tracker_state(db, "读取持仓追踪统计")
    closed_positions = db.query(Position).filter(Position.status == "closed").all()
    closed_count = len(closed_positions)

    pnls = [float(p.realized_pnl or 0) for p in closed_positions]
    wins = [v for v in pnls if v > 0]
    losses = [v for v in pnls if v <= 0]
    win_count = len(wins)
    total_pnl = sum(pnls)
    avg_pnl = total_pnl / closed_count if closed_count > 0 else 0
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    contributions = [
        float(p.realized_account_contribution_pct)
        for p in closed_positions
        if p.realized_account_contribution_pct is not None
    ]
    low_confidence_count = sum(
        1 for p in closed_positions if (p.performance_confidence or "") == "low"
    )
    medium_confidence_count = sum(
        1 for p in closed_positions if (p.performance_confidence or "") == "medium"
    )
    high_confidence_count = sum(
        1 for p in closed_positions if (p.performance_confidence or "") == "high"
    )
    high_rows = [p for p in closed_positions if (p.performance_confidence or "") == "high"]
    trusted_rows = [
        p for p in closed_positions
        if (p.performance_confidence or "") in {"high", "medium"}
    ]
    performance_groups = {
        "high": _performance_summary(high_rows),
        "high_medium": _performance_summary(trusted_rows),
        "all": _performance_summary(closed_positions),
    }
    expected_strategy_version = tracker_position_strategy_version()
    version_groups = defaultdict(list)
    for position in closed_positions:
        version_groups[position.strategy_version or "legacy-unknown"].append(position)
    version_cohorts = {
        version: _performance_summary(rows)
        for version, rows in sorted(version_groups.items())
    }
    qualified_closed_count = len(version_groups.get(expected_strategy_version, []))
    attributions = [_position_attribution(db, p) for p in closed_positions]
    attributed = [a for a in attributions if a.get("mfe_pct") is not None]
    benchmark_attributed = [
        a for a in attributions if a.get("benchmark_return_pct") is not None
    ]
    low_mfe = [
        (p, a) for p, a in zip(closed_positions, attributions)
        if a.get("mfe_pct") is not None and float(a["mfe_pct"]) < 2
    ]
    trade_attribution = {
        "coverage_count": len(attributed),
        "quality_counts": dict(Counter(a.get("quality") or "missing" for a in attributions)),
        "benchmark_coverage_count": len(benchmark_attributed),
        "benchmark_missing_count": len(attributions) - len(benchmark_attributed),
        "low_mfe_count": len(low_mfe),
        "low_mfe_loss_count": sum(1 for p, _ in low_mfe if float(p.realized_pnl or 0) < 0),
        "low_mfe_avg_return_pct": (
            round(sum(float(p.realized_pnl or 0) for p, _ in low_mfe) / len(low_mfe), 2)
            if low_mfe else None
        ),
    }

    open_positions = db.query(Position).filter(Position.status == "open").all()
    avg_unrealized = (
        sum(p.unrealized_pnl or 0 for p in open_positions) / len(open_positions)
        if open_positions else 0
    )

    # 待买区 & 待卖区走 position_repo（单一数据源）
    tracker_counts = position_repo.counts()
    watchlist_count = tracker_counts["watchlist_active"]
    pending_sells_count = tracker_counts["pending_sells_pending"]

    protected_categories = {"hard_stop", "thesis_invalidated", "take_profit"}
    horizon_summary = []
    for key, label in (("short", "短线1-2周"), ("medium", "中线1-3月"), ("long", "中长线3-6月")):
        rows = [p for p in closed_positions if (p.horizon or "medium") == key]
        compliant = [
            p for p in rows
            if not p.premature_exit or (p.exit_reason_category or "") in protected_categories
        ]
        horizon_summary.append({
            "horizon": key,
            "label": label,
            "closed_count": len(rows),
            "avg_actual_trading_days": round(
                sum(float(p.actual_trading_days or p.days_held or 0) for p in rows) / len(rows), 1
            ) if rows else 0,
            "avg_realized_pnl": round(
                sum(float(p.realized_pnl or 0) for p in rows) / len(rows), 2
            ) if rows else 0,
            "premature_exit_count": sum(1 for p in rows if p.premature_exit),
            "compliance_rate": round(len(compliant) / len(rows) * 100, 1) if rows else 0,
        })

    return ApiResponse(data={
        "open_count": open_count,
        "closed_count": closed_count,
        "win_rate": round(win_count / closed_count * 100, 1) if closed_count > 0 else 0,
        "total_realized_pnl": round(total_pnl, 2),
        "avg_realized_pnl": round(avg_pnl, 2),
        "median_realized_pnl": round(median(pnls), 2) if pnls else 0,
        "avg_win": round(gross_profit / len(wins), 2) if wins else 0,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0,
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else None,
        "estimated_account_contribution_pct": round(sum(contributions), 2),
        "weighted_coverage_count": len(contributions),
        "high_confidence_count": high_confidence_count,
        "medium_confidence_count": medium_confidence_count,
        "low_confidence_count": low_confidence_count,
        "performance_groups": performance_groups,
        "aggregate_scope": "all_historical_positions_including_legacy",
        "accounting_coverage": build_accounting_coverage(
            open_positions, closed_positions, tracker_state, expected_strategy_version,
        ),
        "version_cohorts": version_cohorts,
        "risk_budget": performance_groups["all"],
        "trade_attribution": trade_attribution,
        "avg_unrealized_pnl": round(avg_unrealized, 2),
        "watchlist_count": watchlist_count,
        "pending_sells_count": pending_sells_count,
        "horizon_summary": horizon_summary,
        "measurement_policy": {
            "version": settings.TRACKER_METRIC_VERSION,
            "strategy_version": expected_strategy_version,
            "cost_policy": settings.TRACKER_COST_POLICY,
            "fees_included": False,
            "slippage_included": False,
            "benchmark_policy": settings.TRACKER_BENCHMARK_POLICY,
            "return_formula": "position_weighted_gross_return_v1",
            "applies_to": "forward_positions_with_matching_strategy_version",
            "qualified_closed_count": qualified_closed_count,
            "legacy_unqualified_closed_count": closed_count - qualified_closed_count,
            "success_metric_ready": qualified_closed_count > 0,
        },
    })


@router.post("/refresh-sectors", dependencies=[Depends(require_admin)])
def refresh_sectors(
    force: bool = Query(False, description="为 true 时强制重查所有持仓（忽略缓存状态）"),
    db: Session = Depends(get_db),
):
    """
    修正持仓板块分类。

    历史 bug：老版 _lookup_sector 会把所有持仓贴成"最近一条新闻的板块"（常年变成金融）。
    此接口用 akshare 真实行业信息逐只刷新。

    - force=False（默认）：只刷 sector 为空 / 其他 / 金融 / 金融业 的
    - force=True          ：不管原值，全量刷新
    """
    from app.services.pipeline_service import (
        _get_stock_industry_with_reason, _is_suspicious_sector,
    )

    positions = db.query(Position).all()

    # 全局异常：若 >50% open 持仓共享同一板块，整批都判定为脏数据
    bulk_suspicious = False
    opens = [p for p in positions if p.status == "open"]
    if len(opens) >= 4:
        from collections import Counter
        sector_counts = Counter((p.sector or "") for p in opens)
        top_sector, top_n = sector_counts.most_common(1)[0]
        if top_sector and top_n >= max(4, len(opens) // 2 + 1):
            bulk_suspicious = True

    updated: list = []
    errors: list = []      # 查不到真实行业（akshare 失败）的记录，透出给前端诊断
    skipped = 0            # 非可疑、force=False 跳过
    unchanged = 0          # 查到了但和原值相同
    for p in positions:
        cur = (p.sector or "").strip()
        is_open = (p.status == "open")
        suspicious = (
            (is_open and bulk_suspicious)
            or _is_suspicious_sector(cur)
        )
        if not force and not suspicious:
            skipped += 1
            continue
        new_sector, err = _get_stock_industry_with_reason(p.code)
        if new_sector and new_sector != cur:
            p.sector = new_sector
            updated.append({"code": p.code, "name": p.name, "old": cur, "new": new_sector})
        elif new_sector and new_sector == cur:
            unchanged += 1
        else:
            # 查不到 → 保持原值不动，记录失败原因
            errors.append({"code": p.code, "name": p.name, "sector": cur, "reason": err or "akshare 无返回"})
    db.commit()

    return ApiResponse(data={
        "total": len(positions),
        "updated_count": len(updated),
        "unchanged_count": unchanged,
        "skipped_count": skipped,
        "error_count": len(errors),
        "bulk_suspicious_triggered": bulk_suspicious,
        "items": updated,
        "errors": errors[:30],     # 最多透出 30 条错误，避免响应体过大
    })
