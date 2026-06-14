#!/usr/bin/env python3
"""
推荐复盘 - 持仓追踪板块端到端集成测试

模拟一个完整的数据链路：
  1. 写入 Recommendation (hold/reduce/sell)
  2. 写入对应的 StockSnapshot（模拟 1/3/5/10 个交易日后的真实价）
  3. 跑 outcome_backfill 算 pnl
  4. 调 /api/outcome/review-history API
  5. 验证 items 字段、type_summary、各类型判断质量

覆盖场景：
  - hold + 涨 → 持对
  - hold + 跌 → 应卖（最坑爹的判断）
  - hold + 一般
  - reduce + 跌 → 减得对
  - reduce + 涨 → 减错了
  - sell + 跌 → 卖得对
  - sell + 涨 → 卖飞了
  - 触发 hit_target / hit_stop
  - pnl_10d 未回填（数据不足）
  - reason 字段不同来源（logic_reason / reduce_reason / exit_reason）

运行：
  cd backend && python3 -m scripts.test_review_history

执行后所有 run_id=66666 的测试数据会被自动清理，不污染生产数据。
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from typing import List, Tuple

# 让脚本能从 backend 根目录跑
sys.path.insert(0, ".")
sys.path.insert(0, "legacy")

from app.database import init_db, SessionLocal
from app.models.recommendation_outcome import RecommendationOutcome
from app.models.stock_analysis import Recommendation
from app.models.snapshot import StockSnapshot
from app.services import outcome_backfill

TEST_RUN_ID = 66666


# ──────────────────────────────────────────────────────────
# 测试固件
# ──────────────────────────────────────────────────────────
def cleanup(db):
    """删除所有 run_id=TEST_RUN_ID 的测试痕迹"""
    test_codes = [f"T{i:03}" for i in range(20)]
    db.query(RecommendationOutcome).filter(
        RecommendationOutcome.run_id == TEST_RUN_ID
    ).delete(synchronize_session=False)
    db.query(Recommendation).filter(
        Recommendation.run_id == TEST_RUN_ID
    ).delete(synchronize_session=False)
    db.query(StockSnapshot).filter(
        StockSnapshot.code.in_(test_codes)
    ).delete(synchronize_session=False)
    db.commit()


def make_rec(db, code: str, name: str, rec_type: str, payload: dict) -> Recommendation:
    rec = Recommendation(
        run_id=TEST_RUN_ID, rec_type=rec_type, code=code, name=name,
        rec_json=json.dumps(payload, ensure_ascii=False),
    )
    db.add(rec)
    db.flush()
    return rec


def make_outcome(
    db, rec: Recommendation, rec_date: date,
    entry: float, target: float, stop: float, sector: str = "测试板块",
):
    db.add(RecommendationOutcome(
        rec_id=rec.id, run_id=TEST_RUN_ID,
        code=rec.code, name=rec.name, rec_type=rec.rec_type,
        rec_date=rec_date,
        entry_price=entry, target_price=target, stop_loss=stop,
        sector=sector, model_name="test-model", high_threshold=8.0,
    ))


def make_snapshots(db, code: str, name: str, prices: List[Tuple[date, float]]):
    """按 (date, price) 列表批量插快照"""
    for d, p in prices:
        db.add(StockSnapshot(
            date=d, code=code, name=name,
            price=p, change_pct=0, volume=0, turnover=0,
            mkt_cap=0, pe=0, pb=0,
        ))


def setup_test_data(db, base_date: date):
    """
    创建 7 个测试场景的完整数据：
      T001  hold,   涨 → 持对（pnl_10d > 1）
      T002  hold,   跌 → 应卖（pnl_10d < -3）
      T003  hold,   一般 → 中间区间
      T004  reduce, 跌 → 减得对
      T005  reduce, 涨 → 减错了
      T006  sell,   跌 → 卖得对（含触发止损）
      T007  sell,   涨 → 卖飞了（错失上涨）
      T008  hold,   pnl_10d 未到期（只有 3 天数据）
      T009  hold,   触发 target_price
    """
    cleanup(db)

    scenarios = [
        # (code, name, rec_type, payload, entry, target, stop, prices_after_entry)
        # prices_after_entry: 第 1, 2, 3, ..., 12 个交易日的收盘价
        ("T001", "持对涨", "hold",
         {"action": "继续持有", "logic_reason": "净息差修复逻辑未变，等催化兑现"},
         10.0, 12.0, 9.0,
         [10.5, 10.8, 11.2, 11.5, 11.8, 12.0, 11.7, 11.5, 11.4, 11.6, 11.7, 11.5]),

        ("T002", "应卖跌", "hold",
         {"action": "继续持有", "logic_reason": "Q1 业绩预期向好"},  # 错判
         15.0, 18.0, 13.5,
         [14.7, 14.5, 14.2, 14.0, 13.8, 13.5, 13.2, 12.9, 12.5, 12.0, 11.8, 11.6]),

        ("T003", "一般持平", "hold",
         {"action": "继续持有", "suggestion": "维持观察"},
         20.0, 24.0, 18.0,
         [20.1, 20.2, 19.8, 19.9, 20.1, 20.05, 19.95, 20.10, 20.0, 19.95, 20.1, 20.0]),

        ("T004", "减得对", "reduce",
         {"action": "建议减仓", "reduce_to": "5%", "reduce_reason": "催化已兑现，锁利润"},
         30.0, 36.0, 27.0,
         [29.5, 29.0, 28.5, 28.0, 27.5, 27.0, 26.8, 26.5, 26.2, 26.0, 25.8, 25.5]),

        ("T005", "减错了", "reduce",
         {"action": "建议减仓", "reduce_to": "10%", "reduce_reason": "估值偏高（错判）"},
         50.0, 60.0, 45.0,
         [50.5, 51.0, 52.0, 53.0, 54.0, 55.0, 55.5, 56.0, 56.5, 57.0, 57.5, 58.0]),

        ("T006", "止损对", "sell",
         {"action": "止损出局", "exit_reason": "政策反转，原买入逻辑证伪"},
         100.0, 120.0, 92.0,    # 止损 92.0
         [98.0, 95.0, 92.0, 89.0, 86.0, 84.0, 82.0, 80.0, 78.0, 77.0, 76.0, 75.0]),
                                  # ↑ pnl_3d 已 < -3% (92→100 = -8%)，触发 hit_stop

        ("T007", "卖飞了", "sell",
         {"action": "止盈出局", "exit_reason": "上涨过快，择机止盈"},
         8.0, 9.6, 7.2,
         [8.2, 8.5, 8.8, 9.0, 9.2, 9.5, 9.8, 10.0, 10.2, 10.5, 10.8, 11.0]),

        ("T008", "数据不足", "hold",
         {"action": "继续持有", "logic_reason": "短期持仓"},
         5.0, 6.0, 4.5,
         [5.1, 5.2, 5.05]),  # 只有 3 个交易日，pnl_5d / pnl_10d 应为空

        ("T009", "触发止盈", "hold",
         {"action": "继续持有", "logic_reason": "目标价临近"},
         10.0, 11.0, 9.0,    # target=11.0
         [10.5, 11.2, 10.9, 10.7, 10.5, 10.6, 10.4, 10.3, 10.5, 10.6, 10.4, 10.3]),
                              # ↑ pnl_3d 触发 hit_target（11.2 ≥ 11.0）
    ]

    for (code, name, rec_type, payload, entry, target, stop, future_prices) in scenarios:
        # 1. 建 Recommendation
        payload["code"] = code
        payload["name"] = name
        rec = make_rec(db, code, name, rec_type, payload)

        # 2. 建 outcome（pnl 留空，等 backfill 算）
        rec_date = base_date - timedelta(days=14)  # 14 天前推荐
        make_outcome(db, rec, rec_date, entry, target, stop)

        # 3. 推荐当天 + 后续 N 个"交易日"的 StockSnapshot
        # 简化：跳过周末（按工作日数 +1）
        cur = rec_date
        # 推荐当天的快照（用 entry 价）
        make_snapshots(db, code, name, [(cur, entry)])
        # 后续每个工作日 +1 价格
        for p in future_prices:
            cur = cur + timedelta(days=1)
            while cur.weekday() >= 5:  # 跳过周六周日
                cur = cur + timedelta(days=1)
            make_snapshots(db, code, name, [(cur, p)])

    db.commit()


# ──────────────────────────────────────────────────────────
# 主流程：跑 backfill + API 验证
# ──────────────────────────────────────────────────────────
def run_test():
    init_db()
    db = SessionLocal()
    base_date = date.today()

    try:
        print("=" * 60)
        print("Step 1: 注入测试数据")
        print("=" * 60)
        setup_test_data(db, base_date)
        cnt_rec = db.query(Recommendation).filter(Recommendation.run_id == TEST_RUN_ID).count()
        cnt_oc  = db.query(RecommendationOutcome).filter(RecommendationOutcome.run_id == TEST_RUN_ID).count()
        print(f"  Recommendation: {cnt_rec} 条")
        print(f"  RecommendationOutcome: {cnt_oc} 条（pnl 待回填）")

        print("\n" + "=" * 60)
        print("Step 2: 跑 outcome_backfill")
        print("=" * 60)
        # 提高 max_age_days 让 14 天前的也被扫到
        stats = outcome_backfill.run_for_today(db, max_age_days=30)
        print(f"  扫描={stats['scanned']} / 更新={stats['updated']} / 完成={stats['fully_done']}")

        # 重新拉数据看回填后效果
        ocs = (
            db.query(RecommendationOutcome)
              .filter(RecommendationOutcome.run_id == TEST_RUN_ID)
              .order_by(RecommendationOutcome.code).all()
        )
        print("\n  各场景回填结果：")
        print(f"  {'代码':<6}{'类型':<8}{'pnl_1d':<10}{'pnl_3d':<10}{'pnl_5d':<10}{'pnl_10d':<10}{'命中':<10}")
        for oc in ocs:
            hit = []
            if oc.hit_target: hit.append("✓止盈")
            if oc.hit_stop:   hit.append("✗止损")
            print(
                f"  {oc.code:<6}{oc.rec_type:<8}"
                f"{_fmt(oc.pnl_1d):<10}{_fmt(oc.pnl_3d):<10}"
                f"{_fmt(oc.pnl_5d):<10}{_fmt(oc.pnl_10d):<10}"
                f"{'/'.join(hit) or '—':<10}"
            )

        print("\n" + "=" * 60)
        print("Step 3: 调 /api/outcome/review-history API")
        print("=" * 60)
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app)

        # 3.1 全部
        r = client.get("/api/outcome/review-history?days=60&rec_type=all")
        data = r.json()["data"]
        print(f"\n  全部 (rec_type=all): items={len(data['items'])}")
        for it in data["items"]:
            v = _verdict(it)
            print(f"    {it['code']} [{it['rec_type']}] action={it['action']!r} "
                  f"pnl_5d={_fmt(it['pnl_5d'])} pnl_10d={_fmt(it['pnl_10d'])} | {v}")

        print(f"\n  type_summary:")
        for t, s in data["type_summary"].items():
            print(f"    {t}: total={s['total']}, done_10d={s['done_10d']}, "
                  f"avg_5d={_fmt(s['avg_pnl_5d'])}, avg_10d={_fmt(s['avg_pnl_10d'])}")

        # 3.2 按类型过滤
        print("\n  各 rec_type 过滤正确性：")
        for t in ("hold", "reduce", "sell"):
            r2 = client.get(f"/api/outcome/review-history?days=60&rec_type={t}")
            d2 = r2.json()["data"]
            ok = all(it["rec_type"] == t for it in d2["items"])
            print(f"    rec_type={t}: items={len(d2['items'])} 类型一致={ok}")
            assert ok, f"{t} 过滤错误"

        print("\n" + "=" * 60)
        print("Step 4: 关键断言")
        print("=" * 60)

        items_by_code = {it["code"]: it for it in data["items"]}

        # 断言 1: T001 hold + pnl_5d=18% → 持对
        t001 = items_by_code["T001"]
        assert t001["pnl_5d"] is not None and t001["pnl_5d"] > 1, f"T001 pnl_5d={t001['pnl_5d']}"
        print(f"  ✓ T001 hold 涨 {t001['pnl_5d']:+.1f}%（持对）")

        # 断言 2: T002 hold + pnl_5d 跌 → 应卖
        t002 = items_by_code["T002"]
        assert t002["pnl_5d"] is not None and t002["pnl_5d"] < -3, f"T002 pnl_5d={t002['pnl_5d']}"
        print(f"  ✓ T002 hold 跌 {t002['pnl_5d']:+.1f}%（应卖未卖）")

        # 断言 3: T004 reduce + pnl_5d 跌 → 减对
        t004 = items_by_code["T004"]
        assert t004["pnl_5d"] is not None and t004["pnl_5d"] < -1
        print(f"  ✓ T004 reduce 跌 {t004['pnl_5d']:+.1f}%（减得对）")

        # 断言 4: T005 reduce + pnl_5d 涨 → 减错
        t005 = items_by_code["T005"]
        assert t005["pnl_5d"] is not None and t005["pnl_5d"] > 3
        print(f"  ✓ T005 reduce 涨 {t005['pnl_5d']:+.1f}%（减错卖飞）")

        # 断言 5: T006 sell + 触发 hit_stop
        t006 = items_by_code["T006"]
        assert t006["hit_stop"] is True, f"T006 应触发 hit_stop, got {t006}"
        assert t006["pnl_5d"] < -1
        print(f"  ✓ T006 sell 触发止损 hit_stop={t006['hit_stop']} pnl_5d={t006['pnl_5d']:+.1f}%")

        # 断言 6: T007 sell + pnl 涨 → 卖飞
        t007 = items_by_code["T007"]
        assert t007["pnl_5d"] is not None and t007["pnl_5d"] > 3
        print(f"  ✓ T007 sell 涨 {t007['pnl_5d']:+.1f}%（卖飞）")

        # 断言 7: T008 数据不足 → pnl_5d / pnl_10d 应为 None
        t008 = items_by_code["T008"]
        assert t008["pnl_5d"] is None, f"T008 数据不足时 pnl_5d 应空，got {t008['pnl_5d']}"
        assert t008["pnl_10d"] is None
        print(f"  ✓ T008 数据不足: pnl_3d={_fmt(t008['pnl_3d'])} pnl_5d=None pnl_10d=None")

        # 断言 8: T009 触发 hit_target
        t009 = items_by_code["T009"]
        assert t009["hit_target"] is True, f"T009 应触发 hit_target"
        print(f"  ✓ T009 hold 触发止盈 hit_target={t009['hit_target']}")

        # 断言 9: reason 字段按类型正确提取
        for code, expected_keyword in [
            ("T001", "净息差"),  # hold → logic_reason
            ("T004", "锁利润"),  # reduce → reduce_reason
            ("T006", "证伪"),    # sell → exit_reason
        ]:
            it = items_by_code[code]
            assert expected_keyword in it["reason"], f"{code} reason 缺失关键词: got {it['reason']!r}"
        print(f"  ✓ reason 字段按 rec_type 正确提取（hold/reduce/sell 走不同字段）")

        # 断言 10: type_summary 数字正确
        ts = data["type_summary"]
        assert ts["hold"]["total"] >= 4, f"hold total={ts['hold']['total']}"  # T001/T002/T003/T008/T009
        assert ts["reduce"]["total"] == 2  # T004/T005
        assert ts["sell"]["total"] == 2    # T006/T007
        print(f"  ✓ type_summary 数字正确: hold={ts['hold']['total']} reduce={ts['reduce']['total']} sell={ts['sell']['total']}")

        print("\n" + "=" * 60)
        print("✅ 所有 10 项断言通过")
        print("=" * 60)

    finally:
        # 清理
        cleanup(db)
        db.close()
        print("\n[cleanup] 测试数据已清除")


def _fmt(v):
    if v is None: return "—"
    if isinstance(v, (int, float)): return f"{v:+.2f}%"
    return str(v)


def _verdict(item):
    """前端 reviewVerdict 的等价 Python 实现，用于打印"""
    pnl = item.get("pnl_5d") or item.get("pnl_3d") or item.get("pnl_1d")
    if pnl is None:
        return "待回填"
    rt = item["rec_type"]
    if rt == "hold":
        if pnl > 1:   return "✓ 持对"
        if pnl < -3:  return "✗ 应卖"
        return "⚠ 一般"
    if rt in ("reduce", "sell"):
        if pnl < -1:  return "✓ 对"
        if pnl > 3:   return "✗ 卖错"
        return "⚠ 一般"
    return "—"


if __name__ == "__main__":
    run_test()
