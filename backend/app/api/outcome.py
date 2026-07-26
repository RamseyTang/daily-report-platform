"""推荐结果复盘 API（命中率 / 平均收益 / 归因）"""

import json
import logging
import statistics
from collections import defaultdict
from datetime import date, timedelta
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, case, distinct, or_

from app.database import get_db
from app.models.post_exit_outcome import PostExitOutcome
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.stock_analysis import Recommendation
from app.schemas.common import ApiResponse
from app.utils.time_utils import local_today

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/outcome", tags=["Outcome"])


def _avg_round(value, digits: int = 2):
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _decision_return(column):
    """Normalize outcome direction so positive always means a correct decision."""
    return case(
        (RecommendationOutcome.rec_type.in_(("sell", "reduce")), -column),
        else_=column,
    )


def _numeric_summary(values: list[float]) -> dict:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return {"samples": 0, "avg": None, "median": None, "win_rate": None}
    return {
        "samples": len(clean),
        "avg": round(statistics.fmean(clean), 2),
        "median": round(statistics.median(clean), 2),
        "win_rate": round(sum(v > 0 for v in clean) / len(clean) * 100.0, 1),
    }


def _shadow_metrics(rows: list, mode: str) -> dict:
    result = {}
    for window in (1, 3, 5, 10):
        returns = []
        benchmarks = []
        excess = []
        for row in rows:
            if mode == "buy_only" and not (
                row.rec_type == "buy" and row.execution_status == "executed"
            ):
                continue
            pnl = getattr(row, f"pnl_{window}d")
            if pnl is None:
                continue
            direction = -1.0 if row.rec_type in ("sell", "reduce") else 1.0
            if mode == "no_reduce" and row.rec_type == "reduce":
                direction = 1.0
            returns.append(direction * float(pnl))

            benchmark = getattr(row, f"benchmark_{window}d")
            if benchmark is not None:
                benchmarks.append(direction * float(benchmark))
                excess.append(direction * (float(pnl) - float(benchmark)))

        summary = _numeric_summary(returns)
        benchmark_summary = _numeric_summary(benchmarks)
        excess_summary = _numeric_summary(excess)
        summary.update({
            "benchmark_avg": benchmark_summary["avg"],
            "excess_avg": excess_summary["avg"],
            "benchmark_samples": benchmark_summary["samples"],
        })
        result[f"{window}d"] = summary
    return result


def _summary_query(db: Session, days: int, rec_type: str = None):
    """构造一个聚合查询：返回 count / 各窗口 avg / 命中率 等指标。
    rec_type=None 时不限制类型；命中率按动作方向归一：buy/hold 看上涨，sell/reduce 看下跌。
    """
    cutoff = local_today() - timedelta(days=days)
    q = db.query(
        func.count(RecommendationOutcome.id).label("total"),
        func.count(RecommendationOutcome.pnl_10d).label("done_10d"),
        func.sum(case((RecommendationOutcome.execution_status == "pending", 1), else_=0)).label("pending"),
        func.avg(RecommendationOutcome.pnl_1d).label("avg_1d"),
        func.avg(RecommendationOutcome.pnl_3d).label("avg_3d"),
        func.avg(RecommendationOutcome.pnl_5d).label("avg_5d"),
        func.avg(RecommendationOutcome.pnl_10d).label("avg_10d"),
        func.avg(_decision_return(RecommendationOutcome.pnl_1d)).label("decision_avg_1d"),
        func.avg(_decision_return(RecommendationOutcome.pnl_3d)).label("decision_avg_3d"),
        func.avg(_decision_return(RecommendationOutcome.pnl_5d)).label("decision_avg_5d"),
        func.avg(_decision_return(RecommendationOutcome.pnl_10d)).label("decision_avg_10d"),
        # buy/hold 上涨算正确，sell/reduce 下跌算正确。
        func.sum(case((_decision_return(RecommendationOutcome.pnl_1d) > 0, 1), else_=0)).label("win_1d"),
        func.sum(case((_decision_return(RecommendationOutcome.pnl_3d) > 0, 1), else_=0)).label("win_3d"),
        func.sum(case((_decision_return(RecommendationOutcome.pnl_5d) > 0, 1), else_=0)).label("win_5d"),
        func.sum(case((_decision_return(RecommendationOutcome.pnl_10d) > 0, 1), else_=0)).label("win_10d"),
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
        "avg_decision_return": {
            "1d": _avg_round(row.decision_avg_1d),
            "3d": _avg_round(row.decision_avg_3d),
            "5d": _avg_round(row.decision_avg_5d),
            "10d": _avg_round(row.decision_avg_10d),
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


@router.get("/confidence")
def get_confidence_evidence(
    days: int = Query(90, ge=7, le=365),
    strategy_version: str = Query("all"),
    db: Session = Depends(get_db),
):
    """Conservative strategy evidence with equal-weight shadow comparisons."""
    cutoff = local_today() - timedelta(days=days)
    base_q = (
        db.query(RecommendationOutcome)
          .filter(RecommendationOutcome.rec_date >= cutoff)
          .filter(or_(
              RecommendationOutcome.execution_status.is_(None),
              RecommendationOutcome.execution_status != "skipped",
          ))
    )
    version_rows = base_q.order_by(
        RecommendationOutcome.rec_date.asc(), RecommendationOutcome.id.asc()
    ).all()
    q = base_q
    if strategy_version and strategy_version != "all":
        q = q.filter(RecommendationOutcome.strategy_version == strategy_version)
    raw_rows = q.order_by(
        RecommendationOutcome.rec_date.asc(), RecommendationOutcome.id.asc()
    ).all()

    # One latest observation per version/stock/action is deliberately
    # conservative: repeated daily reviews must not inflate evidence strength.
    independent = {}
    for row in raw_rows:
        key = (row.strategy_version or "legacy-unknown", row.code or "", row.rec_type or "")
        independent[key] = row
    rows = list(independent.values())

    versions = defaultdict(lambda: {
        "total": 0, "codes": set(), "executed": 0, "first_date": None, "last_date": None,
    })
    for row in version_rows:
        key = row.strategy_version or "legacy-unknown"
        item = versions[key]
        item["total"] += 1
        if row.code:
            item["codes"].add(row.code)
        if row.execution_status == "executed":
            item["executed"] += 1
        if row.rec_date:
            item["first_date"] = min(item["first_date"] or row.rec_date, row.rec_date)
            item["last_date"] = max(item["last_date"] or row.rec_date, row.rec_date)

    version_items = [{
        "strategy_version": key,
        "total": value["total"],
        "unique_codes": len(value["codes"]),
        "executed": value["executed"],
        "first_date": str(value["first_date"] or ""),
        "last_date": str(value["last_date"] or ""),
    } for key, value in sorted(versions.items())]

    full_metrics = _shadow_metrics(rows, "full")
    sample_5d = int(full_metrics["5d"]["samples"] or 0)
    benchmark_samples = int(full_metrics["5d"]["benchmark_samples"] or 0)
    benchmark_coverage = round(benchmark_samples / sample_5d * 100.0, 1) if sample_5d else 0.0
    dates = [r.rec_date for r in rows if r.rec_date]
    span_days = (max(dates) - min(dates)).days + 1 if dates else 0
    executed = sum(1 for r in rows if r.execution_status == "executed")
    if sample_5d >= 100 and span_days >= 60 and benchmark_coverage >= 80:
        evidence_level = "credible"
    elif sample_5d >= 50 and span_days >= 30 and benchmark_coverage >= 60:
        evidence_level = "developing"
    elif sample_5d >= 20:
        evidence_level = "early"
    else:
        evidence_level = "insufficient"

    return ApiResponse(data={
        "days": days,
        "strategy_version": strategy_version,
        "evidence_level": evidence_level,
        "raw_samples": len(raw_rows),
        "independent_samples": len(rows),
        "executed_samples": executed,
        "span_days": span_days,
        "benchmark_coverage_5d": benchmark_coverage,
        "cohorts": [
            {"key": "full", "label": "完整决策", "metrics": full_metrics},
            {"key": "buy_only", "label": "仅已执行买入", "metrics": _shadow_metrics(rows, "buy_only")},
            {"key": "no_reduce", "label": "不减仓影子", "metrics": _shadow_metrics(rows, "no_reduce")},
        ],
        "versions": version_items,
        "methodology": "同策略版本、同股票、同动作仅保留最近一条；影子结果为等权信号对照，不等同真实账户收益。",
    })


@router.get("/by-sector")
def get_by_sector(
    days: int = Query(30, ge=1, le=365),
    rec_type: str = Query("buy", description="buy / sell / reduce / hold / all"),
    db: Session = Depends(get_db),
):
    """板块归因：按 sector 聚合的命中率 + 平均收益。仅看已回填 pnl_10d 的样本。"""
    cutoff = local_today() - timedelta(days=days)
    q = (
        db.query(
            RecommendationOutcome.sector,
            func.count(RecommendationOutcome.id).label("total"),
            func.sum(case((RecommendationOutcome.execution_status == "pending", 1), else_=0)).label("pending"),
            func.avg(RecommendationOutcome.pnl_10d).label("avg_10d"),
            func.avg(_decision_return(RecommendationOutcome.pnl_10d)).label("decision_avg_10d"),
            func.sum(case((_decision_return(RecommendationOutcome.pnl_10d) > 0, 1), else_=0)).label("wins_10d"),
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
            "avg_decision_return_10d": _avg_round(r.decision_avg_10d),
            "win_rate_10d": round(wins / done * 100.0, 1) if done else None,
        })
    return ApiResponse(data={"days": days, "rec_type": rec_type, "items": items})


@router.get("/by-model")
def get_by_model(
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
):
    """模型归因：按 model_name 聚合（含模型 / 阈值变更前后表现对比）。"""
    cutoff = local_today() - timedelta(days=days)
    rows = (
        db.query(
            RecommendationOutcome.model_name,
            RecommendationOutcome.high_threshold,
            func.count(RecommendationOutcome.id).label("total"),
            func.sum(case((RecommendationOutcome.execution_status == "pending", 1), else_=0)).label("pending"),
            func.avg(RecommendationOutcome.pnl_10d).label("avg_10d"),
            func.avg(_decision_return(RecommendationOutcome.pnl_10d)).label("decision_avg_10d"),
            func.sum(case((_decision_return(RecommendationOutcome.pnl_10d) > 0, 1), else_=0)).label("wins_10d"),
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
            "avg_decision_return_10d": _avg_round(r.decision_avg_10d),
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
    cutoff = local_today() - timedelta(days=days)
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
        "market_data_date": str(o.market_data_date) if o.market_data_date else "",
        "effective_date": str(o.effective_date) if o.effective_date else "",
        "evaluation_price_source": o.evaluation_price_source or "",
        "code":         o.code,
        "name":         o.name,
        "rec_type":     o.rec_type,
        "sector":       o.sector,
        "entry_price":  o.entry_price,
        "execution_status": o.execution_status or ("pending" if o.rec_type == "buy" else "signal"),
        "execution_date": str(o.execution_date) if o.execution_date else "",
        "execution_price": o.execution_price,
        "execution_source": o.execution_source or "",
        "execution_scope": "tracker",
        "candidate_status": o.candidate_status or "",
        "skip_reason": o.skip_reason or "",
        "watchlist_item_id": o.watchlist_item_id or "",
        "position_id": o.position_id or "",
        "live_candidate_id": o.live_candidate_id,
        "live_trade_id": o.live_trade_id,
        "live_execution_status": o.live_execution_status or ("pending" if o.live_candidate_id else ""),
        "live_execution_date": str(o.live_execution_date) if o.live_execution_date else "",
        "live_execution_price": o.live_execution_price,
        "live_execution_source": o.live_execution_source or "",
        "target_price": o.target_price,
        "stop_loss":    o.stop_loss,
        "pnl_1d":       o.pnl_1d,
        "pnl_3d":       o.pnl_3d,
        "pnl_5d":       o.pnl_5d,
        "pnl_10d":      o.pnl_10d,
        "max_gain":     o.max_gain_pct,
        "max_loss":     o.max_loss_pct,
        "envelope_source": o.envelope_source or "snapshot_close",
        "hit_target":   bool(o.hit_target),
        "hit_stop":     bool(o.hit_stop),
        "model_name":   o.model_name,
        "strategy_version": o.strategy_version or "",
        "benchmark_name": o.benchmark_name or "",
        "benchmark_quality": o.benchmark_quality or "",
        "benchmark_1d": o.benchmark_1d,
        "benchmark_3d": o.benchmark_3d,
        "benchmark_5d": o.benchmark_5d,
        "benchmark_10d": o.benchmark_10d,
        "excess_1d": o.excess_1d,
        "excess_3d": o.excess_3d,
        "excess_5d": o.excess_5d,
        "excess_10d": o.excess_10d,
        "note":         o.note,
    } for o in rows])


# ──────────────────────────────────────────────────────────
# 卖出后复盘：实际卖出/止损后是否卖早、止损是否过紧
# ──────────────────────────────────────────────────────────
def _post_exit_row(o: PostExitOutcome) -> dict:
    return {
        "id": o.id,
        "source": o.source,
        "source_ref": o.source_ref,
        "code": o.code,
        "name": o.name,
        "exit_date": str(o.exit_date) if o.exit_date else "",
        "exit_price": o.exit_price,
        "entry_price": o.entry_price,
        "target_price": o.target_price,
        "stop_loss": o.stop_loss,
        "quantity": o.quantity,
        "exit_type": o.exit_type,
        "exit_reason": o.exit_reason or "",
        "price_1d": o.price_1d,
        "price_3d": o.price_3d,
        "price_5d": o.price_5d,
        "price_10d": o.price_10d,
        "post_exit_pnl_1d": o.post_exit_pnl_1d,
        "post_exit_pnl_3d": o.post_exit_pnl_3d,
        "post_exit_pnl_5d": o.post_exit_pnl_5d,
        "post_exit_pnl_10d": o.post_exit_pnl_10d,
        "benchmark_name": o.benchmark_name or "",
        "benchmark_quality": o.benchmark_quality or "",
        "benchmark_5d": o.benchmark_5d,
        "benchmark_10d": o.benchmark_10d,
        "excess_5d": o.excess_5d,
        "excess_10d": o.excess_10d,
        "post_exit_max_gain_pct": o.post_exit_max_gain_pct,
        "post_exit_max_loss_pct": o.post_exit_max_loss_pct,
        "exit_regret_pct": o.exit_regret_pct,
        "loss_avoided_pct": o.loss_avoided_pct,
        "envelope_source": o.envelope_source or "",
        "hit_target_after_exit": bool(o.hit_target_after_exit),
        "recovered_stop_after_exit": bool(o.recovered_stop_after_exit),
        "verdict": o.verdict or "",
        "verdict_reason": o.verdict_reason or "",
        "note": o.note or "",
    }


@router.get("/post-exit/summary")
def get_post_exit_summary(
    days: int = Query(30, ge=1, le=365),
    source: str = Query("tracker_closed", description="all / tracker_all / tracker_closed / tracker_reduce / live_trade"),
    db: Session = Depends(get_db),
):
    cutoff = local_today() - timedelta(days=days)
    q = db.query(PostExitOutcome).filter(PostExitOutcome.exit_date >= cutoff)
    if source == "tracker_all":
        q = q.filter(PostExitOutcome.source.in_(["tracker_closed", "tracker_reduce"]))
    elif source and source != "all":
        q = q.filter(PostExitOutcome.source == source)

    total = q.count()
    done_10d = q.filter(PostExitOutcome.post_exit_pnl_10d.isnot(None)).count()
    agg = q.with_entities(
        func.avg(PostExitOutcome.exit_regret_pct).label("avg_regret"),
        func.avg(PostExitOutcome.loss_avoided_pct).label("avg_loss_avoided"),
        func.avg(PostExitOutcome.post_exit_pnl_5d).label("avg_5d"),
        func.avg(PostExitOutcome.post_exit_pnl_10d).label("avg_10d"),
        func.avg(PostExitOutcome.excess_5d).label("avg_excess_5d"),
        func.avg(PostExitOutcome.excess_10d).label("avg_excess_10d"),
    ).one()

    verdict_rows = (
        q.with_entities(PostExitOutcome.verdict, func.count(PostExitOutcome.id))
        .group_by(PostExitOutcome.verdict)
        .all()
    )
    by_verdict = {str(v or "pending_data"): int(c or 0) for v, c in verdict_rows}
    source_rows = (
        db.query(PostExitOutcome.source, func.count(PostExitOutcome.id))
        .filter(PostExitOutcome.exit_date >= cutoff)
        .group_by(PostExitOutcome.source)
        .all()
    )
    by_source = {str(v or "unknown"): int(c or 0) for v, c in source_rows}

    return ApiResponse(data={
        "days": days,
        "source": source,
        "total": total,
        "done_10d": done_10d,
        "avg_exit_regret_pct": _avg_round(agg.avg_regret),
        "avg_loss_avoided_pct": _avg_round(agg.avg_loss_avoided),
        "avg_post_exit_pnl_5d": _avg_round(agg.avg_5d),
        "avg_post_exit_pnl_10d": _avg_round(agg.avg_10d),
        "avg_excess_5d": _avg_round(agg.avg_excess_5d),
        "avg_excess_10d": _avg_round(agg.avg_excess_10d),
        "benchmark_coverage_5d": q.filter(PostExitOutcome.excess_5d.isnot(None)).count(),
        "benchmark_coverage_10d": q.filter(PostExitOutcome.excess_10d.isnot(None)).count(),
        "by_verdict": by_verdict,
        "by_source": by_source,
    })


@router.get("/post-exit/recent")
def get_post_exit_recent(
    days: int = Query(30, ge=1, le=365),
    source: str = Query("tracker_closed", description="all / tracker_all / tracker_closed / tracker_reduce / live_trade"),
    verdict: str = Query("all", description="all / exit_effective / stop_too_tight / sold_too_early / neutral / pending_data"),
    limit: int = Query(80, ge=1, le=300),
    db: Session = Depends(get_db),
):
    cutoff = local_today() - timedelta(days=days)
    q = db.query(PostExitOutcome).filter(PostExitOutcome.exit_date >= cutoff)
    if source == "tracker_all":
        q = q.filter(PostExitOutcome.source.in_(["tracker_closed", "tracker_reduce"]))
    elif source and source != "all":
        q = q.filter(PostExitOutcome.source == source)
    if verdict and verdict != "all":
        q = q.filter(PostExitOutcome.verdict == verdict)
    rows = q.order_by(PostExitOutcome.exit_date.desc(), PostExitOutcome.id.desc()).limit(limit).all()
    return ApiResponse(data=[_post_exit_row(o) for o in rows])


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


def _load_rec_payload(rec: Recommendation | None) -> dict:
    if not rec or not rec.rec_json:
        return {}
    try:
        payload = json.loads(rec.rec_json)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _clip_text(value, limit: int = 180) -> str:
    text = str(value or "").strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _extract_thesis(payload: dict) -> dict:
    raw = payload.get("serenity_thesis") or payload.get("thesis") or {}
    thesis = raw if isinstance(raw, dict) else {}
    reason = (
        payload.get("reason")
        or payload.get("logic_reason")
        or payload.get("reduce_reason")
        or payload.get("exit_reason")
        or payload.get("suggestion")
        or ""
    )
    return {
        "text": _clip_text(
            thesis.get("thesis")
            or thesis.get("core_logic")
            or thesis.get("why_this_stock")
            or reason,
            260,
        ),
        "evidence_level": thesis.get("evidence_level") or payload.get("evidence_level") or "",
        "bottleneck_type": thesis.get("bottleneck_type") or payload.get("bottleneck_type") or "",
        "beneficiary_path": _clip_text(thesis.get("beneficiary_path") or payload.get("beneficiary_path") or "", 220),
        "counter_evidence": _clip_text(thesis.get("counter_evidence") or payload.get("counter_evidence") or "", 220),
        "tradability": _clip_text(thesis.get("tradability") or payload.get("tradability") or "", 180),
    }


def _thesis_status_from_event(event: dict) -> str:
    if event.get("rec_type") == "sell":
        return "exit_signal"
    if event.get("rec_type") == "reduce":
        return "risk_down"
    if event.get("execution_status") == "executed":
        return "executed"
    if event.get("execution_status") == "pending":
        return "watching"
    if event.get("rec_type") == "hold":
        return "holding"
    if event.get("execution_status") == "skipped":
        return "skipped"
    return "signal"


def _thesis_open_questions(thesis: dict, latest_event: dict) -> list[str]:
    questions = []
    if not thesis.get("evidence_level"):
        questions.append("缺证据等级")
    if not thesis.get("bottleneck_type"):
        questions.append("缺产业链卡点")
    if not thesis.get("beneficiary_path"):
        questions.append("缺A股受益路径")
    if not thesis.get("counter_evidence"):
        questions.append("缺反证条件")
    if latest_event.get("rec_type") == "buy":
        if not latest_event.get("trigger_condition"):
            questions.append("缺触发条件")
        if not latest_event.get("invalidate_condition"):
            questions.append("缺失效条件")
    return questions[:6]


@router.get("/theses")
def get_theses(
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(80, ge=1, le=300),
    db: Session = Depends(get_db),
):
    """Thesis 生命周期视图。

    不新增业务表，直接从 Recommendation.rec_json + RecommendationOutcome 抽取：
    一行代表一个标的当前最新 thesis 状态，events 保留最近的判断轨迹。
    """
    cutoff = local_today() - timedelta(days=days)
    rows = (
        db.query(RecommendationOutcome, Recommendation)
          .outerjoin(Recommendation, RecommendationOutcome.rec_id == Recommendation.id)
          .filter(RecommendationOutcome.rec_date >= cutoff)
          .filter(RecommendationOutcome.rec_type.in_(["buy", "hold", "reduce", "sell"]))
          .order_by(RecommendationOutcome.rec_date.desc(), RecommendationOutcome.id.desc())
          .limit(3000)
          .all()
    )

    groups: dict[str, dict] = {}
    for oc, rec in rows:
        code = (oc.code or (rec.code if rec else "") or "").strip()
        if not code:
            continue
        payload = _load_rec_payload(rec)
        thesis = _extract_thesis(payload)
        event = {
            "id": oc.id,
            "rec_id": oc.rec_id,
            "run_id": oc.run_id,
            "rec_date": str(oc.rec_date) if oc.rec_date else "",
            "rec_type": oc.rec_type,
            "action": payload.get("action") or "",
            "execution_status": oc.execution_status or ("pending" if oc.rec_type == "buy" else "signal"),
            "candidate_status": oc.candidate_status or "",
            "trigger_condition": payload.get("trigger_condition") or "",
            "invalidate_condition": payload.get("invalidate_condition") or "",
            "target_price": oc.target_price,
            "stop_loss": oc.stop_loss,
            "reason": _clip_text(
                payload.get("reason")
                or payload.get("logic_reason")
                or payload.get("reduce_reason")
                or payload.get("exit_reason")
                or payload.get("suggestion")
                or oc.note
                or "",
                180,
            ),
            "thesis_status": (
                payload.get("thesis_status")
                or payload.get("thesis_validation")
                or payload.get("execution_status")
                or ""
            ),
        }

        g = groups.setdefault(code, {
            "code": code,
            "name": oc.name or (rec.name if rec else "") or "",
            "sector": oc.sector or "",
            "latest_event": None,
            "latest_thesis": {},
            "events": [],
            "event_count": 0,
        })
        g["event_count"] += 1
        if not g["name"] and oc.name:
            g["name"] = oc.name
        if not g["sector"] and oc.sector:
            g["sector"] = oc.sector
        if not g["latest_event"]:
            g["latest_event"] = event
        if thesis.get("text") and not g["latest_thesis"]:
            g["latest_thesis"] = thesis
        if len(g["events"]) < 8:
            g["events"].append(event)

    items = []
    for g in groups.values():
        latest_event = g["latest_event"] or {}
        thesis = g["latest_thesis"] or {}
        status = _thesis_status_from_event(latest_event)
        items.append({
            "code": g["code"],
            "name": g["name"],
            "sector": g["sector"],
            "status": status,
            "latest_date": latest_event.get("rec_date", ""),
            "latest_type": latest_event.get("rec_type", ""),
            "latest_reason": latest_event.get("reason", ""),
            "event_count": g["event_count"],
            "thesis": thesis,
            "trigger_condition": latest_event.get("trigger_condition", ""),
            "invalidate_condition": latest_event.get("invalidate_condition", ""),
            "target_price": latest_event.get("target_price"),
            "stop_loss": latest_event.get("stop_loss"),
            "open_questions": _thesis_open_questions(thesis, latest_event),
            "events": g["events"],
        })

    items.sort(key=lambda x: x.get("latest_date") or "", reverse=True)
    return ApiResponse(data={
        "days": days,
        "total": len(items),
        "items": items[:limit],
    })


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
    cutoff = local_today() - timedelta(days=days)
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
            "market_data_date": str(oc.market_data_date) if oc.market_data_date else "",
            "effective_date": str(oc.effective_date) if oc.effective_date else "",
            "evaluation_price_source": oc.evaluation_price_source or "",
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
            "envelope_source": oc.envelope_source or "snapshot_close",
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
