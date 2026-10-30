import importlib.util, os
import numpy as np

_p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "backtest_multihorizon.py")
_s = importlib.util.spec_from_file_location("bmh", _p)
bmh = importlib.util.module_from_spec(_s)
_s.loader.exec_module(bmh)


def test_sma_and_adjust():
    assert np.isnan(bmh.sma(np.arange(5.0), 3)[1])
    assert bmh.sma(np.arange(5.0), 3)[-1] == 3.0
    close = np.array([10.0, 10.5, 5.5, 5.6])          # 10 送 10 → 跳空，但 change_pct 只有 +4.76%
    f = bmh.adjust_series(close, [float("nan"), 5.0, 4.76, 1.82])
    adj = close * f
    assert abs(adj[2] / adj[1] - 1.0476) < 1e-3
    assert f[-1] == 1.0


def _series(n=120):
    ix = np.array([f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(n)])
    c = 10 * 1.01 ** np.arange(n)                     # 稳定上升趋势
    o, h, l = c * 0.999, c * 1.01, c * 0.99
    return ix, o, h, l, c


def test_pullback_fill_uses_only_prior_day_level_and_no_lookahead():
    ix, o, h, l, c = _series()
    k = 100                                           # 第 k 天大跌回踩 MA10
    l = l.copy(); l[k] = c[k - 1] * 0.85
    S = (ix, o, h, l, c, c)
    ind = bmh.prepare("600000", "X", S, {"600000": {ix[95]: 8.0}}, {})
    cal_pos = {d: i for i, d in enumerate(ix)}
    bench = np.ones(len(ix))
    T, sig, unf = bmh.simulate_stock(S, ind, cal_pos, bench, variant="c", entry="pullback", pb_kind="ma10", window=10,
                                     horizon=5, stop=0.5, news_th=6.5, news_lb=3, start=ix[90], end=ix[-1])
    assert sig >= 1
    t = [t for t in T if t["done"]][0]
    assert t["entry"] == ix[k]
    lvl = ind["ma10"][k - 1] * 1.01                   # 挂单价只依赖前一日
    assert t["ret"] < c[k + 4] / lvl                  # 成交价不优于挂单价
    assert t["sig"] < t["entry"]


def test_negative_news_blocks_entry():
    ix, o, h, l, c = _series()
    S = (ix, o, h, l, c, c)
    ind = bmh.prepare("600000", "X", S, {"600000": {ix[95]: 8.0}}, {"600000": {ix[95]: 7.0}})
    T, sig, _ = bmh.simulate_stock(S, ind, {d: i for i, d in enumerate(ix)}, np.ones(len(ix)), variant="c",
                                   entry="immediate", pb_kind="ma10", window=5, horizon=5, stop=0.06, news_th=6.5,
                                   news_lb=3, start=ix[90], end=ix[-1])
    assert sig == 0 and T == []
