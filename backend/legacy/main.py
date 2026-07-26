"""
A股每日资讯投资报告 - 主入口
运行方式：
  python main.py           # 立即生成
  python main.py --schedule  # 每天17:00定时
"""

import argparse
import logging
import os
import time
from copy import deepcopy
from datetime import datetime

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from collectors.news_collector   import NewsCollector
from collectors.akshare_collector import AkshareCollector
from collectors.macro_collector  import MacroCollector
from collectors.stock_universe   import StockUniverse
from utils.trading_calendar      import is_trading_day, next_trading_day, trading_status
from analyzer.claude_analyzer    import ClaudeAnalyzer
from tracker.position_tracker    import PositionTracker
from tracker.stock_recommender   import StockRecommender
from notifier.dingtalk           import DingTalkNotifier

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("daily_report.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)


def _strict_bool(value) -> bool:
    return value is True or str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _snapshot_ref_price(snapshot: dict, code: str) -> float:
    """Legacy watcher admission uses only the captured market snapshot price."""
    try:
        price = float((snapshot.get(code) or {}).get("price") or 0)
    except (AttributeError, TypeError, ValueError):
        return 0.0
    return price if price > 0 else 0.0


def _watchlist_execution_fields(rec: dict) -> dict:
    """Pass raw execution constraints through the legacy tracker unchanged."""
    keys = (
        "confirm_condition", "volume_condition", "all_of", "any_of",
        "execution_condition", "entry_condition", "market_condition",
        "sector_condition", "industry_condition",
    )
    return {key: rec.get(key) for key in keys if rec.get(key) not in (None, "", [], {})}


def _position_identity(position: dict) -> str:
    if not isinstance(position, dict):
        return ""
    return str(position.get("id") or position.get("code") or "")


def _clone_positions(positions: list | None) -> list:
    return [deepcopy(p) for p in (positions or []) if isinstance(p, dict)]


def _build_tracking_context(review_input_positions: list | None, current_open_positions: list | None) -> tuple[list, list]:
    tracked = _clone_positions(review_input_positions)
    tracked_ids = {_position_identity(p) for p in tracked if _position_identity(p)}
    new_positions = []
    for pos in current_open_positions or []:
        ident = _position_identity(pos)
        if ident and ident not in tracked_ids:
            new_positions.append(deepcopy(pos))
    return tracked, new_positions


def _with_platform_db(fn_name: str, *args, **kwargs):
    """Best-effort bridge from legacy CLI into platform DB sync helpers."""
    try:
        import sys as _sys
        backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if backend_dir not in _sys.path:
            _sys.path.insert(0, backend_dir)
        from app.database import init_db, SessionLocal
        from app.services import pipeline_service

        init_db()
        db = SessionLocal()
        try:
            fn = getattr(pipeline_service, fn_name)
            return fn(db, *args, **kwargs)
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"  [平台同步] {fn_name} 失败（legacy 流程继续）: {e}")
        return None


def _hydrate_tracker_from_platform_db(tracker):
    """legacy 直跑时也先按平台 DB 真值补齐持仓生命周期。"""
    restored_open = _with_platform_db("_restore_db_positions_into_tracker", tracker) or 0
    restored_closed = _with_platform_db("_restore_db_closed_positions_into_tracker", tracker) or 0
    if restored_open or restored_closed:
        logger.info(
            f"  [平台同步] 补齐持仓 open/stale {restored_open} 条，closed {restored_closed} 条"
        )


def _sync_tracker_to_platform_db(tracker, review_result):
    """legacy 直跑完成交易动作后，把 tracker JSON 回写平台 DB。"""
    synced = _with_platform_db("_sync_positions_to_db", tracker, review_result=review_result)
    if synced is not None:
        logger.info("  [平台同步] tracker JSON 已回写 DB positions")


def generate_report():
    logger.info("=" * 60)
    logger.info(f"开始生成报告 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # ── Step 1: 采集新闻（含巨潮）──────────────────────────────
    logger.info("[1/6] 采集新闻资讯...")
    news_collector = NewsCollector()
    raw_news = news_collector.collect()
    logger.info(f"  原始资讯: {len(raw_news)} 条")

    # ── Step 2: 采集行情 + 宏观 ────────────────────────────────
    logger.info("[2/6] 采集行情与宏观数据...")
    market_data = AkshareCollector().collect()
    macro_data  = MacroCollector().collect()

    # ── Step 3: 采集全量A股行情快照 ───────────────────────────
    logger.info("[3/6] 采集全量A股行情快照...")
    universe = StockUniverse()
    snapshot = universe.get_market_snapshot(use_cache=True)
    logger.info(f"  行情快照: {len(snapshot)} 只")

    # ── Step 4: AI分析资讯（新闻批量打分）──────────────────────
    logger.info("[4/6] AI分析资讯打分...")
    analyzer      = ClaudeAnalyzer()
    analyzed_news = analyzer.analyze_batch(raw_news, market_data, macro_data)
    from config import HIGH_VALUE_THRESHOLD as _HVT, MID_VALUE_THRESHOLD as _MVT
    high_value    = [n for n in analyzed_news if n.get("score", 0) >= _HVT]
    mid_value     = [n for n in analyzed_news if _MVT <= n.get("score", 0) < _HVT]
    logger.info(f"  高价值: {len(high_value)} 条 | 中价值: {len(mid_value)} 条")

    summary    = analyzer.generate_summary(analyzed_news, market_data)
    risks      = analyzer.generate_risks(analyzed_news, market_data)
    operations = analyzer.generate_operation_table(analyzed_news)

    # ── Step 5: 持仓追踪 + 股票推荐（一次API调用）─────────────
    logger.info("[5/6] 持仓追踪 + 股票推荐...")
    tracker    = PositionTracker()
    _hydrate_tracker_from_platform_db(tracker)
    recommender= StockRecommender()

    # 5a. 更新持仓现价
    tracker.update_prices(snapshot)

    # 5b. 对现有持仓做追踪评估（一次API）
    open_positions = tracker.get_open_positions()
    review_input_positions = _clone_positions(open_positions)
    review_result  = {}
    if open_positions:
        review_result = recommender.review_positions(review_input_positions, analyzed_news, snapshot)
        # 卖出建议统一进入待卖池，避免旧 CLI 绕过分钟确认和周期保护。
        for sell in review_result.get("sell_recommendations", []):
            if sell.get("urgency") == "high":
                pos_id = next(
                    (p["id"] for p in open_positions if p["code"] == sell.get("code")), None
                )
                if pos_id:
                    tracker.add_to_pending_sells(
                        position_id=pos_id,
                        code=sell.get("code", ""),
                        name=sell.get("name", ""),
                        exit_price=snapshot.get(sell.get("code", ""), {}).get("price", 0),
                        exit_reason=sell.get("exit_reason", "AI推荐止损"),
                        urgency=sell.get("urgency", "high"),
                        trigger_condition=sell.get("trigger_condition", ""),
                        execute_on_next_quote=_strict_bool(sell.get("execute_on_next_quote")),
                        exit_reason_category=sell.get("exit_reason_category", ""),
                    )

    # 5c. 生成新的买入推荐（一次API）
    rec_result = recommender.recommend_buys(
        analyzed_news=analyzed_news,
        snapshot=snapshot,
        positions_summary=tracker.get_summary(),
        market_data=market_data,
    )

    # 5d. 判断今日是否为交易日，决定写持仓还是待买区
    today_is_trading = is_trading_day()
    trade_stat       = trading_status()
    next_td          = next_trading_day()
    logger.info(
        f"  [交易日历] 今日{'是' if today_is_trading else '非'}交易日 "
        f"| 状态:{trade_stat} | 下一交易日:{next_td}"
    )

    if today_is_trading:
        logger.info("  [待买区] 交易日不再由流程直接激活，交给盘中待触发监控执行")

    # 记录总仓位警告
    total_pos_after = rec_result.get("total_position_after", 0)
    if total_pos_after > 80:
        logger.warning(
            f"  [仓位预警] AI推荐后预估总仓位 {total_pos_after}%，超过80%上限！"
            f"推荐仅基于空仓计算，请根据自身实际可用资金比例调整。"
        )

    # 处理今日AI推荐
    for rec in rec_result.get("buy_recommendations", []):
        code = rec.get("code", "")
        if not code:
            continue

        is_add = _strict_bool(rec.get("is_add_position"))

        # 加仓：标的已在持仓中，也先进入待触发池，不在流程里立即加仓
        if is_add:
            existing = next((p for p in tracker.get_open_positions()
                             if p["code"] == code), None)
            if existing:
                ref_price = _snapshot_ref_price(snapshot, code)
                if ref_price <= 0:
                    logger.warning("  [加仓候选] %s(%s) 缺少当日行情快照，禁止使用 AI/持仓价", rec.get("name", code), code)
                    continue
                tracker.add_to_watchlist(
                    code=code, name=rec.get("name", code), ref_price=ref_price,
                    reason=rec.get("reason", "AI建议加仓"),
                    target_price=rec.get("target_price", 0) or existing.get("target_price", 0),
                    stop_loss=rec.get("stop_loss", 0) or existing.get("stop_loss", 0),
                    position_size=rec.get("position_size", ""),
                    holding_type=rec.get("holding_type", existing.get("holding_type", "")),
                    news_title=rec.get("related_news", ""),
                    recommend_date=datetime.now().strftime("%Y-%m-%d"),
                    catalyst=rec.get("catalyst", ""),
                    is_add_position=True,
                    target_position_id=existing["id"],
                    trigger_condition=rec.get("trigger_condition", ""),
                    invalidate_condition=rec.get("invalidate_condition", ""),
                    catalyst_eta_days=rec.get("catalyst_eta_days", 0) or 0,
                    max_active_days=rec.get("max_active_days", 21) or 21,
                    candidate_valid_days=rec.get("candidate_valid_days", 0) or 0,
                    holding_plan=rec,
                    trigger_rule=rec.get("trigger_rule") if isinstance(rec.get("trigger_rule"), dict) else None,
                    **_watchlist_execution_fields(rec),
                )
                logger.info(f"  [加仓候选] {rec.get('name', code)}({code}) 已进入待触发池")
            continue   # 加仓不走下面的开仓逻辑

        # 新建仓：持仓和待买区都没有才处理
        in_open      = any(p["code"] == code for p in tracker.get_open_positions())
        in_watchlist = any(w["code"] == code for w in tracker.get_watchlist())
        if in_open or in_watchlist:
            logger.debug(f"  [跳过重复] {code} 已在持仓或待买区")
            continue

        ref_price = _snapshot_ref_price(snapshot, code)
        if ref_price <= 0:
            logger.warning("  [买入候选] %s(%s) 缺少当日行情快照，禁止使用 AI entry_price", rec.get("name", code), code)
            continue

        tracker.add_to_watchlist(
            code           = code,
            name           = rec.get("name", code),
            ref_price      = ref_price,
            reason         = rec.get("reason", ""),
            target_price   = rec.get("target_price", ref_price * 1.2),
            stop_loss      = rec.get("stop_loss",    ref_price * 0.92),
            position_size  = rec.get("position_size", "轻仓5%"),
            holding_type   = rec.get("holding_type",  "中线3-6月"),
            news_title     = rec.get("related_news", ""),
            recommend_date = datetime.now().strftime("%Y-%m-%d"),
            catalyst       = rec.get("catalyst", ""),
            trigger_condition=rec.get("trigger_condition", ""),
            invalidate_condition=rec.get("invalidate_condition", ""),
            catalyst_eta_days=rec.get("catalyst_eta_days", 0) or 0,
            max_active_days=rec.get("max_active_days", 21) or 21,
            candidate_valid_days=rec.get("candidate_valid_days", 0) or 0,
            holding_plan=rec,
            trigger_rule=rec.get("trigger_rule") if isinstance(rec.get("trigger_rule"), dict) else None,
            **_watchlist_execution_fields(rec),
        )
        if today_is_trading:
            logger.info(f"  [买入候选] {rec.get('name', code)}({code}) 已进入待触发池，不立即开仓")

    tracking_positions, new_tracking_positions = _build_tracking_context(
        review_input_positions,
        tracker.get_open_positions(),
    )
    _sync_tracker_to_platform_db(tracker, review_result)

    # ── Step 6: PDF 模块停用 ───────────────────────────────────
    output_path = None
    logger.info("[6/7] PDF 模块已停用，跳过报告文件生成")

    # ── Step 7: 钉钉推送 ───────────────────────────────────────
    try:
        notifier = DingTalkNotifier()
        if notifier.has_targets:
            logger.info("[7/7] 推送钉钉通知...")
            notifier.send_daily_report(
                rec_result       = rec_result,
                open_positions   = tracking_positions,
                review_result    = review_result,
                operations       = operations,
                tracker_stats    = tracker.get_stats(),
                watchlist        = tracker.get_watchlist(),
                is_trading_day   = today_is_trading,
                next_trading_day = str(next_td),
                report_date      = datetime.now().strftime("%Y-%m-%d"),
                new_positions_count = len(new_tracking_positions),
            )
        else:
            logger.info("[7/7] 未配置 DINGTALK_WEBHOOK，跳过推送")
    except Exception as e:
        logger.warning(f"  钉钉推送失败（不影响主流程）: {e}")

    logger.info("=" * 60)
    return output_path


def main():
    parser = argparse.ArgumentParser(description="A股每日资讯投资报告生成器")
    parser.add_argument("--schedule", action="store_true")
    parser.add_argument("--time",     default="17:00")
    args = parser.parse_args()

    if args.schedule:
        try:
            import schedule
            logger.info(f"定时模式: 每天 {args.time} 生成报告")
            schedule.every().day.at(args.time).do(generate_report)
            while True:
                schedule.run_pending()
                time.sleep(60)
        except ImportError:
            logger.warning("未安装 schedule，直接运行一次")
            generate_report()
    else:
        generate_report()


if __name__ == "__main__":
    main()
