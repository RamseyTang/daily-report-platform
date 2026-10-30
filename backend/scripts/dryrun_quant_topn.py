"""只读 dry-run：对最近若干个已完成 run，用库内已有新闻评分 + 当日行情快照 + 本地因子，
跑 select_candidate_details -> quant_topn，打印每日 Top5。不调用 LLM、不联网、不写库、不发通知。
用法（backend 目录）：.venv\\Scripts\\python.exe scripts\\dryrun_quant_topn.py [run数量=8]
"""
import os, sys, json, collections
os.environ.pop("DRP_NOTIFICATIONS_ENABLED", None)
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.join(HERE, "legacy")]
from app.database import SessionLocal  # noqa
from app.models.analysis import AnalysisRun  # noqa
from app.services.pipeline_service import _snapshot_from_db, _analysis_from_db  # noqa
from app.services.quant_topn import quant_topn  # noqa
from tracker.stock_recommender import StockRecommender  # noqa
from sqlalchemy import text  # noqa

N = int(sys.argv[1]) if len(sys.argv) > 1 else 8
db = SessionLocal()
runs = (db.query(AnalysisRun).filter(AnalysisRun.status == "completed", AnalysisRun.market_snapshot_date.isnot(None))
        .order_by(AnalysisRun.id.desc()).limit(N).all())
rec = StockRecommender()
summary = []
for run in reversed(runs):
    snap = _snapshot_from_db(db, run.market_snapshot_date)
    news = _analysis_from_db(db, run.id)[0]
    fm = {}
    for r in db.execute(text("select code, technical_score, money_flow_score, valuation_score, quality_score, "
                             "composite_score, data_confidence, data_quality from stock_factors where date=:d"),
                        {"d": str(run.market_snapshot_date)}).mappings():
        fm[r["code"]] = dict(r)
    if not snap or not news:
        print(f"run {run.id} {run.run_date}: 缺快照({len(snap)})或新闻({len(news)})，跳过"); continue
    codes = rec.select_candidate_codes(snap, news, factor_map=fm)
    details = rec.select_candidate_details({c: snap[c] for c in codes if c in snap}, news, factor_map=fm)
    res = quant_topn(details, config={"top_n": 5}, factor_map=fm)
    picks = res["buy_recommendations"]
    summary.append(len(picks))
    hv = sum(1 for n in news if isinstance(n.get("score"), (int, float)) and n["score"] >= 8)
    print(f"\n=== run {run.id} 研究日 {run.run_date} 行情日 {run.market_snapshot_date} | 新闻 {len(news)} 条, >=8分 {hv} 条 | "
          f"快照 {len(snap)} 只, 因子 {len(fm)} 只, 候选 {len(details)} 只 | 入选 {len(picks)} | 排除 {res['admission_stats']['excluded']}")
    for p in picks:
        print(f"  {p['code']} {p['name']:<6} 综合分 {p['quant_score']:>7.2f} 完整度 {p.get('data_completeness')} {p['catalyst']}  参考区间 {p['trigger_condition']}  "
              f"止损 {p['stop_loss']}  目标 {p['target_price']}  | {p['reason'][:60]}")
print(f"\n汇总：{len(summary)} 个交易日，每日入选 {summary}，>=3 只的天数 {sum(x >= 3 for x in summary)}")
db.close()
