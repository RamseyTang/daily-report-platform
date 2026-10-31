"""日 K 复权（回测与模拟盘共用，同一算法）。

stock_klines 以未复权价为主；除权/送转日原始收盘跳空与交易所 change_pct 不一致。
adjust_factors(): 当某日 原始涨跌 与 change_pct 相差 > tol（默认 2 个百分点）时，以 change_pct 为真实涨跌，
把该日之前的价格整体缩放，返回前复权系数（最后一根 = 1，即以 as_of 当日价格为基准）。
只用传入序列（截至 as_of），无前视；系数在信号日之前的部分随新除权事件变化，与券商前复权一致。
"""
from __future__ import annotations

import math
from typing import List, Optional, Sequence


def adjust_factors(closes: Sequence[float], chgs: Sequence[Optional[float]], tol: float = 0.02) -> List[float]:
    n = len(closes)
    if n == 0:
        return []
    f = [1.0] * n
    for i in range(1, n):
        prev, cur = closes[i - 1], closes[i]
        raw = cur / prev - 1 if prev else 0.0
        r = raw
        ch = chgs[i] if i < len(chgs) else None
        if ch is not None and not (isinstance(ch, float) and math.isnan(ch)) and abs(raw - float(ch) / 100) > tol:
            r = float(ch) / 100
        f[i] = f[i - 1] * (1 + r) / (1 + raw) if (1 + raw) else f[i - 1]
    last = f[-1] or 1.0
    return [x / last for x in f]