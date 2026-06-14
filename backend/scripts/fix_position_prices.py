"""
fix_position_prices.py
─────────────────────────────────────────────────────────────
校验并修正 positions.json 里所有持仓（open + closed + watchlist +
pending_sells）的价格字段，以 DB 里的 StockSnapshot 作为真值源头。

数据源优先级：
  1. DB StockSnapshot 表（pipeline 实际抓取过的历史收盘价，最可靠）
  2. AkShare 历史行情兜底（DB 没有该日期/股票时）

校验规则（容忍 TOL=6%，覆盖涨跌停 + 盘中波动）：
  - entry_price: 偏离当日 snapshot 价 > 6% → 改为当日 snapshot 价
  - exit_price : 同上
  - highest_price: 若高于持仓期间任一日 snapshot 价 * 1.06 → 改回期间最大 snapshot 价

然后重算 unrealized_pnl（open）、realized_pnl + days_held（closed），
并刷新 history_stats 里的胜率/平均收益等统计。

原 JSON 会先备份为 positions.json.bak_<timestamp>。

用法（在 backend/ 下运行）：
  source .venv/bin/activate
  python -m scripts.fix_position_prices [--dry-run]

--dry-run  ：只打印异常，不改写文件。
"""
import json
import logging
import os
import shutil
import sys
from datetime import datetime, timedelta

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(HERE)
LEGACY_DIR = os.path.join(BACKEND_DIR, "legacy")
POSITIONS_FILE = os.path.join(LEGACY_DIR, "data", "positions.json")

# 把 legacy 加入 sys.path，便于复用 trading_calendar / no_proxy_call 等工具
if LEGACY_DIR not in sys.path:
    sys.path.insert(0, LEGACY_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from utils.no_proxy_http import no_proxy_call  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models.snapshot import StockSnapshot  # noqa: E402
from app.models.position import Position  # noqa: E402

# 偏离容忍度：A 股涨跌停是 10%，盘中价格相对收盘偏离 6% 已经相当大了，
# 超过这个阈值基本可以判定为 AI 编造的价格。
TOL = 0.06


def _nf(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        import re
        m = re.search(r"-?\d+(\.\d+)?", str(v or ""))
        return float(m.group()) if m else default


def _to_akshare_symbol(code: str) -> str:
    """AkShare 要求纯 6 位数字，无前缀"""
    return "".join(ch for ch in str(code) if ch.isdigit())[:6]


_db_cache = {}    # (code, start, end) -> {date_str: close_price}


def _fetch_from_db(db, code: str, start: str, end: str):
    """从 StockSnapshot 表拉某股票在日期区间内的全部收盘价"""
    key = (code, start, end)
    if key in _db_cache:
        return _db_cache[key]
    rows = (
        db.query(StockSnapshot.date, StockSnapshot.price)
          .filter(StockSnapshot.code == code)
          .filter(StockSnapshot.date >= start)
          .filter(StockSnapshot.date <= end)
          .all()
    )
    result = {d.strftime("%Y-%m-%d"): _nf(p) for d, p in rows if p}
    _db_cache[key] = result
    return result


def _fetch_from_akshare(code: str, start: str, end: str):
    """DB 没有时的兜底：AkShare 历史 K 线，返回 {date_str: {open,high,low,close}}"""
    try:
        import akshare as ak
        sym = _to_akshare_symbol(code)
        df = no_proxy_call(
            ak.stock_zh_a_hist,
            symbol=sym,
            period="daily",
            start_date=start.replace("-", ""),
            end_date=end.replace("-", ""),
            adjust="",
        )
    except Exception as e:
        logger.debug(f"  {code} AkShare 兜底失败: {type(e).__name__}: {str(e)[:80]}")
        return {}
    if df is None or df.empty:
        return {}
    date_col = next((c for c in df.columns if c in ("日期", "date", "trade_date")), df.columns[0])
    close_col = next((c for c in df.columns if c in ("收盘", "close")), None)
    if not close_col:
        return {}
    return {str(row[date_col])[:10]: _nf(row[close_col]) for _, row in df.iterrows()}


def get_close_price(db, code: str, date_str: str, window_days: int = 5):
    """
    取 date_str 当日或最近一个交易日的收盘价。
    优先 DB，DB 没有再回退 AkShare。
    """
    if not date_str or not code:
        return None
    try:
        d = datetime.strptime(date_str[:10], "%Y-%m-%d")
    except ValueError:
        return None
    start = (d - timedelta(days=window_days)).strftime("%Y-%m-%d")
    end = (d + timedelta(days=1)).strftime("%Y-%m-%d")

    # Step 1: DB
    prices = _fetch_from_db(db, code, start, end)
    if prices:
        # 精确匹配
        if date_str[:10] in prices:
            return prices[date_str[:10]]
        # 最近一个交易日
        recent = sorted(k for k in prices.keys() if k <= date_str[:10])
        if recent:
            return prices[recent[-1]]

    # Step 2: AkShare 兜底
    ak_prices = _fetch_from_akshare(code, start, end)
    if ak_prices:
        if date_str[:10] in ak_prices:
            return ak_prices[date_str[:10]]
        recent = sorted(k for k in ak_prices.keys() if k <= date_str[:10])
        if recent:
            return ak_prices[recent[-1]]
    return None


def validate_price(db, code, date_str, price_field, price_val, tol=TOL):
    """
    以 DB snapshot 当日收盘价作为锚点校验 price_val。
    偏离超过 tol（默认 6%）则判定为 AI 编造，修正为 snapshot 价。
    返回 (ok, corrected_price, reason)
    """
    if not date_str or not price_val:
        return True, price_val, "skipped"
    anchor = get_close_price(db, code, date_str)
    if not anchor:
        return True, price_val, "no_data"
    p = _nf(price_val)
    if anchor <= 0:
        return True, price_val, "zero_anchor"
    deviation = abs(p - anchor) / anchor
    if deviation <= tol:
        return True, price_val, f"ok(dev={deviation*100:.1f}%)"
    return False, round(anchor, 2), f"dev={deviation*100:.1f}% vs close={anchor:.2f}"


def validate_highest(db, code, entry_date, last_date, cur_highest, tol=TOL):
    """
    持仓期间真实最高价：用 DB 里 entry_date ~ last_date 的 max(snapshot.price) 作为上限。
    cur_highest 超过 max*1.06 认为虚高，修正为 max*1.02（留 2% 盘中向上空间）。
    """
    if not (entry_date and cur_highest):
        return True, cur_highest, "skipped"
    try:
        start = entry_date[:10]
        end = (last_date or datetime.now().strftime("%Y-%m-%d"))[:10]
    except Exception:
        return True, cur_highest, "bad_date"

    prices = _fetch_from_db(db, code, start, end)
    if not prices:
        # 回退 AkShare
        prices = _fetch_from_akshare(code, start, end)
    if not prices:
        return True, cur_highest, "no_data"

    in_range = {d: v for d, v in prices.items() if start <= d <= end}
    if not in_range:
        return True, cur_highest, "no_bars"
    real_max = max(in_range.values())
    if _nf(cur_highest) > real_max * (1 + tol):
        # 留一点盘中向上空间（收盘价不等于日内最高）
        corrected = round(real_max * 1.02, 2)
        return False, corrected, f"real_max_close={real_max:.2f}"
    return True, cur_highest, "ok"


def _to_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _row_to_tracker_dict(row: Position, status: str) -> dict:
    """把 DB Position 行转换成 positions.json 兼容结构。"""
    notes = []
    if row.add_position_notes:
        try:
            notes = json.loads(row.add_position_notes)
        except Exception:
            notes = []
    return {
        "id": row.id,
        "code": row.code,
        "name": row.name or "",
        "entry_price": float(row.entry_price or 0),
        "entry_date": str(row.entry_date) if row.entry_date else "",
        "report_date": str(row.report_date) if row.report_date else "",
        "reason": row.reason or "",
        "news_title": row.news_title or "",
        "target_price": float(row.target_price or 0),
        "stop_loss": float(row.stop_loss or 0),
        "position_size": row.position_size or "",
        "holding_type": row.holding_type or "",
        "status": status,
        "current_price": float(row.current_price or row.exit_price or row.entry_price or 0),
        "highest_price": float(row.highest_price or row.current_price or row.entry_price or 0),
        "unrealized_pnl": float(row.unrealized_pnl or 0),
        "realized_pnl": float(row.realized_pnl or 0) if status == "closed" else None,
        "days_held": int(row.days_held or 0),
        "last_updated": str(row.last_updated) if row.last_updated else "",
        "exit_price": float(row.exit_price or row.current_price or 0) if status == "closed" else None,
        "exit_date": str(row.exit_date) if row.exit_date and status == "closed" else None,
        "exit_reason": row.exit_reason or "",
        "add_position_notes": notes,
    }


def merge_db_lifecycle_into_json(db, data) -> int:
    """把 DB 生命周期真值补进 JSON，避免脚本只修 JSON 子集后重算出缩水战绩。"""
    data.setdefault("open", [])
    data.setdefault("closed", [])
    existing_ids = {
        str(p.get("id") or "")
        for p in (data.get("open", []) + data.get("closed", []))
        if p.get("id")
    }
    restored = 0

    rows = db.query(Position).filter(Position.status.in_(["open", "stale", "closed"])).all()
    for row in rows:
        if row.id in existing_ids:
            continue
        if row.status == "closed":
            data["closed"].append(_row_to_tracker_dict(row, "closed"))
            restored += 1
        elif row.status in ("open", "stale"):
            if row.exit_date or (row.exit_reason or "").startswith("merged_into:"):
                continue
            data["open"].append(_row_to_tracker_dict(row, "open"))
            restored += 1
        existing_ids.add(row.id)
    return restored


def recalc_pnl(data):
    """
    在价格修正后，重新计算：
      - open 持仓：unrealized_pnl = (current - entry)/entry * 100
      - closed 持仓：realized_pnl、days_held
      - history_stats：胜率、平均收益等
    返回 (open_changed, closed_changed) 两类变动数量
    """
    open_changed = 0
    closed_changed = 0

    for pos in data.get("open", []):
        entry = _nf(pos.get("entry_price"))
        cur = _nf(pos.get("current_price"), default=entry)
        old_pnl = _nf(pos.get("unrealized_pnl"))
        new_pnl = round((cur - entry) / entry * 100, 2) if entry else 0.0
        if abs(new_pnl - old_pnl) > 0.01:
            pos["unrealized_pnl"] = new_pnl
            open_changed += 1
        # 持有天数
        if pos.get("entry_date"):
            try:
                ed = datetime.strptime(pos["entry_date"][:10], "%Y-%m-%d")
                pos["days_held"] = (datetime.now() - ed).days
            except Exception:
                pass

    for pos in data.get("closed", []):
        entry = _nf(pos.get("entry_price"))
        exit_p = _nf(pos.get("exit_price"))
        old_pnl = _nf(pos.get("realized_pnl"))
        new_pnl = round((exit_p - entry) / entry * 100, 2) if entry else 0.0
        if abs(new_pnl - old_pnl) > 0.01:
            pos["realized_pnl"] = new_pnl
            closed_changed += 1
        if pos.get("entry_date") and pos.get("exit_date"):
            try:
                ed = datetime.strptime(pos["entry_date"][:10], "%Y-%m-%d")
                xd = datetime.strptime(pos["exit_date"][:10], "%Y-%m-%d")
                pos["days_held"] = (xd - ed).days
            except Exception:
                pass

    # 刷新 history_stats
    closed = data.get("closed", [])
    pnls = [_nf(p.get("realized_pnl")) for p in closed if p.get("realized_pnl") is not None]
    wins = [p for p in pnls if p > 0]
    loss = [p for p in pnls if p <= 0]
    data["history_stats"] = {
        "total_trades": len(pnls),
        "win_count":    len(wins),
        "loss_count":   len(loss),
        "win_rate":     round(len(wins) / len(pnls) * 100, 1) if pnls else 0,
        "avg_return":   round(sum(pnls) / len(pnls), 2) if pnls else 0,
        "avg_win":      round(sum(wins) / len(wins), 2) if wins else 0,
        "avg_loss":     round(sum(loss) / len(loss), 2) if loss else 0,
        "best_trade":   max(pnls) if pnls else 0,
        "worst_trade":  min(pnls) if pnls else 0,
        "total_return": round(sum(pnls), 2),
        "last_updated": datetime.now().strftime("%Y-%m-%d"),
    }
    return open_changed, closed_changed


def main():
    dry_run = "--dry-run" in sys.argv

    if not os.path.exists(POSITIONS_FILE):
        logger.error(f"找不到 {POSITIONS_FILE}")
        sys.exit(1)

    with open(POSITIONS_FILE, encoding="utf-8") as f:
        data = json.load(f)

    db = SessionLocal()
    fixes = []   # (category, code, name, field, old, new, reason)

    restored_from_db = merge_db_lifecycle_into_json(db, data)
    if restored_from_db:
        logger.info(f"已从 DB 生命周期真值补回 {restored_from_db} 条 positions.json 缺失记录")

    def check_pos(pos, category):
        code = pos.get("code", "")
        name = pos.get("name", "")
        # entry_price
        ok, new, reason = validate_price(db, code, pos.get("entry_date"), "entry_price", pos.get("entry_price"))
        if not ok:
            fixes.append((category, code, name, "entry_price", pos.get("entry_price"), new, reason))
            if not dry_run:
                pos["entry_price"] = new
        # exit_price
        if pos.get("exit_price"):
            ok, new, reason = validate_price(db, code, pos.get("exit_date"), "exit_price", pos.get("exit_price"))
            if not ok:
                fixes.append((category, code, name, "exit_price", pos.get("exit_price"), new, reason))
                if not dry_run:
                    pos["exit_price"] = new
        # highest_price（仅 open）
        if category == "open" and pos.get("highest_price"):
            ok, new, reason = validate_highest(
                db, code, pos.get("entry_date"), pos.get("last_updated"), pos.get("highest_price")
            )
            if not ok:
                fixes.append((category, code, name, "highest_price", pos.get("highest_price"), new, reason))
                if not dry_run:
                    pos["highest_price"] = new

    for p in data.get("open", []):
        check_pos(p, "open")
    for p in data.get("closed", []):
        check_pos(p, "closed")

    # watchlist: 校验 ref_price
    for w in data.get("watchlist", []):
        code = w.get("code", "")
        ok, new, reason = validate_price(db, code, w.get("recommend_date") or w.get("added_date"), "ref_price", w.get("ref_price"))
        if not ok:
            fixes.append(("watchlist", code, w.get("name", ""), "ref_price", w.get("ref_price"), new, reason))
            if not dry_run:
                w["ref_price"] = new

    # pending_sells: 校验 exit_price（参考卖价）
    for s in data.get("pending_sells", []):
        code = s.get("code", "")
        ok, new, reason = validate_price(db, code, s.get("added_date"), "exit_price", s.get("exit_price"))
        if not ok:
            fixes.append(("pending_sells", code, s.get("name", ""), "exit_price", s.get("exit_price"), new, reason))
            if not dry_run:
                s["exit_price"] = new

    db.close()

    # 报告
    print("\n" + "=" * 80)
    print(f"扫描结果：共发现 {len(fixes)} 处异常")
    print("=" * 80)
    if fixes:
        print(f"{'类别':<14}{'代码':<8}{'名称':<12}{'字段':<16}{'原值':<10}{'新值':<10}原因")
        print("-" * 120)
        for cat, code, name, field, old, new, reason in fixes:
            print(f"{cat:<14}{code:<8}{name[:10]:<12}{field:<16}{_nf(old):<10.2f}{_nf(new):<10.2f}{reason}")
    else:
        print("全部价格都在历史行情合理区间内，无需修正。")

    # 盈亏重算（无论是否有价格修正都跑一遍，把脏 PnL 也清一下）
    open_ch, closed_ch = recalc_pnl(data)
    print("\n" + "=" * 80)
    print(f"盈亏重算：open 持仓更新 {open_ch} 条，closed 持仓更新 {closed_ch} 条")
    print("=" * 80)
    stats = data.get("history_stats", {})
    if stats:
        print(
            f"  已平仓: {stats.get('total_trades', 0)} 笔 "
            f"| 胜率: {stats.get('win_rate', 0)}% "
            f"| 平均: {stats.get('avg_return', 0):+.2f}% "
            f"| 最佳: {stats.get('best_trade', 0):+.2f}% "
            f"| 最差: {stats.get('worst_trade', 0):+.2f}% "
            f"| 累计: {stats.get('total_return', 0):+.2f}%"
        )

    needs_write = (fixes or open_ch or closed_ch or restored_from_db)
    if needs_write and not dry_run:
        bak = POSITIONS_FILE + ".bak_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(POSITIONS_FILE, bak)
        with open(POSITIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"\n✓ 原文件已备份到 {bak}")
        print(f"✓ 已写回 {POSITIONS_FILE}")

        # —— 同步到 DB positions 表（前端 /api/positions 读的是这张表）——
        db2 = SessionLocal()
        synced = 0
        try:
            all_pos = (data.get("open", []) or []) + (data.get("closed", []) or [])
            for pos in all_pos:
                pid = pos.get("id")
                if not pid:
                    continue
                row = db2.query(Position).filter(Position.id == pid).first()
                if not row:
                    continue
                row.status = pos.get("status") or row.status
                row.entry_price    = _nf(pos.get("entry_price"))    or row.entry_price
                entry_date = _to_date(pos.get("entry_date"))
                if entry_date:
                    row.entry_date = entry_date
                report_date = _to_date(pos.get("report_date"))
                if report_date:
                    row.report_date = report_date
                if pos.get("current_price") is not None:
                    row.current_price = _nf(pos.get("current_price"))
                if pos.get("highest_price") is not None:
                    row.highest_price = _nf(pos.get("highest_price"))
                if pos.get("unrealized_pnl") is not None:
                    row.unrealized_pnl = _nf(pos.get("unrealized_pnl"))
                if pos.get("realized_pnl") is not None:
                    row.realized_pnl = _nf(pos.get("realized_pnl"))
                if pos.get("exit_price") is not None:
                    row.exit_price = _nf(pos.get("exit_price"))
                if pos.get("days_held") is not None:
                    try:
                        row.days_held = int(pos.get("days_held") or 0)
                    except Exception:
                        pass
                ed = _to_date(pos.get("exit_date"))
                if ed:
                    row.exit_date = ed
                if pos.get("exit_reason") is not None:
                    row.exit_reason = pos.get("exit_reason") or ""
                synced += 1
            db2.commit()
            print(f"✓ DB positions 表已同步 {synced} 条记录")
        finally:
            db2.close()
    elif dry_run:
        print("\n[--dry-run] 本次仅扫描，未修改文件。去掉 --dry-run 即可应用修复。")
    else:
        print("\n所有数据都已是正确状态，无需写回。")


if __name__ == "__main__":
    main()
