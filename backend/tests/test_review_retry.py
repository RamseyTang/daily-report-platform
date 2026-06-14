"""持仓 review 缺失补跑回归测试。"""

import json
import os
import sys


def _ensure_legacy_path():
    legacy_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "legacy",
    )
    if legacy_dir not in sys.path:
        sys.path.insert(0, legacy_dir)


def test_review_positions_retries_only_missing_holdings(monkeypatch):
    _ensure_legacy_path()

    import tracker.position_tracker as pt_mod
    from tracker.stock_recommender import StockRecommender

    monkeypatch.setattr(pt_mod, "PositionTracker", lambda: object())

    recommender = StockRecommender()
    monkeypatch.setattr(
        recommender,
        "_build_news_summary",
        lambda analyzed_news, n=10: "今日资讯摘要",
    )
    monkeypatch.setattr(
        recommender,
        "_build_historical_performance",
        lambda tracker: "历史复盘摘要",
    )

    calls = []

    def fake_call(prompt, max_tokens=2000, system=None, **kwargs):
        calls.append(prompt)
        if "甲(000001)" in prompt and "乙(000002)" in prompt:
            # 首次批量返回时故意漏掉 000002，模拟截断/半包
            return json.dumps({
                "hold_reviews": [
                    {"code": "000001", "name": "甲", "action": "继续持有", "suggestion": "保留"}
                ],
                "reduce_recommendations": [],
                "sell_recommendations": [],
            }, ensure_ascii=False)
        if "乙(000002)" in prompt and "甲(000001)" not in prompt:
            return json.dumps({
                "hold_reviews": [
                    {"code": "000002", "name": "乙", "action": "继续持有", "suggestion": "补跑成功"}
                ],
                "reduce_recommendations": [],
                "sell_recommendations": [],
            }, ensure_ascii=False)
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(recommender, "_call_llm", fake_call)

    open_positions = [
        {
            "id": "pos_a", "code": "000001", "name": "甲",
            "entry_price": 10.0, "current_price": 10.5, "unrealized_pnl": 5.0,
            "days_held": 3, "target_price": 12.0, "stop_loss": 9.0, "reason": "逻辑A",
        },
        {
            "id": "pos_b", "code": "000002", "name": "乙",
            "entry_price": 20.0, "current_price": 19.8, "unrealized_pnl": -1.0,
            "days_held": 6, "target_price": 24.0, "stop_loss": 18.0, "reason": "逻辑B",
        },
    ]
    snapshot = {
        "000001": {"price": 10.5, "change_pct": 1.2, "turnover": 3.0},
        "000002": {"price": 19.8, "change_pct": -0.5, "turnover": 2.1},
    }

    result = recommender.review_positions(
        open_positions,
        analyzed_news=[],
        snapshot=snapshot,
        retrospect_context="",
    )

    assert [item["code"] for item in result["hold_reviews"]] == ["000001", "000002"]
    assert len(calls) == 2, "应先跑主批，再只对缺失股票补跑一次"
    assert "甲(000001)" in calls[0] and "乙(000002)" in calls[0]
    assert "乙(000002)" in calls[1] and "甲(000001)" not in calls[1]
