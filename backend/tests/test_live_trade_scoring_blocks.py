"""Every authenticated trade entry rechecks unresolved evidence at execution."""
from datetime import date
import json

import pytest


@pytest.mark.parametrize("from_advice", [False, True], ids=["manual", "old_advice"])
@pytest.mark.parametrize("action", ["buy", "sell"])
@pytest.mark.parametrize("blocked", [False, True], ids=["no_block", "active_block"])
def test_authenticated_trade_rechecks_scoring_blocks(
    app_module, db, client, auth_headers, monkeypatch, from_advice, action, blocked,
):
    from app.api import live_trading
    from app.models.analysis import AnalysisRun, ScoringReviewBlock
    from app.models.manual_ai import ManualAITask
    from app.models.live_trading import LiveAccount, LiveAdvice, LiveHolding, LiveTrade
    from app.services.scoring_terminal import digest

    code = "BLKTRADE"
    for model in (LiveTrade, LiveHolding):
        db.query(model).filter_by(account_id=1, code=code).delete(synchronize_session=False)
    account = db.get(LiveAccount, 1)
    if account is None:
        account = LiveAccount(id=1, name="isolated scoring block test")
        db.add(account)
    account.initial_capital = account.cash_balance = 100000
    account.auto_execution_paused = False
    account.strategy_code = account.strategy_profile = None
    db.add(LiveHolding(account_id=1, code=code, name="fixture", quantity=300, avg_cost=10, current_price=10))
    advice = LiveAdvice(account_id=1, actions_json=json.dumps([{
        "code": code, "name": "fixture", "action": action,
        "quantity": 100, "price": 10, "valid": True, "executed": False,
    }]))
    db.add(advice)
    db.commit()
    advice_id = advice.id
    block = run = task = None
    try:
        # The valid, unexecuted advice exists before the newer evidence block.
        if blocked:
            source = {"title": "Unknown subject"}
            run = AnalysisRun(run_date=date(2026, 10, 23), status="completed")
            db.add(run)
            db.flush()
            task = ManualAITask(run_id=run.id, task_type="pipeline_scoring", status="applied",
                                input_json="{}", output_json="{}")
            db.add(task)
            db.flush()
            block = ScoringReviewBlock(run_id=run.id, task_id=task.id, input_hash=digest({}),
                news_index=0, source_hash=digest(source), source_json=json.dumps(source),
                reason="Subject unresolved after actual source attempt", decision_block="Cannot bound new exposure risk",
                evidence_attempt_json=json.dumps({"ref": "trade-test-attempt", "source_ref": "fixture",
                    "attempted_at": "2026-10-24T10:00:00+08:00", "outcome": "Unresolved subject"}),
                status="blocked")
            db.add(block)
            db.commit()
        monkeypatch.setattr(live_trading, "_require_trading_day_for_trade", lambda: None)
        monkeypatch.setattr(live_trading, "_get_fresh_market_price", lambda *_: 10)
        payload = {"code": code, "name": "fixture", "action": action,
                   "price": 10, "quantity": 100, "source": "manual"}
        if from_advice:
            payload.update(advice_id=advice_id, action_index=0)
        assert client.post("/api/live-trading/trade", json=payload).status_code == 401
        response = client.post("/api/live-trading/trade", json=payload, headers=auth_headers)
        db.expire_all()
        denied = blocked and action == "buy"
        assert response.status_code == (409 if denied else 200), response.text
        holding = db.query(LiveHolding).filter_by(account_id=1, code=code).one()
        account = db.get(LiveAccount, 1)
        trades = db.query(LiveTrade).filter_by(account_id=1, code=code).all()
        stored = json.loads(db.get(LiveAdvice, advice_id).actions_json)[0]
        if denied:
            assert "reviewed_unscorable" in response.json()["detail"]
            assert holding.quantity == 300 and account.cash_balance == 100000
            assert not trades and stored["executed"] is False
        else:
            assert holding.quantity == (400 if action == "buy" else 200)
            assert account.cash_balance == (99000 if action == "buy" else 101000)
            assert len(trades) == 1
            assert stored["executed"] is from_advice
    finally:
        db.rollback()
        for model in (LiveTrade, LiveHolding):
            db.query(model).filter_by(account_id=1, code=code).delete(synchronize_session=False)
        db.query(LiveAdvice).filter_by(id=advice_id).delete(synchronize_session=False)
        if block is not None:
            db.query(ScoringReviewBlock).filter_by(id=block.id).delete(synchronize_session=False)
        if task is not None:
            db.query(ManualAITask).filter_by(id=task.id).delete(synchronize_session=False)
        if run is not None:
            db.query(AnalysisRun).filter_by(id=run.id).delete(synchronize_session=False)
        db.commit()
