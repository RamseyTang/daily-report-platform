"""持仓 API"""

import json
from collections import defaultdict
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import desc, asc

from app.database import get_db
from app.models.position import Position
from app.models.snapshot import StockSnapshot
from app.schemas.common import ApiResponse
from app.repositories import position_repo
from app.utils.auth import require_admin

router = APIRouter(prefix="/api/positions", tags=["Positions"])


def _num(value, default=None):
    try:
        if value is None or value == "":
            return default
        out = float(value)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def _latest_snapshot_price_map(db: Session, codes) -> dict:
    clean_codes = sorted({str(c or "").strip() for c in codes if str(c or "").strip()})
    if not clean_codes:
        return {}
    rows = (
        db.query(StockSnapshot)
        .filter(
            StockSnapshot.code.in_(clean_codes),
            StockSnapshot.price.isnot(None),
            StockSnapshot.price > 0,
        )
        .order_by(StockSnapshot.code.asc(), desc(StockSnapshot.date))
        .all()
    )
    result = {}
    for row in rows:
        if row.code not in result:
            result[row.code] = {
                "price": float(row.price or 0),
                "at": str(row.date) if row.date else "",
            }
    return result


def _pos_dict(p: Position) -> dict:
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
        "status": p.status,
        "current_price": p.current_price,
        "highest_price": p.highest_price,
        "unrealized_pnl": p.unrealized_pnl,
        "realized_pnl": p.realized_pnl,
        "days_held": p.days_held,
        "reason": p.reason,           # 买入理由
        "news_title": p.news_title or "",
        "exit_price": p.exit_price,
        "exit_date": str(p.exit_date) if p.exit_date else "",
        "exit_reason": p.exit_reason or "",   # 卖出理由
        "add_position_notes": notes,          # 加/减仓记录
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

    return ApiResponse(data={"items": [_pos_dict(p) for p in items], "total": total})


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
        groups[p.sector or "其他"].append(_pos_dict(p))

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
    items = position_repo.list_watchlist(only_active=True)
    snapshot_prices = _latest_snapshot_price_map(db, [w.get("code") for w in items])
    # 用于补充加仓目标持仓的当前信息
    open_map = position_repo.open_id_index()
    result = []
    for w in items:
        is_add = bool(w.get("is_add_position"))
        target_pid = w.get("target_position_id", "")
        target_pos = open_map.get(target_pid, {}) if is_add else {}
        snap = snapshot_prices.get(str(w.get("code") or "").strip(), {})
        current_price = (
            _num(w.get("current_price"))
            or _num(w.get("last_trigger_price"))
            or (_num(target_pos.get("current_price")) if is_add else None)
            or _num(snap.get("price"))
        )
        current_price_at = (
            w.get("current_price_at")
            or w.get("last_trigger_check")
            or (snap.get("at") if current_price else "")
            or ""
        )
        result.append({
            "id": w.get("id"),
            "code": w.get("code"),
            "name": w.get("name"),
            "ref_price": w.get("ref_price"),
            "current_price": current_price,
            "current_price_at": current_price_at,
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
        })
    return ApiResponse(data=result)


@router.get("/pending-sells")
def get_pending_sells(db: Session = Depends(get_db)):
    """获取待卖区（卖出/减仓建议，等待盘中分钟监控触发执行）"""
    items = position_repo.list_pending_sells(only_pending=True)
    snapshot_prices = _latest_snapshot_price_map(db, [s.get("code") for s in items])
    # 同时返回对应持仓的额外信息
    open_map = position_repo.open_id_index()
    result = []
    for s in items:
        pos = open_map.get(s.get("position_id"), {})
        snap = snapshot_prices.get(str(s.get("code") or "").strip(), {})
        current_price = (
            _num(s.get("current_price"))
            or _num(s.get("last_trigger_price"))
            or _num(pos.get("current_price"))
            or _num(snap.get("price"))
        )
        current_price_at = (
            s.get("current_price_at")
            or s.get("last_trigger_check")
            or (snap.get("at") if current_price else "")
            or ""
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
            "last_trigger_price": s.get("last_trigger_price"),
            "last_trigger_change_pct": s.get("last_trigger_change_pct"),
            "trigger_condition": s.get("trigger_condition", ""),
            "trigger_eval_note": s.get("trigger_eval_note", ""),
            "max_active_days": s.get("max_active_days") or 21,
            "unrealized_pnl": pos.get("unrealized_pnl"),
            "position_size": pos.get("position_size"),
            # —— 减仓标记 ——
            "is_reduce": bool(s.get("is_reduce")),
            "reduce_to": s.get("reduce_to", ""),
            "trigger_kind": s.get("trigger_kind", ""),
            "auto_stop_loss": bool(s.get("auto_stop_loss")),
        })
    return ApiResponse(data=result)


@router.get("/stats")
def get_stats(db: Session = Depends(get_db)):
    """获取持仓统计"""
    open_count = db.query(Position).filter(Position.status == "open").count()
    closed_positions = db.query(Position).filter(Position.status == "closed").all()
    closed_count = len(closed_positions)

    win_count = sum(1 for p in closed_positions if (p.realized_pnl or 0) > 0)
    total_pnl = sum(p.realized_pnl or 0 for p in closed_positions)
    avg_pnl = total_pnl / closed_count if closed_count > 0 else 0

    open_positions = db.query(Position).filter(Position.status == "open").all()
    avg_unrealized = (
        sum(p.unrealized_pnl or 0 for p in open_positions) / len(open_positions)
        if open_positions else 0
    )

    # 待买区 & 待卖区走 position_repo（单一数据源）
    tracker_counts = position_repo.counts()
    watchlist_count = tracker_counts["watchlist_active"]
    pending_sells_count = tracker_counts["pending_sells_pending"]

    return ApiResponse(data={
        "open_count": open_count,
        "closed_count": closed_count,
        "win_rate": round(win_count / closed_count * 100, 1) if closed_count > 0 else 0,
        "total_realized_pnl": round(total_pnl, 2),
        "avg_realized_pnl": round(avg_pnl, 2),
        "avg_unrealized_pnl": round(avg_unrealized, 2),
        "watchlist_count": watchlist_count,
        "pending_sells_count": pending_sells_count,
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
