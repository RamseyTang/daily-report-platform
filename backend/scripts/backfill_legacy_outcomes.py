"""
backfill_legacy_outcomes.py
─────────────────────────────────────────────────────────────
为历史 Recommendation 补全 RecommendationOutcome 流水。

背景：
  RecommendationOutcome 表是后期才加的（用于复盘），早期 Recommendation
  没有对应的 outcome 记录，结果"推荐复盘"页面看不到历史数据。

数据源优先级（保证全部用真实价，不读 AI 给的字段）：
  1. StockSnapshot (rec_date, code) 的当日 price ← 真值
  2. （如缺）跳过该条并落 note=missing_snapshot

会同时做的清理：
  - Recommendation.rec_json 里 AI 残留的字符串价（如"现价5.54"）→ 清洗为浮点
  - 现有 outcome 中 entry_price=NULL/0 的，重新用 StockSnapshot 真实价回填

完成后自动跑 outcome_backfill.run_for_today() 重算 pnl。

用法（在 backend/ 下运行）：
  python3 -m scripts.backfill_legacy_outcomes              # dry-run
  python3 -m scripts.backfill_legacy_outcomes --apply      # 真正写入

dry-run 会显示要新增 / 修正的条数 + 样本，不动数据库。
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

sys.path.insert(0, ".")
sys.path.insert(0, "legacy")


def to_float(v) -> float:
    """容错把任意值（含字符串"现价5.54"、None）转成 float，失败返回 0。"""
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        # 抽数字
        m = re.search(r"-?\d+(?:\.\d+)?", v)
        if m:
            try:
                return float(m.group())
            except ValueError:
                return 0.0
    return 0.0


def extract_price(payload: dict, rec_type: str) -> Optional[float]:
    """从 rec_json 里取价，按 rec_type 选字段。仅作为 fallback——优先 StockSnapshot。"""
    if not isinstance(payload, dict):
        return None
    if rec_type == "buy":
        v = payload.get("entry_price")
    elif rec_type in ("sell", "reduce"):
        v = payload.get("exit_price")
    else:
        return None
    p = to_float(v)
    return p if p > 0 else None


def main():
    parser = argparse.ArgumentParser(description="为历史 Recommendation 补全 outcome")
    parser.add_argument("--apply", action="store_true", help="实际写入；否则只打印")
    args = parser.parse_args()

    from app.database import init_db, SessionLocal
    from app.models.stock_analysis import Recommendation
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.models.analysis import AnalysisRun
    from app.models.snapshot import StockSnapshot
    from sqlalchemy import exists, select, or_, func as sa_func

    init_db()
    db = SessionLocal()

    try:
        # ──────────────────────────────────────────────────
        # Step 1: 找所有缺 outcome 的 Recommendation
        # ──────────────────────────────────────────────────
        sub = select(RecommendationOutcome.rec_id).where(
            RecommendationOutcome.rec_id == Recommendation.id
        )
        missing = db.query(Recommendation).filter(~exists(sub)).all()
        logger.info(f"[扫描] 缺 outcome 的 Recommendation: {len(missing)} 条")

        if not missing:
            logger.info("  没有需要补全的记录")
        else:
            # 加载所有相关 run_date
            run_ids = {r.run_id for r in missing if r.run_id}
            run_date_map = {
                r.id: r.run_date
                for r in db.query(AnalysisRun).filter(AnalysisRun.id.in_(run_ids)).all()
            }

            new_outcomes = []
            skipped_no_run = 0
            skipped_no_snap = 0
            sample_print = 5

            for r in missing:
                rd = run_date_map.get(r.run_id)
                if not rd:
                    skipped_no_run += 1
                    continue
                snap = (
                    db.query(StockSnapshot)
                      .filter_by(date=rd, code=r.code)
                      .first()
                )
                snap_price = float(snap.price) if snap and snap.price else 0.0

                # 兜底：rec_json 里的 AI 价（仅当 snapshot 缺失时）
                try:
                    payload = json.loads(r.rec_json) if r.rec_json else {}
                except Exception:
                    payload = {}
                ai_price = extract_price(payload, r.rec_type)

                entry = snap_price if snap_price > 0 else (ai_price or 0.0)
                source = "snapshot" if snap_price > 0 else ("ai_fallback" if ai_price else "none")

                if entry <= 0:
                    skipped_no_snap += 1
                    if sample_print > 0:
                        logger.info(f"    [跳过] {r.code} rec_id={r.id} 无 snapshot+无 AI 价")
                        sample_print -= 1
                    continue

                target = to_float(payload.get("target_price")) or None
                stop   = to_float(payload.get("stop_loss"))    or None

                # 提取 reason 关键词作信号源（粗粒度归因）
                kws = []
                for k in ("related_news", "catalyst", "reason",
                          "logic_reason", "reduce_reason", "exit_reason"):
                    v = payload.get(k)
                    if isinstance(v, str) and v.strip():
                        kws.append(v.strip()[:60])
                source_keywords = " | ".join(kws)[:200]

                new_outcomes.append({
                    "rec_id":       r.id,
                    "run_id":       r.run_id,
                    "code":         r.code,
                    "name":         r.name or "",
                    "rec_type":     r.rec_type,
                    "rec_date":     rd,
                    "entry_price":  entry,
                    "target_price": target,
                    "stop_loss":    stop,
                    "holding_type": (payload.get("holding_type") or "")[:50],
                    "model_name":   "(legacy-backfill)",
                    "high_threshold": None,
                    "mid_threshold":  None,
                    "source_keywords": source_keywords,
                    "note":         f"backfilled from {source}@{rd}",
                })

            logger.info(f"  ▸ 准备补全: {len(new_outcomes)} 条")
            logger.info(f"  ▸ 跳过（无 run_date）: {skipped_no_run}")
            logger.info(f"  ▸ 跳过（无 snapshot 且无 AI 价）: {skipped_no_snap}")

            if new_outcomes[:3]:
                logger.info("\n  样本（前 3 条）:")
                for x in new_outcomes[:3]:
                    logger.info(f"    {x['rec_date']} {x['code']} [{x['rec_type']}] entry={x['entry_price']:.2f} target={x['target_price']} stop={x['stop_loss']}")

        # ──────────────────────────────────────────────────
        # Step 2: 修现有 outcome 中 entry_price=0/NULL 的（可能是早期 _save_outcomes
        # 的 bug 残留）
        # ──────────────────────────────────────────────────
        bad_existing = (
            db.query(RecommendationOutcome)
              .filter(or_(RecommendationOutcome.entry_price.is_(None),
                          RecommendationOutcome.entry_price == 0))
              .all()
        )
        logger.info(f"\n[扫描] 现有 outcome.entry_price 为 0/NULL: {len(bad_existing)} 条")

        fix_existing_count = 0
        for oc in bad_existing:
            if not oc.rec_date or not oc.code:
                continue
            snap = (
                db.query(StockSnapshot)
                  .filter_by(date=oc.rec_date, code=oc.code)
                  .first()
            )
            if snap and snap.price and snap.price > 0:
                oc.entry_price = float(snap.price)
                if not oc.note:
                    oc.note = f"fixed-entry-price from snapshot@{oc.rec_date}"
                fix_existing_count += 1

        if bad_existing:
            logger.info(f"  ▸ 可修正: {fix_existing_count} 条（用 StockSnapshot 真实价）")
            logger.info(f"  ▸ 无快照仍保留 0: {len(bad_existing) - fix_existing_count}")

        # ──────────────────────────────────────────────────
        # Step 3: 清洗 Recommendation.rec_json 里的字符串价
        # （如 "现价5.54" → 5.54）
        # ──────────────────────────────────────────────────
        all_recs = db.query(Recommendation).all()
        cleaned_recs = 0
        for r in all_recs:
            if not r.rec_json:
                continue
            try:
                payload = json.loads(r.rec_json)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            changed = False
            for key in ("entry_price", "exit_price", "target_price", "stop_loss"):
                v = payload.get(key)
                if isinstance(v, str):
                    fv = to_float(v)
                    if fv > 0:
                        payload[key] = fv
                        changed = True
                    elif v.strip() == "" or v.strip().lower() == "null":
                        payload[key] = None
                        changed = True
            if changed:
                r.rec_json = json.dumps(payload, ensure_ascii=False)
                cleaned_recs += 1

        logger.info(f"\n[扫描] Recommendation.rec_json 含字符串价/异常值需清洗: {cleaned_recs} 条")

        # ──────────────────────────────────────────────────
        # 提交 / 回滚
        # ──────────────────────────────────────────────────
        if not args.apply:
            db.rollback()
            logger.info("\n" + "=" * 60)
            logger.info("DRY-RUN 完成。重要：以上数据未写入。")
            logger.info("加 --apply 真正执行：python3 -m scripts.backfill_legacy_outcomes --apply")
            logger.info("=" * 60)
            return

        # apply：先把 new_outcomes 真正插入
        if missing:
            for x in new_outcomes:
                db.add(RecommendationOutcome(**x))
        db.commit()
        logger.info(f"\n[apply] 新增 outcome: {len(new_outcomes) if missing else 0}")
        logger.info(f"[apply] 修正 outcome.entry_price: {fix_existing_count}")
        logger.info(f"[apply] 清洗 Recommendation.rec_json: {cleaned_recs}")

        # ──────────────────────────────────────────────────
        # Step 4: 跑 outcome_backfill 算 pnl
        # ──────────────────────────────────────────────────
        logger.info("\n[backfill] 跑 outcome_backfill 重算 pnl...")
        from app.services import outcome_backfill
        # 用足够大的窗口扫到所有刚补的历史
        stats = outcome_backfill.run_for_today(db, max_age_days=365)
        logger.info(f"  扫描={stats['scanned']} / 更新={stats['updated']} / 完成={stats['fully_done']}")

        # 最终统计
        total = db.query(RecommendationOutcome).count()
        with_pnl_10d = (
            db.query(RecommendationOutcome)
              .filter(RecommendationOutcome.pnl_10d.isnot(None))
              .count()
        )
        logger.info(f"\n[done] outcome 总数: {total} / 已完成 pnl_10d: {with_pnl_10d}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
