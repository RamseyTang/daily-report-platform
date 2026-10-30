import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from fastapi.testclient import TestClient


def _clear_live_state(db, codes):
    from app.models.live_trading import (
        LiveAccount, LiveAdvice, LiveHolding, LiveTrade, LiveTriggerCandidate,
    )
    from app.models.recommendation_outcome import RecommendationOutcome

    db.query(RecommendationOutcome).filter(RecommendationOutcome.code.in_(codes)).delete(
        synchronize_session=False
    )
    db.query(LiveTriggerCandidate).filter(LiveTriggerCandidate.account_id == 1).delete(
        synchronize_session=False
    )
    db.query(LiveAdvice).filter(LiveAdvice.account_id == 1).delete(synchronize_session=False)
    db.query(LiveTrade).filter(LiveTrade.account_id == 1).delete(synchronize_session=False)
    db.query(LiveHolding).filter(LiveHolding.account_id == 1).delete(synchronize_session=False)
    db.query(LiveAccount).filter(LiveAccount.id == 1).delete(synchronize_session=False)
    db.commit()


def test_concurrent_advice_acceptance_executes_only_once(
    app_module, db, auth_headers, monkeypatch,
):
    from app.api import live_trading
    from app.models.live_trading import LiveAccount, LiveAdvice, LiveHolding, LiveTrade

    codes = ["CNC001"]
    _clear_live_state(db, codes)
    db.add(LiveAccount(auto_execution_paused=False, id=1, name="并发账户", initial_capital=100000, cash_balance=100000))
    advice = LiveAdvice(
        account_id=1,
        actions_json=json.dumps([{
            "code": "CNC001", "name": "并发测试", "action": "buy",
            "quantity": 100, "price": 10.0, "valid": True,
        }]),
    )
    db.add(advice)
    db.commit()
    advice_id = advice.id

    monkeypatch.setattr(live_trading, "_require_trading_day_for_trade", lambda: None)

    def slow_price(_code):
        time.sleep(0.08)
        return 10.0

    monkeypatch.setattr(live_trading, "_get_fresh_market_price", slow_price)
    payload = {
        "code": "CNC001", "name": "并发测试", "action": "buy",
        "price": 10.0, "quantity": 100, "advice_id": advice_id, "action_index": 0,
    }

    def submit():
        with TestClient(app_module) as client:
            return client.post("/api/live-trading/trade", json=payload, headers=auth_headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: submit(), range(2)))

    assert sorted(response.status_code for response in responses) == [200, 409]
    db.expire_all()
    assert db.query(LiveTrade).filter_by(account_id=1, code="CNC001").count() == 1
    holding = db.query(LiveHolding).filter_by(account_id=1, code="CNC001").one()
    account = db.query(LiveAccount).filter_by(id=1).one()
    assert holding.quantity == 100
    assert account.cash_balance == 99000
    _clear_live_state(db, codes)


def test_account_reset_clears_links_and_trade_ids_do_not_reuse(
    app_module, client, db, auth_headers, monkeypatch,
):
    from app.api import live_trading
    from app.models.live_trading import LiveAccount, LiveTrade, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.live_account_lock import allocate_live_trade_id

    codes = ["RST001", "RST002"]
    _clear_live_state(db, codes)
    db.add(LiveAccount(id=1, name="重置前", initial_capital=100000, cash_balance=99000))
    old_trade = LiveTrade(
        id=allocate_live_trade_id(db), account_id=1, code="RST001", name="旧交易",
        action="buy", price=10, quantity=100, amount=1000, source="manual",
    )
    db.add(old_trade)
    db.flush()
    candidate = LiveTriggerCandidate(
        account_id=1, tracker_item_id="reset-chain", code="RST001", name="旧候选",
        status="triggered", lifecycle_status="triggered", live_trade_id=old_trade.id,
    )
    db.add(candidate)
    db.flush()
    outcome = RecommendationOutcome(
        code="RST001", name="旧结果", rec_type="buy", rec_date=date.today(),
        live_candidate_id=candidate.id, live_trade_id=old_trade.id,
        live_execution_status="executed", live_execution_price=10,
    )
    db.add(outcome)
    db.commit()
    old_id = old_trade.id
    outcome_id = outcome.id

    response = client.post(
        "/api/live-trading/account",
        json={"initial_capital": 200000, "name": "重置后"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    db.expire_all()
    restored_outcome = db.query(RecommendationOutcome).filter_by(id=outcome_id).one()
    assert restored_outcome.live_candidate_id is None
    assert restored_outcome.live_trade_id is None
    assert restored_outcome.live_execution_status == "account_reset"
    assert db.query(LiveTriggerCandidate).filter_by(account_id=1).count() == 0

    monkeypatch.setattr(live_trading, "_require_trading_day_for_trade", lambda: None)
    monkeypatch.setattr(live_trading, "_get_fresh_market_price", lambda _code: 20.0)
    response = client.post("/api/live-trading/trade", json={
        "code": "RST002", "name": "新交易", "action": "buy",
        "price": 20.0, "quantity": 100,
    }, headers=auth_headers)
    assert response.status_code == 200, response.text
    new_trade = db.query(LiveTrade).filter_by(account_id=1, code="RST002").one()
    assert new_trade.id > old_id
    _clear_live_state(db, codes)
