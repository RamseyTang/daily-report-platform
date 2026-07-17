"""结构化股票因子服务。

目标：把行情、技术指标、资金流、财务质量压缩成短字段给 AI 使用。
原则：数据缺失时中性降级，不因为某个外部源失败阻断主流程。
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from app.models.factor import StockFactor
from app.models.kline import StockKline
from app.models.snapshot import StockSnapshot
from app.utils.legacy_bridge import init_legacy_path
from app.utils.time_utils import local_today
from app.utils.trading_dates import latest_trading_day_on_or_before

logger = logging.getLogger(__name__)


def build_factor_map(
    db: Session,
    codes: Iterable[str],
    *,
    snapshot: Optional[dict] = None,
    target_date: Optional[date] = None,
    allow_remote: bool = False,
    force: bool = False,
) -> Dict[str, dict]:
    """为一组股票构建/读取结构化因子。

    allow_remote=False 时只使用本地 DB + 当前 snapshot，适合 pipeline 大批量候选；
    allow_remote=True 时允许尝试 AData/AkShare 补个股资金流、财务和历史 K 线，
    适合持仓/实盘/个股分析这类少量标的。
    """
    target_date = target_date or local_today()
    snapshot = snapshot or {}

    unique_codes = []
    seen = set()
    for code in codes or []:
        c = str(code or "").strip()
        if not c or c in seen:
            continue
        seen.add(c)
        unique_codes.append(c)

    result: Dict[str, dict] = {}
    for code in unique_codes:
        try:
            factor = _get_or_build_factor(
                db, code,
                snapshot=snapshot,
                target_date=target_date,
                allow_remote=allow_remote,
                force=force,
            )
            if factor:
                result[code] = factor
        except Exception as e:
            logger.debug(f"[factor] {code} 构建失败: {type(e).__name__} {e}")
    if result:
        db.flush()
    return result


def factor_brief(factor: Optional[dict]) -> str:
    """压缩成 prompt 可读的一小段，尽量不浪费 token。"""
    if not factor:
        return "因子缺"
    flags = _factor_flags(factor)
    bits = []
    if factor.get("technical_score") is not None:
        prefix = "技旧" if "technical_stale" in flags else (
            "技近" if flags & {"technical_close_only", "technical_close_tail"} else "技"
        )
        bits.append(f"{prefix}{factor['technical_score']:.0f}")
    if factor.get("rsi_14") is not None:
        bits.append(f"RSI{factor['rsi_14']:.0f}")
    if factor.get("macd_hist") is not None:
        bits.append(f"MACD{factor['macd_hist']:+.2f}")
    if "money_flow_missing" in flags:
        bits.append("资缺")
    elif factor.get("money_flow_score") is not None:
        bits.append(f"资{factor['money_flow_score']:.0f}")
    if "finance_missing" in flags:
        bits.append("质缺")
    elif factor.get("quality_score") is not None:
        bits.append(f"质{factor['quality_score']:.0f}")
    if factor.get("composite_score") is not None:
        bits.append(f"综{factor['composite_score']:.0f}")
    confidence = factor.get("data_confidence")
    if confidence is not None and confidence < 80:
        bits.append(f"信{confidence:.0f}")
    return "/".join(bits) if bits else "因子缺"


def _factor_flags(factor: dict) -> set[str]:
    raw = factor.get("flags_json")
    if isinstance(raw, list):
        return {str(x) for x in raw}
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return {str(x) for x in data}
        except Exception:
            return set()
    return set()


def _get_or_build_factor(
    db: Session,
    code: str,
    *,
    snapshot: dict,
    target_date: date,
    allow_remote: bool,
    force: bool,
) -> Optional[dict]:
    existing = (
        db.query(StockFactor)
          .filter(StockFactor.date == target_date, StockFactor.code == code)
          .first()
    )
    snap = snapshot.get(code, {}) if snapshot else {}
    should_enrich_sparse = allow_remote and existing and existing.data_quality != "full"
    local_history_stale = bool(
        existing
        and "ohlc_local" in str(existing.source or "")
        and "ohlc_local_close_tail" not in str(existing.source or "")
        and "ohlc_local_stale" not in str(existing.source or "")
        and _latest_local_kline_date(db, code, target_date) != target_date
    )
    if (
        existing
        and not force
        and not should_enrich_sparse
        and not local_history_stale
        and not _snapshot_newer_than_factor(snap, existing)
    ):
        return _row_to_dict(existing)

    base = _base_from_snapshot_or_db(db, code, snap, target_date)
    if not base:
        return _row_to_dict(existing) if existing else None

    history, history_source = _history_from_db(db, code, target_date=target_date, limit=90)
    history_needs_refresh = (
        len(history) < 35
        or history_source in {"ohlc_local_stale", "ohlc_local_close_tail"}
    )
    if history_needs_refresh and allow_remote:
        remote_hist = _history_from_legacy(code, days=120)
        remote_latest = _history_latest_date(remote_hist)
        local_latest = _history_latest_date(history)
        if (
            len(remote_hist) >= 35
            and remote_latest
            and (remote_latest >= target_date or not local_latest or remote_latest > local_latest)
        ):
            history = remote_hist
            history_source = "ohlc_remote" if remote_latest >= target_date else "ohlc_remote_stale"

    technical = _compute_technical(history, source=history_source)
    latest_market_date = latest_trading_day_on_or_before(local_today())
    allow_current_remote = allow_remote and target_date >= latest_market_date
    money = _fetch_money_flow(code) if allow_current_remote else {}
    finance = _fetch_finance_quality(code) if allow_current_remote else {}

    flags = []
    if len(history) < 35:
        flags.append("history_short")
    if technical.get("technical_source") == "close_only":
        flags.append("technical_close_only")
    if technical.get("technical_source") == "ohlc_local_close_tail":
        flags.append("technical_close_tail")
    if str(technical.get("technical_source") or "").endswith("_stale"):
        flags.append("technical_stale")
    if not money:
        flags.append("money_flow_missing")
    if not finance:
        flags.append("finance_missing")
    if base.get("pe") in (None, 0) or base.get("pb") in (None, 0):
        flags.append("valuation_partial")

    scores = _score_all(base, technical, money, finance, flags)
    payload = {
        **base,
        **technical,
        **money,
        **finance,
        **scores,
        "technical_as_of": _history_latest_date(history),
        "money_flow_as_of": money.get("money_flow_as_of"),
        "finance_as_of": finance.get("finance_as_of"),
        "source": _join_sources(base, technical, money, finance),
        "data_quality": _quality_label(flags),
        "flags_json": json.dumps(flags, ensure_ascii=False),
    }

    row = existing or StockFactor(date=target_date, code=code)
    for key, val in payload.items():
        if hasattr(row, key):
            setattr(row, key, val)
    if existing is None:
        db.add(row)
    return {**payload, "date": str(target_date), "code": code}


def _snapshot_newer_than_factor(snap: dict, row: StockFactor) -> bool:
    """同日内如果 snapshot 价格/换手更新了，重算一次基础分。"""
    if not snap:
        return False
    try:
        price = float(snap.get("price") or 0)
        return price > 0 and row.price is not None and abs(price - row.price) > 1e-9
    except Exception:
        return False


def _base_from_snapshot_or_db(db: Session, code: str, snap: dict, target_date: date) -> dict:
    data = dict(snap or {})
    if not data:
        row = (
            db.query(StockSnapshot)
              .filter(StockSnapshot.code == code, StockSnapshot.date <= target_date)
              .order_by(StockSnapshot.date.desc())
              .first()
        )
        if row:
            data = {
                "name": row.name, "price": row.price, "change_pct": row.change_pct,
                "turnover": row.turnover, "mkt_cap": row.mkt_cap,
                "pe": row.pe, "pb": row.pb,
            }
    if not data:
        return {}
    mkt_cap = _f(data.get("mkt_cap"))
    if mkt_cap and mkt_cap > 1e6:
        mkt_cap = mkt_cap / 1e8
    return {
        "name": str(data.get("name") or ""),
        "price": _f(data.get("price")),
        "change_pct": _f(data.get("change_pct")),
        "turnover": _f(data.get("turnover")),
        "mkt_cap": mkt_cap,
        "pe": _none_if_zero(data.get("pe")),
        "pb": _none_if_zero(data.get("pb")),
    }


def _history_from_db(
    db: Session,
    code: str,
    *,
    target_date: date,
    limit: int = 90,
) -> tuple[List[dict], str]:
    kline_rows = (
        db.query(StockKline)
          .filter(StockKline.code == code, StockKline.date <= target_date)
          .order_by(StockKline.date.desc())
          .limit(limit)
          .all()
    )
    kline_out = []
    for row in reversed(kline_rows):
        close = _f(row.close)
        if close <= 0:
            continue
        kline_out.append({
            "date": str(row.date),
            "open": _f(row.open, close),
            "high": _f(row.high, close),
            "low": _f(row.low, close),
            "close": close,
            "volume": _f(row.volume),
            "change_pct": _f(row.change_pct),
        })
    if len(kline_out) >= 5:
        latest_kline = _history_latest_date(kline_out)
        if latest_kline and latest_kline < target_date:
            tail_rows = (
                db.query(StockSnapshot)
                  .filter(
                      StockSnapshot.code == code,
                      StockSnapshot.date > latest_kline,
                      StockSnapshot.date <= target_date,
                  )
                  .order_by(StockSnapshot.date.asc())
                  .all()
            )
            for row in tail_rows:
                price = _f(row.price)
                if price <= 0:
                    continue
                kline_out.append({
                    "date": str(row.date),
                    "open": price,
                    "close": price,
                    "high": price,
                    "low": price,
                    "volume": _f(row.volume),
                    "change_pct": _f(row.change_pct),
                })
            merged_latest = _history_latest_date(kline_out)
            source = "ohlc_local_close_tail" if merged_latest == target_date else "ohlc_local_stale"
            return kline_out[-limit:], source
        return kline_out, "ohlc_local"

    rows = (
        db.query(StockSnapshot)
          .filter(StockSnapshot.code == code, StockSnapshot.date <= target_date)
          .order_by(StockSnapshot.date.desc())
          .limit(limit)
          .all()
    )
    out = []
    for row in reversed(rows):
        price = _f(row.price)
        if price <= 0:
            continue
        out.append({
            "date": str(row.date),
            "open": price,
            "close": price,
            "high": price,
            "low": price,
            "volume": _f(row.volume),
            "change_pct": _f(row.change_pct),
        })
    return out, "close_only"


def _latest_local_kline_date(db: Session, code: str, target_date: date) -> Optional[date]:
    row = (
        db.query(StockKline.date)
          .filter(StockKline.code == code, StockKline.date <= target_date)
          .order_by(StockKline.date.desc())
          .first()
    )
    return row[0] if row else None


def _history_latest_date(history: List[dict]) -> Optional[date]:
    latest = None
    for row in history or []:
        raw = row.get("date")
        try:
            parsed = raw if isinstance(raw, date) else date.fromisoformat(str(raw)[:10])
        except (TypeError, ValueError):
            continue
        if latest is None or parsed > latest:
            latest = parsed
    return latest


def _history_from_legacy(code: str, days: int = 120) -> List[dict]:
    try:
        init_legacy_path()
        from collectors.stock_universe import StockUniverse
        return StockUniverse().get_price_history(code, days=days, use_cache=True) or []
    except Exception as e:
        logger.debug(f"[factor] {code} 历史K线补源失败: {type(e).__name__} {e}")
        return []


def _compute_technical(history: List[dict], source: str = "history") -> dict:
    closes = [_f(x.get("close")) for x in history if _f(x.get("close")) > 0]
    highs = [_f(x.get("high")) for x in history if _f(x.get("close")) > 0]
    lows = [_f(x.get("low")) for x in history if _f(x.get("close")) > 0]
    volumes = [_f(x.get("volume")) for x in history if _f(x.get("close")) > 0]
    if len(closes) < 5:
        return {"technical_source": "none"}

    ma5 = _mean(closes[-5:])
    ma10 = _mean(closes[-10:]) if len(closes) >= 10 else None
    ma20 = _mean(closes[-20:]) if len(closes) >= 20 else None
    macd, macd_signal, macd_hist = _macd(closes) if len(closes) >= 35 else (None, None, None)
    rsi_14 = _rsi(closes, 14) if len(closes) >= 15 else None
    kdj_eligible = source not in {"close_only", "ohlc_local_close_tail"}
    k, d, j = (
        _kdj(highs, lows, closes)
        if kdj_eligible and len(closes) >= 9 and max(highs[-9:]) > min(lows[-9:])
        else (None, None, None)
    )
    volume_ratio = None
    if len(volumes) >= 6:
        avg_vol = _mean(volumes[-6:-1])
        volume_ratio = volumes[-1] / avg_vol if avg_vol else None

    return {
        "macd": _round(macd), "macd_signal": _round(macd_signal), "macd_hist": _round(macd_hist),
        "rsi_14": _round(rsi_14), "kdj_k": _round(k), "kdj_d": _round(d), "kdj_j": _round(j),
        "ma5": _round(ma5), "ma10": _round(ma10), "ma20": _round(ma20),
        "volume_ratio": _round(volume_ratio),
        "technical_source": source,
    }


def _fetch_money_flow(code: str) -> dict:
    # AData 是显式 opt-in 增强源；默认用 AkShare，避免“装没装都静默尝试”造成启用状态混乱。
    if _adata_enabled():
        try:
            import adata  # type: ignore
            df = adata.stock.market.get_capital_flow(stock_code=code)
            parsed = _parse_money_flow_df(df)
            if parsed:
                parsed["money_source"] = "adata"
                return parsed
        except Exception as e:
            logger.debug(f"[factor] {code} AData资金流失败，回退AkShare: {type(e).__name__} {e}")

    try:
        init_legacy_path()
        import akshare as ak
        from utils.no_proxy_http import no_proxy_call
        market = "sh" if code.startswith(("6", "9")) else "sz"
        df = no_proxy_call(ak.stock_individual_fund_flow, stock=code, market=market)
        parsed = _parse_money_flow_df(df)
        if parsed:
            parsed["money_source"] = "akshare"
            return parsed
    except Exception as e:
        logger.debug(f"[factor] {code} 资金流失败: {type(e).__name__} {e}")
    return {}


def _fetch_finance_quality(code: str) -> dict:
    if _adata_enabled():
        try:
            import adata  # type: ignore
            df = adata.stock.finance.get_core_index(stock_code=code)
            parsed = _parse_finance_df(df)
            if parsed:
                parsed["finance_source"] = "adata"
                return parsed
        except Exception as e:
            logger.debug(f"[factor] {code} AData财务质量失败，回退AkShare: {type(e).__name__} {e}")

    try:
        init_legacy_path()
        import akshare as ak
        from utils.no_proxy_http import no_proxy_call
        df = no_proxy_call(ak.stock_financial_analysis_indicator, symbol=code)
        parsed = _parse_finance_df(df)
        if parsed:
            parsed["finance_source"] = "akshare"
            return parsed
    except Exception as e:
        logger.debug(f"[factor] {code} 财务质量失败: {type(e).__name__} {e}")
    return {}


def _adata_enabled() -> bool:
    try:
        init_legacy_path()
        import config as legacy_config
        return bool(getattr(legacy_config, "ADATA_ENABLED", False))
    except Exception:
        return False


def _parse_money_flow_df(df: Any) -> dict:
    if df is None or getattr(df, "empty", True):
        return {}
    row = _latest_row(df, ["日期", "date", "trade_date", "交易日期"])
    amount = _pick(row, [
        "主力净流入", "主力净流入-净额", "主力净额", "main_net_inflow",
        "主力净流入净额", "主力净流入额",
    ])
    pct = _pick(row, [
        "主力净流入占比", "主力净占比", "主力净流入-净占比",
        "main_net_inflow_pct", "主力净比",
    ])
    parsed = {
        "main_net_inflow": _round(amount),
        "main_net_inflow_pct": _round(pct),
        "money_flow_as_of": _row_date(row, ["日期", "date", "trade_date", "交易日期"]) or local_today(),
    }
    return parsed if any(parsed.get(k) is not None for k in ("main_net_inflow", "main_net_inflow_pct")) else {}


def _parse_finance_df(df: Any) -> dict:
    if df is None or getattr(df, "empty", True):
        return {}
    row = _latest_row(df, ["日期", "报告期", "report_date", "date"])
    parsed = {
        "roe": _round(_pick(row, ["净资产收益率", "ROE", "roe", "加权净资产收益率"])),
        "gross_margin": _round(_pick(row, ["销售毛利率", "毛利率", "gross_margin"])),
        "revenue_yoy": _round(_pick(row, ["营业收入同比增长率", "营收同比", "revenue_yoy"])),
        "net_profit_yoy": _round(_pick(row, ["净利润同比增长率", "净利同比", "net_profit_yoy"])),
        "debt_to_asset": _round(_pick(row, ["资产负债率", "debt_to_asset"])),
        "finance_as_of": _row_date(row, ["日期", "报告期", "report_date", "date"]) or local_today(),
    }
    metric_keys = ("roe", "gross_margin", "revenue_yoy", "net_profit_yoy", "debt_to_asset")
    return parsed if any(parsed.get(k) is not None for k in metric_keys) else {}


def _score_all(base: dict, tech: dict, money: dict, finance: dict, flags: List[str]) -> dict:
    technical_score = _score_technical(base, tech)
    money_score = _score_money(money)
    valuation_score = _score_valuation(base)
    quality_score = _score_quality(finance)
    raw_composite = (
        technical_score * 0.35
        + valuation_score * 0.25
        + money_score * 0.20
        + quality_score * 0.20
    )
    confidence = _data_confidence(flags)
    # 缺资金流/财务/真实 OHLC 时，不能让“缺数据的中性50分”看起来和完整数据等价。
    # 折扣温和处理：不因外源失败阻断流程，但会降低候选优先级和 AI 信任度。
    composite = raw_composite - (100.0 - confidence) * 0.18
    return {
        "technical_score": round(technical_score, 1),
        "money_flow_score": round(money_score, 1),
        "valuation_score": round(valuation_score, 1),
        "quality_score": round(quality_score, 1),
        "composite_score": round(_clamp(composite), 1),
        "data_confidence": round(confidence, 1),
    }


def _score_technical(base: dict, tech: dict) -> float:
    score = 50.0
    rsi = tech.get("rsi_14")
    if rsi is not None:
        if 45 <= rsi <= 65:
            score += 15
        elif 30 <= rsi < 45:
            score += 8
        elif 65 < rsi <= 75:
            score += 2
        elif rsi > 80:
            score -= 15
        elif rsi < 30:
            score -= 8
    hist = tech.get("macd_hist")
    macd = tech.get("macd")
    signal = tech.get("macd_signal")
    if hist is not None and macd is not None and signal is not None:
        score += 12 if hist > 0 and macd > signal else -8
    price = base.get("price") or 0
    ma20 = tech.get("ma20")
    if price and ma20:
        score += 8 if price > ma20 else -5
    vr = tech.get("volume_ratio")
    chg = base.get("change_pct") or 0
    if vr is not None and 1.1 <= vr <= 3.0 and chg > 0:
        score += 8
    elif vr is not None and vr > 4.0:
        score -= 5
    return _clamp(score)


def _score_money(money: dict) -> float:
    pct = money.get("main_net_inflow_pct")
    amount = money.get("main_net_inflow")
    if pct is None and amount is None:
        return 50.0
    score = 50.0
    if pct is not None:
        score += max(-25, min(25, pct * 2.5))
    elif amount is not None:
        score += 15 if amount > 0 else -15
    return _clamp(score)


def _score_valuation(base: dict) -> float:
    score = 50.0
    pe = base.get("pe")
    pb = base.get("pb")
    if pe is not None:
        if 0 < pe <= 25:
            score += 18
        elif pe <= 45:
            score += 8
        elif pe > 80:
            score -= 20
    if pb is not None:
        if 0 < pb <= 3:
            score += 12
        elif pb <= 5:
            score += 5
        elif pb > 8:
            score -= 12
    return _clamp(score)


def _score_quality(finance: dict) -> float:
    if not finance:
        return 50.0
    score = 50.0
    roe = finance.get("roe")
    debt = finance.get("debt_to_asset")
    rev = finance.get("revenue_yoy")
    profit = finance.get("net_profit_yoy")
    gross = finance.get("gross_margin")
    if roe is not None:
        score += 15 if roe >= 12 else (5 if roe >= 6 else -8)
    if debt is not None:
        score += 8 if debt <= 45 else (-10 if debt >= 75 else 0)
    if rev is not None:
        score += 8 if rev > 10 else (-5 if rev < -10 else 0)
    if profit is not None:
        score += 10 if profit > 15 else (-8 if profit < -15 else 0)
    if gross is not None and gross > 25:
        score += 5
    return _clamp(score)


def _macd(values: List[float]) -> tuple:
    ema12 = _ema(values, 12)
    ema26 = _ema(values, 26)
    dif = [a - b for a, b in zip(ema12, ema26)]
    dea = _ema(dif, 9)
    return dif[-1], dea[-1], (dif[-1] - dea[-1]) * 2


def _ema(values: List[float], span: int) -> List[float]:
    alpha = 2 / (span + 1)
    out = []
    prev = values[0]
    for v in values:
        prev = alpha * v + (1 - alpha) * prev
        out.append(prev)
    return out


def _rsi(values: List[float], period: int = 14) -> Optional[float]:
    gains, losses = [], []
    for a, b in zip(values[:-1], values[1:]):
        diff = b - a
        gains.append(max(diff, 0))
        losses.append(abs(min(diff, 0)))
    if len(gains) < period:
        return None
    avg_gain = _mean(gains[-period:])
    avg_loss = _mean(losses[-period:])
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def _kdj(highs: List[float], lows: List[float], closes: List[float]) -> tuple:
    k, d = 50.0, 50.0
    start = max(0, len(closes) - 30)
    for i in range(start, len(closes)):
        lo = min(lows[max(0, i - 8): i + 1])
        hi = max(highs[max(0, i - 8): i + 1])
        if hi == lo:
            continue
        rsv = (closes[i] - lo) / (hi - lo) * 100
        k = k * 2 / 3 + rsv / 3
        d = d * 2 / 3 + k / 3
    return k, d, 3 * k - 2 * d


def _row_to_dict(row: StockFactor) -> dict:
    keys = [
        "date", "code", "name", "price", "change_pct", "turnover", "pe", "pb",
        "mkt_cap", "macd", "macd_signal", "macd_hist", "rsi_14", "kdj_k",
        "kdj_d", "kdj_j", "ma5", "ma10", "ma20", "volume_ratio",
        "main_net_inflow", "main_net_inflow_pct", "roe", "gross_margin",
        "revenue_yoy", "net_profit_yoy", "debt_to_asset", "technical_score",
        "money_flow_score", "valuation_score", "quality_score", "composite_score",
        "data_confidence", "source", "technical_as_of", "money_flow_as_of",
        "finance_as_of", "data_quality", "flags_json",
    ]
    out = {k: getattr(row, k, None) for k in keys}
    out["date"] = str(out["date"]) if out.get("date") else ""
    for key in ("technical_as_of", "money_flow_as_of", "finance_as_of"):
        out[key] = str(out[key]) if out.get(key) else ""
    flags = _factor_flags(out)
    expected_confidence = _data_confidence(list(flags))
    if flags and (out.get("data_confidence") is None or float(out.get("data_confidence") or 0) >= 99.999):
        # v10 旧行默认 100，但 flags_json 已经记录缺失原因；读取时也要纠偏，
        # 防止迁移未跑或历史库未回填时把 sparse 因子当作高可信数据。
        out["data_confidence"] = round(expected_confidence, 1)
    return out


def _pick(row: Any, names: List[str]) -> Optional[float]:
    for name in names:
        try:
            if name in row and row.get(name) not in ("", None, "--", "-"):
                return _f(row.get(name))
        except Exception:
            continue
    return None


def _row_date(row: Any, names: List[str]) -> Optional[date]:
    for name in names:
        try:
            value = row.get(name) if name in row else None
        except Exception:
            value = None
        if value in (None, "", "--", "-"):
            continue
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            continue
    return None


def _latest_row(df: Any, date_columns: List[str]):
    """Pick the newest dated row; providers disagree on ascending/descending order."""
    best_row = df.iloc[-1]
    best_date = _row_date(best_row, date_columns)
    for i in range(len(df)):
        row = df.iloc[i]
        row_date = _row_date(row, date_columns)
        if row_date and (best_date is None or row_date > best_date):
            best_row, best_date = row, row_date
    return best_row


def _join_sources(*parts: dict) -> str:
    sources = []
    for p in parts:
        for key in ("technical_source", "money_source", "finance_source"):
            if p.get(key):
                sources.append(p[key])
    return ",".join(dict.fromkeys(sources))


def _quality_label(flags: List[str]) -> str:
    confidence = _data_confidence(flags)
    if confidence >= 90:
        return "full"
    if confidence >= 70:
        return "partial"
    return "sparse"


def _data_confidence(flags: List[str]) -> float:
    penalties = {
        "history_short": 18.0,
        "technical_close_only": 16.0,
        "technical_close_tail": 10.0,
        "technical_stale": 24.0,
        "money_flow_missing": 14.0,
        "finance_missing": 16.0,
        "valuation_partial": 10.0,
    }
    score = 100.0
    for flag in flags or []:
        score -= penalties.get(str(flag), 6.0)
    return _clamp(score, lo=35.0, hi=100.0)


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return x if x == x else default
    except Exception:
        return default


def _none_if_zero(v: Any) -> Optional[float]:
    x = _f(v)
    return x if x != 0 else None


def _round(v: Any, digits: int = 4) -> Optional[float]:
    if v is None:
        return None
    try:
        return round(float(v), digits)
    except Exception:
        return None


def _mean(values: List[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))
