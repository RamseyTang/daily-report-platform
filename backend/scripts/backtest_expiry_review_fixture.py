"""Synthetic offline regression, NOT historical investment evidence. No DB/network."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
from collections import Counter
import numpy as np
from scripts import backtest_multihorizon as b


def run():
    output = {'dataset': 'synthetic rising-price fixtures; not historical performance'}
    for experiment in (False, True):
        trades = []
        for scale in (8, 10, 15):
            n = 145
            ix = np.array([str(x) for x in np.busday_offset('2026-01-01', np.arange(n))])
            c = scale * 1.004 ** np.arange(n)
            o, h, l = c*.999, c*1.05, c*.99
            l[100] = c[99]*.97
            S = (ix,o,h,l,c,c)
            ind = b.prepare('600000','fixture',S,{'600000':{ix[95]:8}}, {})
            t,_,_ = b.simulate_stock(S,ind,{d:i for i,d in enumerate(ix)},np.ones(n),
                variant='d',entry='pullback',pb_kind='ma10',window=5,horizon=5,stop=.06,
                news_th=6.5,news_lb=3,start=ix[90],end=ix[-1],macd=True,near_high=True,
                close_stop=True,cancel_ma20_down=True,trend_exit_close=True,expiry_review=experiment)
            trades.extend(t)
        done = [t for t in trades if t['done']]
        stats = b.metrics(trades,len(trades),0)
        stats['holding_days_distribution'] = dict(Counter(t['days'] for t in done))
        for k in (5,10):
            vals = [t['post_exit'][k]*100 for t in done if k in t['post_exit']]
            stats[f'post_exit_{k}d_mean_pct'] = float(np.mean(vals)) if vals else None
            stats[f'post_exit_{k}d_n'] = len(vals)
        output['S5' if experiment else 'baseline'] = stats
    return output


if __name__ == '__main__':
    print(json.dumps(run(),ensure_ascii=False,indent=2))
