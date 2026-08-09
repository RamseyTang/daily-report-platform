from unittest.mock import patch
from datetime import date, timedelta


def test_partial_exits_are_weighted_into_whole_trade_return(tmp_path, app_module):
    from legacy.tracker import position_tracker

    path = tmp_path / "positions.json"
    with patch.object(position_tracker, "POSITIONS_FILE", str(path)):
        tracker = position_tracker.PositionTracker()
        pos = tracker.open_position(
            code="000001",
            name="分批测试",
            entry_price=10.0,
            reason="测试",
            target_price=12.0,
            stop_loss=9.0,
            position_size="轻仓5%",
            holding_type="短线1-2周",
        )
        note = tracker.apply_reduce_position(
            pos["id"], reason="先减仓", reduce_to="剩余1%", ref_price=10.3,
        )
        closed = tracker.close_position(pos["id"], exit_price=9.471, exit_reason="清尾")

    assert note["reduced_position_pct"] == 4.0
    assert note["realized_pnl_pct_on_reduced_part"] == 3.0
    assert closed["simple_exit_pnl"] == -5.29
    assert closed["realized_pnl"] == 1.34
    assert closed["realized_account_contribution_pct"] == 0.0671
    assert closed["performance_confidence"] == "high"


def test_missing_partial_exit_price_keeps_low_confidence_terminal_basis(app_module):
    from legacy.tracker.position_tracker import PositionTracker

    performance = PositionTracker.calculate_closed_performance({
        "entry_price": 10.0,
        "initial_position_pct": 5.0,
        "position_size": "剩余1%",
        "add_position_notes": [{
            "action": "reduce",
            "size": "剩余1%",
            "previous_position_pct": 5.0,
            "new_position_pct": 1.0,
        }],
    }, 9.5)

    assert performance["weighted_realized_pnl"] is None
    assert performance["performance_confidence"] == "low"
    assert performance["missing_exit_weight_pct"] == 4.0
    assert performance["closed_position_weight_pct"] == 5.0


def test_historical_reduce_never_reincreases_position(app_module):
    from legacy.tracker.position_tracker import PositionTracker

    notes, stats = PositionTracker.normalize_position_notes([
        {"action": "reduce", "size": "剩余1%", "ref_price": 11},
        {"action": "reduce", "size": "剩余2%", "ref_price": 12},
        {"action": "reduce", "size": "剩余0.5%", "ref_price": 13},
    ], initial_pct=5, entry_price=10)

    assert [n["execution_status"] for n in notes] == ["executed", "noop", "executed"]
    assert [(n["previous_position_pct"], n["new_position_pct"]) for n in notes] == [
        (5, 1), (1, 1), (1, 0.5),
    ]
    assert stats["executed_reduces"] == 2
    assert stats["noop_reduces"] == 1


def test_performance_summary_separates_trade_return_from_risk_budget(app_module):
    from app.api.positions import _performance_summary
    from app.models.position import Position

    rows = [
        Position(realized_pnl=10, realized_account_contribution_pct=0.3),
        Position(realized_pnl=-5, realized_account_contribution_pct=-0.5),
        Position(realized_pnl=40, realized_account_contribution_pct=None),
    ]

    summary = _performance_summary(rows)
    assert summary["avg_return_pct"] == 15.0
    assert summary["without_top_winner_avg_pct"] == 2.5
    assert summary["risk_budget_contribution_pct"] == -0.2
    assert summary["contribution_profit_factor"] == 0.6
    assert summary["missing_contribution_count"] == 1


def test_watchlist_preserves_entry_evidence_and_warns_on_oversize(tmp_path, app_module):
    from legacy.tracker import position_tracker

    path = tmp_path / "positions.json"
    with patch.object(position_tracker, "POSITIONS_FILE", str(path)):
        tracker = position_tracker.PositionTracker()
        item = tracker.add_to_watchlist(
            code="000901",
            name="证据测试",
            ref_price=10,
            reason="间接产业映射",
            target_price=12,
            stop_loss=9,
            position_size="轻仓5%",
            holding_type="短线",
            evidence_level="s3",
            strategy_version="tracker-v3|manual",
            trigger_rule={"trigger_type": "pullback"},
        )
        opened = tracker.trigger_watchlist_item(item["id"], 10.1, "回踩确认")

    assert "调整为 2%" in item["position_limit_warning"]
    assert opened["position_size"] == "累计2%"
    assert opened["evidence_level"] == "S3"
    assert opened["entry_trigger_type"] == "pullback"
    assert opened["strategy_version"] == "tracker-v3|manual"


def test_position_attribution_uses_terminal_return_for_benchmark(app_module, db):
    from app.api.positions import _position_attribution
    from app.models.kline import StockKline
    from app.models.position import Position
    from app.models.snapshot import DailyIndex

    code = "000902"
    start = date.today() - timedelta(days=4)
    end = date.today() - timedelta(days=2)
    db.query(Position).filter_by(id="attribution-test").delete()
    db.query(StockKline).filter_by(code=code).delete()
    db.query(DailyIndex).filter(
        DailyIndex.index_name == "深证成指",
        DailyIndex.date.in_([start, end]),
    ).delete(synchronize_session=False)
    position = Position(
        id="attribution-test",
        code=code,
        name="归因测试",
        status="closed",
        entry_date=start,
        entry_price=10,
        exit_date=end,
        exit_price=10.5,
        highest_price=11,
        realized_pnl=20,  # 分批减仓加权收益，不能直接与同期指数比较。
    )
    db.add_all([
        position,
        StockKline(
            code=code, name="归因测试", date=end, year=end.year,
            open=10, high=12, low=9, close=10.5, volume=1000,
            adjustment_basis="unadjusted",
            source_dataset_version="test_v1",
            is_active=True,
        ),
        DailyIndex(date=start, index_name="深证成指", price=100, change_pct=0),
        DailyIndex(date=end, index_name="深证成指", price=102, change_pct=2),
    ])
    db.commit()

    result = _position_attribution(db, position)

    assert result["mfe_pct"] == 20
    assert result["mae_pct"] == -10
    assert result["terminal_return_pct"] == 5
    assert result["benchmark_return_pct"] == 2
    assert result["excess_return_pct"] == 3
