"""One-off, auditable tracker correction for five proven 2026-07-24 missed triggers.

Default mode is read-only.  ``--apply`` restores only the five exact archived
tracker candidates after all persisted market-data checks pass.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEGACY_DIR = os.path.join(BACKEND_DIR, "legacy")
for path in (BACKEND_DIR, LEGACY_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

from app.config import settings  # noqa: E402
from app.database import SessionLocal, init_db  # noqa: E402
from app.models.kline import StockKline  # noqa: E402
from app.models.live_trading import LiveQuoteSample  # noqa: E402
from app.models.recommendation_outcome import RecommendationOutcome  # noqa: E402
from app.models.snapshot import StockSnapshot  # noqa: E402
from app.services.trigger_monitor import (  # noqa: E402
    _latest_factor,
    _sync_tracker_position_state,
    _volume_ratio,
    evaluate_trigger_candidate,
)
from tracker.position_tracker import PositionTracker  # noqa: E402

FINAL_DATE = date(2026, 7, 24)
SOURCE = "historical_trigger_replay"
TRACKER_STATE_FILE = os.path.join(LEGACY_DIR, "data", "positions.json")

CASES = (
    {
        "item_id": "watch_000100_2026-07-17_run84",
        "code": "000100",
        "trigger_date": "2026-07-21",
        "kline_dates": ("2026-07-21", "2026-07-22", "2026-07-23", "2026-07-24"),
    },
    {
        "item_id": "watch_600111_2026-07-17_run84",
        "code": "600111",
        "trigger_date": "2026-07-21",
        "kline_dates": ("2026-07-21", "2026-07-22", "2026-07-23", "2026-07-24"),
    },
    {
        "item_id": "watch_002028_2026-07-20_run87",
        "code": "002028",
        "trigger_date": "2026-07-23",
        "kline_dates": ("2026-07-23", "2026-07-24"),
    },
    {
        "item_id": "watch_601872_2026-07-21_run88",
        "code": "601872",
        "trigger_date": "2026-07-23",
        "kline_dates": ("2026-07-23", "2026-07-24"),
    },
    {
        "item_id": "watch_000400_2026-07-22_858be5b4d1_run89",
        "code": "000400",
        "trigger_date": "2026-07-23",
        "kline_dates": ("2026-07-23", "2026-07-24"),
    },
)


def _evidence_summary(trigger_at: datetime, trigger_price: float, volume_ratio: float) -> str:
    return (
        f"分钟样本在 {trigger_at.isoformat(timespec='seconds')} 记录价格 {trigger_price:.2f}，"
        f"按当时可见历史成交量重算量比 {volume_ratio:.2f}；"
        f"触发后至 {FINAL_DATE.isoformat()} 的日K未触目标或硬止损。"
    )


def _read_archive_read_only() -> list[dict[str, Any]]:
    with open(TRACKER_STATE_FILE, encoding="utf-8") as handle:
        state = json.load(handle)
    archive = state.get("watchlist_archive", [])
    if not isinstance(archive, list):
        raise RuntimeError("tracker watchlist_archive 不是列表")
    return archive


def _read_only_session():
    """Open SQLite through ``mode=ro`` so dry-run cannot migrate or write."""
    url = str(settings.DATABASE_URL or "")
    if not url.startswith("sqlite:///"):
        raise RuntimeError("dry-run 仅支持本项目 SQLite 只读连接；请勿在未知数据库上执行")
    configured_path = url.removeprefix("sqlite:///")
    path = (
        configured_path
        if os.path.isabs(configured_path)
        else os.path.abspath(os.path.join(BACKEND_DIR, configured_path))
    )
    engine = create_engine(
        f"sqlite:///file:{path}?mode=ro&uri=true",
        connect_args={"uri": True, "check_same_thread": False},
    )
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)(), engine


def _first_trigger(db, archive: dict[str, Any], case: dict[str, Any]) -> dict[str, Any] | None:
    trigger_date = date.fromisoformat(case["trigger_date"])
    start = datetime.combine(trigger_date, time.min)
    end = datetime.combine(trigger_date, time.max)
    samples = (
        db.query(LiveQuoteSample)
        .filter(LiveQuoteSample.code == case["code"])
        .filter(LiveQuoteSample.sampled_at >= start)
        .filter(LiveQuoteSample.sampled_at <= end)
        .order_by(LiveQuoteSample.sampled_at.asc(), LiveQuoteSample.id.asc())
        .all()
    )
    history_rows = [
        (sample.sampled_at.timestamp(), float(sample.price))
        for sample in samples
        if sample.sampled_at and sample.price and sample.price > 0
    ]
    for sample in samples:
        volume_ratio = _volume_ratio(
            db, case["code"], float(sample.volume or 0), now=sample.sampled_at,
            as_of_date=sample.sampled_at.date(),
        )
        decision = evaluate_trigger_candidate(
            archive,
            {"price": float(sample.price), "change_pct": sample.change_pct, "volume": sample.volume},
            db=db,
            volume_ratio=volume_ratio,
            factor=_latest_factor(
                db, case["code"], as_of_date=sample.sampled_at.date(),
                as_of_datetime=sample.sampled_at,
            ),
            as_of_date=sample.sampled_at.date(),
            now_ts=sample.sampled_at.timestamp(),
            history_rows=history_rows,
        )
        if decision.get("action") == "trigger":
            return {"sample": sample, "volume_ratio": volume_ratio, "decision": decision}
    return None


def _post_trigger_extremes(db, code: str, trigger_at: datetime, case: dict[str, Any]) -> dict[str, float] | None:
    expected_dates = {date.fromisoformat(value) for value in case["kline_dates"]}
    klines = (
        db.query(StockKline)
        .filter(StockKline.code == code)
        .filter(StockKline.date.in_(expected_dates))
        .all()
    )
    if {row.date for row in klines} != expected_dates:
        return None
    same_day_samples = (
        db.query(LiveQuoteSample)
        .filter(LiveQuoteSample.code == code)
        .filter(LiveQuoteSample.sampled_at >= trigger_at)
        .filter(LiveQuoteSample.sampled_at <= datetime.combine(trigger_at.date(), time.max))
        .all()
    )
    prices = [float(row.price) for row in same_day_samples if float(row.price or 0) > 0]
    if not prices:
        return None
    later_klines = [row for row in klines if row.date > trigger_at.date()]
    highs = prices + [float(row.high) for row in later_klines if float(row.high or 0) > 0]
    lows = prices + [float(row.low) for row in later_klines if float(row.low or 0) > 0]
    return {"highest": max(highs), "lowest": min(lows)} if highs and lows else None


def _verify_case(db, archive: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    if not archive:
        return {"ready": False, "reason": "归档候选不存在"}
    if str(archive.get("code") or "") != case["code"]:
        return {"ready": False, "reason": "归档候选代码不一致"}
    if float(archive.get("target_price") or 0) <= 0 or float(archive.get("hard_stop_loss") or archive.get("stop_loss") or 0) <= 0:
        return {"ready": False, "reason": "归档候选缺少目标或硬止损"}

    trigger = _first_trigger(db, archive, case)
    if not trigger:
        return {"ready": False, "reason": "按持久化分钟样本回放原规则未找到触发点"}
    sample = trigger["sample"]
    extremes = _post_trigger_extremes(db, case["code"], sample.sampled_at, case)
    if not extremes:
        return {"ready": False, "reason": "触发后日K不完整"}
    target = float(archive["target_price"])
    hard_stop = float(archive.get("hard_stop_loss") or archive["stop_loss"])
    if extremes["highest"] >= target or extremes["lowest"] <= hard_stop:
        return {"ready": False, "reason": "触发后日K已触及目标或硬止损，不能按open纠偏"}

    snapshot = (
        db.query(StockSnapshot)
        .filter(StockSnapshot.code == case["code"])
        .filter(StockSnapshot.date == FINAL_DATE)
        .filter(StockSnapshot.is_final.is_(True))
        .one_or_none()
    )
    if not snapshot or float(snapshot.price or 0) <= 0:
        return {"ready": False, "reason": "7月24日日终快照缺失或价格无效"}
    if not snapshot.quote_at and not snapshot.captured_at:
        return {"ready": False, "reason": "7月24日日终快照缺少行情时间"}
    outcomes = (
        db.query(RecommendationOutcome)
        .filter(RecommendationOutcome.watchlist_item_id == case["item_id"])
        .filter(RecommendationOutcome.code == case["code"])
        .filter(RecommendationOutcome.rec_type == "buy")
        .all()
    )
    if len(outcomes) != 1:
        return {"ready": False, "reason": f"精确 outcome 匹配数量异常: {len(outcomes)}"}
    outcome = outcomes[0]
    if outcome.execution_status == "executed":
        if outcome.execution_source != SOURCE:
            return {"ready": False, "reason": "outcome 已有非本次历史纠偏执行记录"}
    elif outcome.execution_status != "skipped" or outcome.candidate_status != "skipped_archived":
        return {"ready": False, "reason": "outcome 不是可纠正的 skipped_archived 状态"}
    return {
        "ready": True,
        "archive": archive,
        "sample": sample,
        "snapshot": snapshot,
        "trigger_at": sample.sampled_at,
        "trigger_price": float(sample.price),
        "volume_ratio": trigger["volume_ratio"],
        "highest_price": extremes["highest"],
        "evidence_summary": _evidence_summary(
            sample.sampled_at, float(sample.price), trigger["volume_ratio"],
        ),
    }


def _correct_exact_outcome(
    db, *, case: dict[str, Any], position_id: str, trigger_at: datetime, trigger_price: float,
) -> str:
    rows = (
        db.query(RecommendationOutcome)
        .filter(RecommendationOutcome.watchlist_item_id == case["item_id"])
        .filter(RecommendationOutcome.code == case["code"])
        .filter(RecommendationOutcome.rec_type == "buy")
        .all()
    )
    if len(rows) != 1:
        raise RuntimeError(f"精确 outcome 匹配数量异常: {len(rows)}")
    outcome = rows[0]
    if outcome.execution_status == "executed":
        if outcome.execution_source == SOURCE and outcome.position_id == position_id:
            return "already_synced"
        raise RuntimeError("outcome 已有非本次历史纠偏执行记录，拒绝覆盖")
    if outcome.execution_status != "skipped" or outcome.candidate_status != "skipped_archived":
        raise RuntimeError("outcome 不是预期的 skipped_archived 状态，拒绝覆盖")

    marker = f"[{SOURCE}]"
    audit_note = (
        f"{marker} 历史漏单纠偏：{trigger_at.isoformat(timespec='seconds')} @ {trigger_price:.2f}，"
        f"由精确归档候选 {case['item_id']} 恢复。原 skipped/archive 说明保留。"
    )
    if marker not in str(outcome.note or ""):
        outcome.note = f"{outcome.note}\n{audit_note}" if outcome.note else audit_note
    outcome.execution_status = "executed"
    outcome.candidate_status = "accepted"
    outcome.execution_date = trigger_at.date()
    outcome.execution_price = trigger_price
    outcome.execution_source = SOURCE
    outcome.effective_date = outcome.execution_date
    outcome.evaluation_price_source = SOURCE
    outcome.position_id = position_id
    outcome.skip_reason = None
    for field in (
        "pnl_1d", "pnl_3d", "pnl_5d", "pnl_10d",
        "price_1d", "price_3d", "price_5d", "price_10d",
        "benchmark_1d", "benchmark_3d", "benchmark_5d", "benchmark_10d",
        "excess_1d", "excess_3d", "excess_5d", "excess_10d",
        "max_gain_pct", "max_loss_pct", "last_calc_at",
    ):
        setattr(outcome, field, None)
    outcome.hit_target = False
    outcome.hit_stop = False
    return "corrected"


def run(*, apply: bool = False) -> dict[str, Any]:
    engine = None
    if apply:
        init_db()
        db = SessionLocal()
        tracker = PositionTracker()
        archive_rows = tracker.get_watchlist_archive()
    else:
        db, engine = _read_only_session()
        tracker = None
        archive_rows = _read_archive_read_only()
    rows: list[dict[str, Any]] = []
    try:
        verified_cases = [
            (
                case,
                _verify_case(
                    db,
                    next((item for item in archive_rows if item.get("id") == case["item_id"]), None),
                    case,
                ),
            )
            for case in CASES
        ]
        rejected = [
            {
                "item_id": case["item_id"],
                "code": case["code"],
                "status": "rejected",
                "reason": verified["reason"],
            }
            for case, verified in verified_cases
            if not verified["ready"]
        ]
        if rejected:
            db.rollback()
            return {
                "apply": apply,
                "final_date": FINAL_DATE.isoformat(),
                "aborted": bool(apply),
                "rows": rejected,
            }
        for case, verified in verified_cases:
            row = {"item_id": case["item_id"], "code": case["code"]}
            if not apply:
                rows.append({
                    **row,
                    "status": "ready",
                    "reason": "全部历史证据与原规则回放通过",
                    "replayed_volume_ratio": round(float(verified["volume_ratio"]), 4),
                })
                continue

            snapshot = verified["snapshot"]
            snapshot_at = snapshot.quote_at or snapshot.captured_at
            correction = tracker.correct_historical_missed_trigger(
                case["item_id"],
                trigger_at=verified["trigger_at"].isoformat(timespec="seconds"),
                trigger_price=verified["trigger_price"],
                evidence_summary=verified["evidence_summary"],
                current_price=float(snapshot.price),
                current_price_at=snapshot_at.isoformat(),
                current_price_source=str(snapshot.source or "final_snapshot"),
                highest_price_after_trigger=verified["highest_price"],
                correction_source=SOURCE,
            )
            if correction["status"] not in {"corrected", "already_corrected"}:
                rows.append({**row, "status": "rejected", "reason": correction.get("reason", "tracker纠偏失败")})
                continue

            position = correction["position"]
            _sync_tracker_position_state(db, tracker, position["id"])
            outcome_status = _correct_exact_outcome(
                db,
                case=case,
                position_id=position["id"],
                trigger_at=verified["trigger_at"],
                trigger_price=verified["trigger_price"],
            )
            db.commit()
            event_id = correction.get("_execution_event_id")
            if not event_id:
                event_id = next((
                    event.get("id") for event in tracker.get_pending_execution_events()
                    if event.get("id") == f"watchlist:{case['item_id']}"
                    and event.get("position_id") == position["id"]
                ), "")
            if event_id:
                tracker.mark_execution_events_synced([event_id])
            rows.append({
                **row,
                "status": correction["status"],
                "position_id": position["id"],
                "outcome": outcome_status,
            })
        if not apply:
            db.rollback()
        return {"apply": apply, "final_date": FINAL_DATE.isoformat(), "rows": rows}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write verified tracker/outcome corrections")
    print(json.dumps(run(apply=parser.parse_args().apply), ensure_ascii=False, indent=2))
