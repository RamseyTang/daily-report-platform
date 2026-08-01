"""当天持仓追踪 / 推荐摘要桥接。

把 pipeline 落库后的 Recommendation 压缩成一段短文本，供 live advice 注入。
设计目标：
- 不直接喂整份 review_result，避免 token 膨胀
- 优先突出"当前实盘持仓命中的 hold/reduce/sell"与"已进入待触发池的今日 buy 候选"
- buy 候选以 tracker JSON 的 active watchlist 为准，避免把被系统跳过的推荐喂给实盘
"""

from __future__ import annotations

import json
from typing import Iterable, Optional

from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.models.analysis import AnalysisRun
from app.models.snapshot import StockSnapshot
from app.models.stock_analysis import Recommendation
from app.repositories import position_repo
from app.utils.trading_dates import market_snapshot_date_for_run


def _safe_json_loads(s: str) -> dict:
    try:
        obj = json.loads(s) if s else {}
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _clip(text: str, limit: int = 56) -> str:
    text = str(text or "").strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _iter_live_codes(live_holdings: Optional[Iterable[dict]]) -> set[str]:
    codes = set()
    for item in live_holdings or []:
        code = str((item or {}).get("code") or "").strip()
        if code:
            codes.add(code)
    return codes


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _price_text(label: str, value) -> str:
    v = _num(value)
    return f"{label}{v:.2f}" if v > 0 else ""


def build_tracker_today_context(
    db: Session,
    *,
    live_holdings: Optional[Iterable[dict]] = None,
    run_id: Optional[int] = None,
    max_buy_items: int = 6,
    max_hold_hits: int = 6,
    max_reduce_sell_hits: int = 6,
) -> str:
    """构造一段"今日持仓追踪 / 买入推荐摘要"。

    Args:
        db: 数据库 session
        live_holdings: 当前实盘持仓，用于筛出今日 hold/reduce/sell 的相关交集
        run_id: 指定分析 run；为空则取最新 completed run
    """
    position_repo.require_tracker_state_ready(db, operation="生成 tracker 摘要")
    if run_id is None:
        run = (
            db.query(AnalysisRun)
            .filter(AnalysisRun.status == "completed")
            .order_by(desc(AnalysisRun.id))
            .first()
        )
        if not run:
            return ""
        run_id = run.id
    else:
        run = db.query(AnalysisRun).filter(AnalysisRun.id == run_id).first()

    rows = (
        db.query(Recommendation)
        .filter(Recommendation.run_id == run_id)
        .order_by(Recommendation.id.asc())
        .all()
    )
    live_codes = _iter_live_codes(live_holdings)
    run_date_str = str(run.run_date) if run and run.run_date else ""
    active_all = position_repo.list_watchlist(only_active=True)
    active_buy_items = [w for w in active_all if int(_num(w.get("run_id"))) == int(run_id or 0)]
    if not active_buy_items:
        active_buy_items = [
            w for w in active_all
            if not run_date_str or str(w.get("recommend_date") or "") == run_date_str
        ]
    if not rows and not active_buy_items:
        return ""

    rec_codes = {str(r.code or "").strip() for r in rows if r.code}
    rec_codes.update(str(w.get("code") or "").strip() for w in active_buy_items if w.get("code"))
    snapshot_prices = {}
    if run and run.run_date and rec_codes:
        snapshot_date = market_snapshot_date_for_run(run)
        snap_rows = (
            db.query(StockSnapshot)
            .filter(StockSnapshot.date == snapshot_date,
                    StockSnapshot.code.in_(list(rec_codes)))
            .all()
        )
        snapshot_prices = {
            s.code: float(s.price or 0)
            for s in snap_rows
            if s.code and s.price is not None
        }

    def _ref_price(item: dict, rec_type: str) -> float:
        code = str(item.get("code") or "").strip()
        if rec_type == "buy":
            return (
                snapshot_prices.get(code, 0.0)
                or _num(item.get("current_price"))
                or _num(item.get("entry_price"))
                or _num(item.get("ref_price"))
            )
        if rec_type in ("sell", "reduce"):
            return _num(item.get("exit_price")) or snapshot_prices.get(code, 0.0)
        return snapshot_prices.get(code, 0.0) or _num(item.get("current_price"))

    buckets: dict[str, list[dict]] = {"buy": [], "hold": [], "reduce": [], "sell": []}
    for row in rows:
        rec_type = str(row.rec_type or "").strip()
        if rec_type not in buckets or rec_type == "buy":
            continue
        payload = _safe_json_loads(row.rec_json)
        payload.setdefault("code", row.code or "")
        payload.setdefault("name", row.name or "")
        buckets[rec_type].append(payload)
    buckets["buy"] = active_buy_items

    hold_hits = [x for x in buckets["hold"] if str(x.get("code") or "") in live_codes]
    reduce_hits = [x for x in buckets["reduce"] if str(x.get("code") or "") in live_codes]
    sell_hits = [x for x in buckets["sell"] if str(x.get("code") or "") in live_codes]

    lines = [
        f"- 同日分析 run_id={run_id}：buy {len(buckets['buy'])} / "
        f"reduce {len(buckets['reduce'])} / sell {len(buckets['sell'])} / "
        f"hold {len(buckets['hold'])}",
        "- 实盘参考规则：本段是实盘 actions 的首选候选池；先处理命中持仓的 sell/reduce，再评估 buy 候选。标有“可执行当前价”的 buy 候选可直接作为实盘 buy action 候选；若不采纳，strategy_notes 必须写明原因。",
    ]

    if live_codes:
        lines.append("- 【优先处理】当前实盘持仓与今日追踪的交集：")
        if not (sell_hits or reduce_hits or hold_hits):
            lines.append("  - 无交集：当前实盘账户未命中今日 tracker 持仓结论")
        else:
            for item in sell_hits[:max_reduce_sell_hits]:
                price_s = _price_text("建议卖价", _ref_price(item, "sell"))
                lines.append(
                    f"  - sell {item.get('name')}({item.get('code')})："
                    f"{price_s + '；' if price_s else ''}"
                    f"{_clip(item.get('exit_reason') or item.get('reason') or item.get('action'))}"
                )
            for item in reduce_hits[:max_reduce_sell_hits]:
                price_s = _price_text("建议减仓价", _ref_price(item, "reduce"))
                lines.append(
                    f"  - reduce {item.get('name')}({item.get('code')})："
                    f"{price_s + '；' if price_s else ''}"
                    f"{_clip(item.get('reduce_reason') or item.get('suggestion') or item.get('action'))}"
                )
            for item in hold_hits[:max_hold_hits]:
                price_s = _price_text("当前价", _ref_price(item, "hold"))
                lines.append(
                    f"  - hold {item.get('name')}({item.get('code')})："
                    f"{price_s + '；' if price_s else ''}"
                    f"{_clip(item.get('suggestion') or item.get('logic_reason') or item.get('reason'))}"
                )

    if buckets["buy"]:
        lines.append(f"- 【首选买入候选】今日 buy 候选（前 {min(max_buy_items, len(buckets['buy']))} 只）：")
        for item in buckets["buy"][:max_buy_items]:
            trigger = item.get("trigger_condition") or item.get("catalyst") or ""
            reason = item.get("reason") or item.get("related_news") or ""
            price_s = _price_text("可执行当前价", _ref_price(item, "buy"))
            target_s = _price_text("目标", item.get("target_price"))
            stop_s = _price_text("止损", item.get("stop_loss"))
            price_parts = " ".join(p for p in (price_s, target_s, stop_s) if p)
            line = f"  - {item.get('name')}({item.get('code')})："
            if price_parts:
                line += f"{price_parts}；"
            line += _clip(reason)
            if trigger:
                line += f"；触发：{_clip(trigger, 36)}"
            lines.append(line)

    if not buckets["buy"] and not (sell_hits or reduce_hits or hold_hits):
        return ""
    return "\n".join(lines)
