"""持仓追踪口径回归测试。

目标：
1. 钉钉的持仓追踪必须只基于"本次 review 前持仓"
2. 今日新开仓应单独标注为"下次追踪再评估"，而不是被误判为 AI 未覆盖
"""

import os
import sys


def _ensure_legacy_path():
    legacy_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "legacy",
    )
    if legacy_dir not in sys.path:
        sys.path.insert(0, legacy_dir)


def test_build_tracking_context_separates_reviewed_and_new_positions():
    from app.services.pipeline_service import _build_tracking_context

    review_input = [
        {"id": "pos_a", "code": "000001", "name": "旧持仓A"},
        {"id": "pos_b", "code": "000002", "name": "旧持仓B"},
    ]
    current_open = [
        {"id": "pos_b", "code": "000002", "name": "旧持仓B"},
        {"id": "pos_c", "code": "000003", "name": "今日新开仓"},
    ]

    tracked, new_positions = _build_tracking_context(review_input, current_open)

    assert [p["code"] for p in tracked] == ["000001", "000002"]
    assert [p["code"] for p in new_positions] == ["000003"]

    # 必须是深拷贝，后续 tracker 交易动作不能污染 review 前快照
    tracked[0]["name"] = "被改写"
    assert review_input[0]["name"] == "旧持仓A"


def test_dingtalk_tracking_msg_uses_review_scope_not_current_holdings():
    _ensure_legacy_path()

    from notifier.dingtalk import DingTalkNotifier

    notifier = DingTalkNotifier(webhook="https://example.test/robot", secret="")
    review_positions = [
        {
            "id": "pos_a", "code": "000001", "name": "旧持仓A",
            "entry_price": 10.0, "current_price": 10.5, "unrealized_pnl": 5.0,
            "days_held": 3, "position_size": "轻仓5%", "target_price": 12.0, "stop_loss": 9.0,
        },
        {
            "id": "pos_b", "code": "000002", "name": "旧持仓B",
            "entry_price": 20.0, "current_price": 19.5, "unrealized_pnl": -2.5,
            "days_held": 5, "position_size": "中仓10%", "target_price": 24.0, "stop_loss": 18.0,
        },
    ]
    review_result = {
        "hold_reviews": [
            {"code": "000001", "name": "旧持仓A", "action": "继续持有", "suggestion": "继续观察"},
            {"code": "000002", "name": "旧持仓B", "action": "继续持有", "suggestion": "等待催化"},
        ],
        "reduce_recommendations": [],
        "sell_recommendations": [],
    }

    msg = notifier._build_tracking_msg(
        review_positions,
        review_result,
        stats={},
        date_str="2026-05-13",
        new_positions_count=2,
    )

    assert "今日新开仓 2 只将在下一次持仓追踪中评估" in msg
    assert "AI 覆盖" not in msg
    assert "未覆盖" not in msg

