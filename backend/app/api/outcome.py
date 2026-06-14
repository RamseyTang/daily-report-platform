"""推荐结果复盘 API（命中率 / 平均收益 / 归因）"""

import json
import logging
from datetime import date, timedelta
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, case, distinct

from app.database import get_db
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.stock_analysis import Recommendation
from app.schemas.common import ApiResponse

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/outcome", tags=["Outcome"])


def _avg_round(value, digits: int = 2):
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _summary_query(db: Session, days: int, rec_type: str = None):
    """构造一个聚合查询：返回 count / 各窗口 avg / 命中率 等指标。
    rec_type=None 时不限制类型；命中率仅对 buy 有意义。
    """
    cutoff = date.today() - timedelta(days=days)
    q = db.query(
        func.count(RecommendationOutcome.id).label("total"),
        func.count(RecommendationOutcome.pnl_10d).label("done_10d"),
        func.sum(case((RecommendationOutcome.execution_status == "pending", 1), else_=0)).label("pending"),
        func.avg(RecommendationOutcome.pnl_1d).label("avg_1d"),
        func.avg(RecommendationOutcome.pnl_3d).label("avg_3d"),
        func.avg(RecommendationOutcome.pnl_5d).label("avg_5d"),
        func.avg(RecommendationOutcome.pnl_10d).label("avg_10d"),
        # 各窗口 "盈" 的计数（pnl > 0）
        func.sum(case((RecommendationOutcome.pnl_1d > 0, 1), else_=0)).label("win_1d"),
        func.sum(case((RecommendationOutcome.pnl_3d > 0, 1), else_=0)).label("win_3d"),
        func.sum(case((RecommendationOutcome.pnl_5d > 0, 1), else_=0)).label("win_5d"),
        func.sum(case((RecommendationOutcome.pnl_10d > 0, 1), else_=0)).label("win_10d"),
        # 各窗口 "已回填"（非空）的计数，用于胜率分母
        func.count(RecommendationOutcome.pnl_1d).label("done_1d"),
        func.count(RecommendationOutcome.pnl_3d).label("done_3d"),
        func.count(RecommendationOutcome.pnl_5d).label("done_5d"),
        # 命中目标价 / 触发止损 (10 日窗口内）
        func.sum(case((RecommendationOutcome.hit_target == True, 1), else_=0)).label("hit_target"),
        func.sum(case((RecommendationOutcome.hit_stop == True, 1), else_=0)).label("hit_stop"),
        func.avg(RecommendationOutcome.max_gain_pct).label("avg_max_gain"),
        func.avg(RecommendationOutcome.max_loss_pct).label("avg_max_loss"),
    ).filter(RecommendationOutcome.rec_date >= cutoff)

    if rec_type:
        q = q.filter(RecommendationOutcome.rec_type == rec_type)
    return q.one()


def _row_to_dict(row, label: str):
    """把聚合查询的一行转成扁平 dict。"""
    def winrate(wins, done):
        if not done or done == 0:
            return None
        return round(float(wins) / float(done) * 100.0, 1)

    total    = int(row.total or 0)
    done_10  = int(row.done_10d or 0)
    return {
        "label":      label,
        "total":      total,
        "done_10d":   done_10,
        "pending":    int(getattr(row, "pending", 0) or 0),
        "avg_pnl": {
            "1d":  _avg_round(row.avg_1d),
            "3d":  _avg_round(row.avg_3d),
            "5d":  _avg_round(row.avg_5d),
            "10d": _avg_round(row.avg_10d),
        },
        "win_rate": {
            "1d":  winrate(row.win_1d,  row.done_1d),
            "3d":  winrate(row.win_3d,  row.done_3d),
            "5d":  winrate(row.win_5d,  row.done_5d),
            "10d": winrate(row.win_10d, done_10),
        },
        "hit_target":   int(row.hit_target or 0),
        "hit_stop":     int(row.hit_stop   or 0),
        "hit_target_rate": winrate(row.hit_target, done_10),
        "hit_stop_rate":   winrate(row.hit_stop,   done_10),
        "avg_max_gain": _avg_round(row.avg_max_gain),
        "avg_max_loss": _avg_round(row.avg_max_loss),
    }


@router.get("/summary")
def get_summary(
    days: int = Query(30, ge=1, le=365, description="时间窗口（天）"),
    db: Session = Depends(get_db),
):
    """复盘核心指标：总体 + 按 rec_type 拆分。"""
    overall = _row_to_dict(_summary_query(db, days), "overall")
    types = ["buy", "sell", "reduce", "hold"]
    by_type = [_row_to_dict(_summary_query(db, days, t), t) for t in types]

    return ApiResponse(data={
        "days": days,
        "overall": overall,
        "by_type": by_type,
    })


@router.get("/by-sector")
def get_by_sector(
    days: int = Query(30, ge=1, le=365),
    rec_type: str = Query("buy", description="buy / sell / reduce / hold / all"),
    db: Session = Depends(get_db),
):
    """板块归因：按 sector 聚合的命中率 + 平均收益。仅看已回填 pnl_10d 的样本。"""
    cutoff = date.today() - timedelta(days=days)
    q = (
        db.query(
            RecommendationOutcome.sector,
            func.count(RecommendationOutcome.id).label("total"),
            func.sum(case((RecommendationOutcome.execution_status == "pending", 1), else_=0)).label("pending"),
            func.avg(RecommendationOutcome.pnl_10d).label("avg_10d"),
            func.sum(case((RecommendationOutcome.pnl_10d > 0, 1), else_=0)).label("wins_10d"),
            func.count(RecommendationOutcome.pnl_10d).label("done_10d"),
        )
        .filter(RecommendationOutcome.rec_date >= cutoff)
        .filter(RecommendationOutcome.sector.isnot(None))
        .filter(RecommendationOutcome.sector != "")
        .group_by(RecommendationOutcome.sector)
    )
    if rec_type and rec_type != "all":
        q = q.filter(RecommendationOutcome.rec_type == rec_type)
    rows = q.order_by(func.count(RecommendationOutcome.id).desc()).all()

    items = []
    for r in rows:
        done = int(r.done_10d or 0)
        wins = int(r.wins_10d or 0)
        items.append({
            "sector": r.sector,
            "total":  int(r.total or 0),
            "pending": int(r.pending or 0),
            "done_10d": done,
            "avg_pnl_10d": _avg_round(r.avg_10d),
            "win_rate_10d": round(wins / done * 100.0, 1) if done else None,
        })
    return ApiResponse(data={"days": days, "rec_type": rec_type, "items": items})


@router.get("/by-model")
def get_by_model(
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
):
    """模型归因：按 model_name 聚合（含模型 / 阈值变更前后表现对比）。"""
    cutoff = date.today() - timedelta(days=days)
    rows = (
        db.query(
            RecommendationOutcome.model_name,
            RecommendationOutcome.high_threshold,
            func.count(RecommendationOutcome.id).label("total"),
            func.sum(case((RecommendationOutcome.execution_status == "pending", 1), else_=0)).label("pending"),
            func.avg(RecommendationOutcome.pnl_10d).label("avg_10d"),
            func.sum(case((RecommendationOutcome.pnl_10d > 0, 1), else_=0)).label("wins_10d"),
            func.count(RecommendationOutcome.pnl_10d).label("done_10d"),
        )
        .filter(RecommendationOutcome.rec_date >= cutoff)
        .group_by(RecommendationOutcome.model_name, RecommendationOutcome.high_threshold)
        .all()
    )

    items = []
    for r in rows:
        done = int(r.done_10d or 0)
        wins = int(r.wins_10d or 0)
        items.append({
            "model_name":     r.model_name or "",
            "high_threshold": r.high_threshold,
            "total":          int(r.total or 0),
            "pending":        int(r.pending or 0),
            "done_10d":       done,
            "avg_pnl_10d":    _avg_round(r.avg_10d),
            "win_rate_10d":   round(wins / done * 100.0, 1) if done else None,
        })
    return ApiResponse(data={"days": days, "items": items})


@router.get("/recent")
def get_recent(
    days: int = Query(30, ge=1, le=365),
    rec_type: str = Query("buy"),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """最近 N 条 outcome 明细，便于排查个例。"""
    cutoff = date.today() - timedelta(days=days)
    q = (
        db.query(RecommendationOutcome)
          .filter(RecommendationOutcome.rec_date >= cutoff)
    )
    if rec_type and rec_type != "all":
        q = q.filter(RecommendationOutcome.rec_type == rec_type)
    rows = q.order_by(RecommendationOutcome.rec_date.desc(),
                       RecommendationOutcome.id.desc()).limit(limit).all()

    return ApiResponse(data=[{
        "id":           o.id,
        "rec_id":       o.rec_id,
        "rec_date":     str(o.rec_date) if o.rec_date else "",
        "code":         o.code,
        "name":         o.name,
        "rec_type":     o.rec_type,
        "sector":       o.sector,
        "entry_price":  o.entry_price,
        "execution_status": o.execution_status or ("pending" if o.rec_type == "buy" else "signal"),
        "execution_date": str(o.execution_date) if o.execution_date else "",
        "execution_price": o.execution_price,
        "execution_source": o.execution_source or "",
        "candidate_status": o.candidate_status or "",
        "skip_reason": o.skip_reason or "",
        "watchlist_item_id": o.watchlist_item_id or "",
        "position_id": o.position_id or "",
        "live_candidate_id": o.live_candidate_id,
        "live_trade_id": o.live_trade_id,
        "target_price": o.target_price,
        "stop_loss":    o.stop_loss,
        "pnl_1d":       o.pnl_1d,
        "pnl_3d":       o.pnl_3d,
        "pnl_5d":       o.pnl_5d,
        "pnl_10d":      o.pnl_10d,
        "max_gain":     o.max_gain_pct,
        "max_loss":     o.max_loss_pct,
        "hit_target":   bool(o.hit_target),
        "hit_stop":     bool(o.hit_stop),
        "model_name":   o.model_name,
        "note":         o.note,
    } for o in rows])


# ──────────────────────────────────────────────────────────
# 持仓追踪推荐复盘（hold/reduce/sell 联合视图）
# ──────────────────────────────────────────────────────────
def _extract_action_reason(rec_json: str, rec_type: str) -> tuple:
    """从 Recommendation.rec_json 取 AI 当时的 action + 主要理由文字。
    不同 rec_type 字段名不一样，做一次归一化。"""
    if not rec_json:
        return "", ""
    try:
        payload = json.loads(rec_json)
    except Exception:
        return "", ""
    if not isinstance(payload, dict):
        return "", ""

    action = payload.get("action") or ""
    # 按优先级取理由文字
    if rec_type == "hold":
        reason = (
            payload.get("logic_reason") or payload.get("suggestion")
            or payload.get("news_impact") or ""
        )
    elif rec_type == "reduce":
        reason = (
            payload.get("reduce_reason") or payload.get("suggestion") or ""
        )
    elif rec_type == "sell":
        reason = (
            payload.get("exit_reason") or payload.get("loss_analysis") or ""
        )
    else:
        reason = (
            payload.get("logic_reason") or payload.get("reduce_reason")
            or payload.get("exit_reason") or payload.get("suggestion") or ""
        )
    return action, str(reason)[:200]


@router.get("/review-history")
def get_review_history(
    days: int = Query(30, ge=1, le=365),
    rec_type: str = Query("all", description="all / hold / reduce / sell"),
    limit: int = Query(80, ge=1, le=500),
    aggregate: bool = Query(True, description="True=按 code+类型 去重聚合（推荐）；False=每条流水"),
    db: Session = Depends(get_db),
):
    """持仓追踪推荐复盘。

    重要语义：每次 pipeline 跑 review_positions 都会对每只持仓重新评估并落一条
    Recommendation+Outcome 流水——所以**同一只股票会出现多次**（如长江电力被 hold
    13 次代表 13 次评估都说"继续持有"）。

    aggregate=True（默认）：
      按 (code, rec_type) 去重，每只股票一行，显示：
        - 最近一次推荐的日期/AI理由/价格
        - 历史评估次数 (eval_count)
        - 平均 pnl_1d/5d/10d
        - 最近一次的具体 pnl
      这才是用户视角："67 只持仓 → 应该看到 67 行左右"

    aggregate=False：
      每条流水独立展示（原行为，便于看同一只股票在不同时间点的判断变化）

    type_summary 返回两组指标：
        total_records / unique_codes，分别对应"流水视角"和"标的视角"
    """
    cutoff = date.today() - timedelta(days=days)
    valid_types = ("hold", "reduce", "sell")
    types = list(valid_types) if rec_type == "all" else [rec_type] if rec_type in valid_types else list(valid_types)

    base = (
        db.query(RecommendationOutcome, Recommendation)
          .outerjoin(Recommendation, RecommendationOutcome.rec_id == Recommendation.id)
          .filter(RecommendationOutcome.rec_date >= cutoff)
          .filter(RecommendationOutcome.rec_type.in_(types))
          .order_by(RecommendationOutcome.rec_date.desc(),
                     RecommendationOutcome.id.desc())
    )

    # 拿一段足够大的窗口做聚合（聚合后一行/标的，limit 才有意义）
    raw_rows = base.limit(2000 if aggregate else limit).all()

    # 平铺：每条流水
    flat = []
    for oc, rec in raw_rows:
        action_text, reason_text = _extract_action_reason(
            rec.rec_json if rec else "", oc.rec_type
        )
        flat.append({
            "id":            oc.id,
            "rec_id":        oc.rec_id,
            "rec_date":      str(oc.rec_date) if oc.rec_date else "",
            "code":          oc.code,
            "name":          oc.name,
            "rec_type":      oc.rec_type,
            "action":        action_text,
            "reason":        reason_text,
            "sector":        oc.sector,
            "entry_price":   oc.entry_price,
            "target_price":  oc.target_price,
            "stop_loss":     oc.stop_loss,
            "pnl_1d":        oc.pnl_1d,
            "pnl_3d":        oc.pnl_3d,
            "pnl_5d":        oc.pnl_5d,
            "pnl_10d":       oc.pnl_10d,
            "max_gain":      oc.max_gain_pct,
            "max_loss":      oc.max_loss_pct,
            "hit_target":    bool(oc.hit_target),
            "hit_stop":      bool(oc.hit_stop),
        })

    if aggregate:
        # 按 (code, rec_type) 聚合：每组取最近一条作为"主"，附带历史平均
        groups: dict = {}
        for it in flat:
            key = (it["code"], it["rec_type"])
            g = groups.setdefault(key, {
                "code":      it["code"],
                "name":      it["name"],
                "rec_type":  it["rec_type"],
                "sector":    it["sector"],
                "latest":    None,        # 最近一条流水（rec_date 最大）
                "eval_count":  0,         # 评估次数
                "pnl_1d_list":  [],
                "pnl_5d_list":  [],
                "pnl_10d_list": [],
                "any_hit_target": False,
                "any_hit_stop":   False,
            })
            g["eval_count"] += 1
            if it["pnl_1d"]  is not None: g["pnl_1d_list"].append(it["pnl_1d"])
            if it["pnl_5d"]  is not None: g["pnl_5d_list"].append(it["pnl_5d"])
            if it["pnl_10d"] is not None: g["pnl_10d_list"].append(it["pnl_10d"])
            if it["hit_target"]: g["any_hit_target"] = True
            if it["hit_stop"]:   g["any_hit_stop"]   = True
            # 由于 raw_rows 已按 rec_date desc 排序，第一次见到的就是最新
            if g["latest"] is None:
                g["latest"] = it

        items = []
        for g in groups.values():
            l = g["latest"]
            items.append({
                "code":         g["code"],
                "name":         g["name"],
                "rec_type":     g["rec_type"],
                "sector":       g["sector"],
                "eval_count":   g["eval_count"],
                # 最近一条
                "rec_date":     l["rec_date"],
                "action":       l["action"],
                "reason":       l["reason"],
                "entry_price":  l["entry_price"],
                "target_price": l["target_price"],
                "stop_loss":    l["stop_loss"],
                "latest_pnl_1d":  l["pnl_1d"],
                "latest_pnl_5d":  l["pnl_5d"],
                "latest_pnl_10d": l["pnl_10d"],
                # 历史平均（多次评估的均值）
                "avg_pnl_1d":  _avg_round(sum(g["pnl_1d_list"])  / len(g["pnl_1d_list"]))  if g["pnl_1d_list"]  else None,
                "avg_pnl_5d":  _avg_round(sum(g["pnl_5d_list"])  / len(g["pnl_5d_list"]))  if g["pnl_5d_list"]  else None,
                "avg_pnl_10d": _avg_round(sum(g["pnl_10d_list"]) / len(g["pnl_10d_list"])) if g["pnl_10d_list"] else None,
                # 历史中任一次触发
                "ever_hit_target": g["any_hit_target"],
                "ever_hit_stop":   g["any_hit_stop"],
            })
        # 聚合后按最近 rec_date 倒序，再切 limit
        items.sort(key=lambda x: x["rec_date"], reverse=True)
        items = items[:limit]
    else:
        items = flat[:limit]

    # type_summary：两组数字（流水 + 独立标的）
    summary_rows = (
        db.query(
            RecommendationOutcome.rec_type,
            func.count(RecommendationOutcome.id).label("total_records"),
            func.count(distinct(RecommendationOutcome.code)).label("unique_codes"),
            func.count(RecommendationOutcome.pnl_10d).label("done_10d"),
            func.avg(RecommendationOutcome.pnl_1d).label("avg_1d"),
            func.avg(RecommendationOutcome.pnl_5d).label("avg_5d"),
            func.avg(RecommendationOutcome.pnl_10d).label("avg_10d"),
        )
        .filter(RecommendationOutcome.rec_date >= cutoff)
        .filter(RecommendationOutcome.rec_type.in_(valid_types))
        .group_by(RecommendationOutcome.rec_type)
        .all()
    )
    type_summary = {
        r.rec_type: {
            "total_records":  int(r.total_records or 0),
            "unique_codes":   int(r.unique_codes or 0),
            # 兼容老前端
            "total":          int(r.total_records or 0),
            "done_10d":       int(r.done_10d or 0),
            "avg_pnl_1d":     _avg_round(r.avg_1d),
            "avg_pnl_5d":     _avg_round(r.avg_5d),
            "avg_pnl_10d":    _avg_round(r.avg_10d),
        }
        for r in summary_rows
    }
    for t in valid_types:
        type_summary.setdefault(t, {
            "total_records": 0, "unique_codes": 0,
            "total": 0, "done_10d": 0,
            "avg_pnl_1d": None, "avg_pnl_5d": None, "avg_pnl_10d": None,
        })

    return ApiResponse(data={
        "days":         days,
        "rec_type":     rec_type,
        "aggregate":    aggregate,
        "type_summary": type_summary,
        "items":        items,
    })
