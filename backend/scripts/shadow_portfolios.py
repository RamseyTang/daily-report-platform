r"""影子组合对照（portfolio-shadow-v1）CLI：只写 shadow_* 表，不下单、不推送钉钉。

  backend\.venv\Scripts\python.exe backend\scripts\shadow_portfolios.py run [--as-of 2026-11-03]
  backend\.venv\Scripts\python.exe backend\scripts\shadow_portfolios.py report
  backend\.venv\Scripts\python.exe backend\scripts\shadow_portfolios.py line     # 收盘例行的一行摘要
"""
import argparse
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "report", "line"])
    ap.add_argument("--as-of", default=None)
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    from app.database import Base, SessionLocal, engine
    from app.models import shadow_portfolio as m
    from app.services import shadow_portfolios as sp
    Base.metadata.create_all(bind=engine, tables=[m.ShadowCandidatePool.__table__, m.ShadowPortfolioEvent.__table__,
                                                  m.ShadowPortfolioDaily.__table__, m.ShadowSignalOutcome.__table__])
    db = SessionLocal()
    try:
        if args.cmd == "run":
            r = sp.run_shadow(db, args.as_of)
            print(json.dumps({"as_of": r["as_of"], "days": r["days"], "pool_days": r["pool_days"],
                              "missing_pool_days": r["missing_pool_days"]}, ensure_ascii=False))
            print(sp.summary_line(db))
        elif args.cmd == "report":
            rep = sp.report(db)
            for v in rep["variants"]:
                last = v["latest"] or {}
                print(f"{v['variant']:<20} 权益{last.get('equity', sp.NOTIONAL):>12,.2f} 收益{last.get('return_pct', 0):+.2f}% "
                      f"持仓{last.get('open_count', 0)} 待买{last.get('pending_count', 0)} 平仓{v['trades']} "
                      f"胜率{v['win_rate'] if v['win_rate'] is not None else '-'} 均值{v['avg_pnl_pct'] if v['avg_pnl_pct'] is not None else '-'}%  {v['label']}")
            print("候选池:", ", ".join(f"{p['market_date']}({p['source']},run{p['run_id']})" for p in rep["pools"]))
            for e in rep["events"][-30:]:
                print(f"  {e['trade_date']} {e['variant']:<20} {e['action']:<6} {e['code']} {e['name']} {e['price']} {e['reason']}")
            sl = rep["signal_level"]
            print("信号级（" + sl["note"] + "）")
            def fmt(b):
                f = lambda s: "-" if s["mean"] is None else f"均{s['mean']:+.2f}/中{s['median']:+.2f}/胜{s['win_rate']}%(n{s['n']})"
                return (f"{b['count']}条 成交{b['filled']}/未成{b['unfilled']}/待{b['pending']} | 限价5日 {f(b['ret5_limit'])} 10日 {f(b['ret10_limit'])}"
                        f" | 开盘5日 {f(b['ret5_open'])} 10日 {f(b['ret10_open'])}")
            print(f"  全部        {fmt(sl['total'])}")
            for k, b in sl["by_news"].items():
                print(f"  新闻{k:<6} {fmt(b)}")
            for k, b in sl["by_regime"].items():
                print(f"  环境{k:<11} {fmt(b)}")
            for k, why in rep["not_implemented"].items():
                print(f"{k}: 不可实现 — {why}")
        else:
            print(sp.summary_line(db))
    finally:
        db.close()


if __name__ == "__main__":
    main()
