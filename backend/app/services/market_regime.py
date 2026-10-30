"""大盘环境（只读）：全市场等权指数 vs MA，及站上 MA60 的股票占比（宽度）。

以 as_of 当日收盘计算，供次日新开仓使用（slots 模式：环境好 N 个仓位，环境差 M 个）。
数据不足时返回 favorable=False 并在 reason 中说明（默认按环境差处理）。
"""
from __future__ import annotations

import logging
from typing import Dict, Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)
MIN_STOCKS = 2000
MIN_DATE_STOCKS = 3000   # 当日有效K线数下限（判定交易日）


def compute_regime(db, as_of, index_ma: int = 60, breadth_min: float = 0.45) -> Dict:
    as_of = str(as_of or "")[:10]
    out: Dict = {"as_of": as_of, "favorable": False, "index": None, "index_ma": None, "index_ma_n": index_ma,
                 "breadth": None, "breadth_min": breadth_min, "stocks": 0, "reason": ""}
    try:
        n_need = max(int(index_ma), 60)
        dates = [r[0] for r in db.execute(text(
            "select date from stock_klines where date<=:d and is_active=1 group by date having count(*)>:m "
            "order by date desc limit :n"), {"d": as_of, "n": n_need, "m": MIN_DATE_STOCKS}).fetchall()][::-1]
        if len(dates) < n_need:
            out["reason"] = f"交易日数据不足（{len(dates)}/{n_need}）"
            return out
        out["as_of"] = dates[-1]
        rows = db.execute(text(
            "select code, date, close, change_pct, adjustment_basis from stock_klines "
            "where is_active=1 and date>=:a and date<=:b"), {"a": dates[0], "b": dates[-1]}).fetchall()
        pri = {"unadjusted": 0, "legacy_unknown": 1, "qfq": 2}
        best: Dict = {}
        for code, d, c, chg, basis in rows:
            if not c or c <= 0:
                continue
            k = (code, d)
            p = pri.get(basis, 9)
            if k not in best or p < best[k][2]:
                best[k] = (float(c), chg, p)
        pos = {d: i for i, d in enumerate(dates)}
        daily = [[] for _ in dates]
        series: Dict[str, Dict[int, tuple]] = {}
        for (code, d), (c, chg, p) in best.items():
            i = pos[d]
            series.setdefault(code, {})[i] = (c, chg)
            if chg is not None and p == 0 and -21 <= float(chg) <= 21:
                daily[i].append(float(chg))
        level, lv = 1.0, []
        for v in daily:
            level *= 1 + (sum(v) / len(v) / 100 if v else 0.0)
            lv.append(level)
        ma = sum(lv[-index_ma:]) / index_ma
        out["index"], out["index_ma"] = round(lv[-1], 4), round(ma, 4)
        above = tot = 0
        last = len(dates) - 1
        for code, s in series.items():
            if len(s) < 60 or last not in s:
                continue
            idx = sorted(s)[-60:]
            rel, r, prev_c = [], 1.0, None
            for i in idx:
                c, chg = s[i]
                if prev_c is not None:
                    r *= (1 + float(chg) / 100) if chg is not None and -25 <= float(chg) <= 25 else c / prev_c
                rel.append(r)
                prev_c = c
            tot += 1
            above += rel[-1] > sum(rel) / len(rel)
        out["stocks"] = tot
        if tot < MIN_STOCKS:
            out["reason"] = f"可计算宽度的股票不足（{tot}<{MIN_STOCKS}）"
            return out
        out["breadth"] = round(above / tot, 4)
        idx_ok = lv[-1] > ma
        br_ok = out["breadth"] >= breadth_min
        out["favorable"] = bool(idx_ok and br_ok)
        out["reason"] = ("指数" + ("高于" if idx_ok else "低于") + f"MA{index_ma}，宽度"
                         + ("达标" if br_ok else "不足"))
    except Exception as e:  # pragma: no cover - 防御
        logger.warning(f"[大盘环境] 计算失败，按环境差处理: {e}")
        out["reason"] = f"计算失败：{e}"
    return out


def regime_slots(regime: Optional[Dict], cfg: Dict) -> int:
    fav = int(cfg.get("regime_slots_favorable") or 5)
    unf = int(cfg.get("regime_slots_unfavorable") or 2)
    return fav if regime and regime.get("favorable") else unf


def regime_text(regime: Optional[Dict]) -> str:
    if not regime:
        return ""
    st = "有利" if regime.get("favorable") else "不利"
    parts = [f"大盘环境{st}（{regime.get('as_of')}收盘）"]
    if regime.get("index") is not None:
        parts.append(f"等权指数{regime['index']:.4f} vs MA{regime.get('index_ma_n')} {regime['index_ma']:.4f}")
    if regime.get("breadth") is not None:
        parts.append(f"站上MA60占比{regime['breadth'] * 100:.1f}%（门槛{regime.get('breadth_min', 0) * 100:.0f}%）")
    else:
        parts.append(f"宽度缺失：{regime.get('reason')}")
    if "slots" in regime:
        parts.append(f"仓位上限{regime['slots']}（已占{regime.get('occupied', 0)}，可新开{regime.get('available', 0)}）")
    return "，".join(parts)
