"""Paper auto-mirror: tracker fills -> 模拟实盘 ledger. No network, no DingTalk."""
from datetime import timedelta

import pytest


@pytest.fixture
def paper_db(app_module, monkeypatch, tmp_path):
    from app.database import SessionLocal
    from app.models.config import SystemConfig
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveNotificationOutbox
    from app.services import paper_mirror

    monkeypatch.setenv("DRP_DEFAULT_TRADING_MODE", "paper")
    monkeypatch.setattr(paper_mirror, "JOURNAL", tmp_path / "journal.json")
    db = SessionLocal()
    for m in (LiveTrade, LiveHolding, LiveNotificationOutbox, LiveAccount):
        db.query(m).delete()
    db.query(SystemConfig).filter(SystemConfig.key.in_(["trading.mode", "paper.auto_mirror", "paper.deferred_sells"])).delete(synchronize_session=False)
    db.add(LiveAccount(id=1, name="模拟", initial_capital=200000, cash_balance=200000))
    db.commit()
    yield db
    db.rollback()
    for m in (LiveTrade, LiveHolding, LiveNotificationOutbox, LiveAccount):
        db.query(m).delete()
    db.query(SystemConfig).filter(SystemConfig.key.startswith("paper.")).delete(synchronize_session=False)
    db.commit()
    db.close()


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("flag", ["on", "off"])
def test_retired_mirror_never_writes(paper_db, monkeypatch, mode, flag):
    from app.services import paper_mirror as pm
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade
    monkeypatch.setenv("DRP_DEFAULT_TRADING_MODE", mode)
    pm._set_cfg(paper_db, "paper.auto_mirror", flag)
    queued = [{"code": "000001", "qty": 1000, "since": "2000-01-01"}]
    pm._set_cfg(paper_db, pm.DEFERRED_KEY, queued)
    request = {"status": "pending", "side": "buy", "kwargs": {"code": "000001", "name": "x", "price": 10}}
    pm._set_cfg(paper_db, pm.MIRROR_REQUEST_PREFIX + "old", request)
    paper_db.commit()
    assert not pm.mirror_enabled(paper_db)
    assert pm.mirror_buy(paper_db, code="000001", name="x", price=10) is None
    assert pm.mirror_sell(paper_db, code="000001", name="x", price=10, reason="exit") is None
    assert pm.submit_mirror(paper_db, event_id="new", side="buy", code="000001", name="x", price=10) is None
    assert pm.retry_mirrors(paper_db) == []
    assert pm.process_deferred_sells(paper_db, {"000001": {"price": 10}}) == []
    assert pm._cfg(paper_db, pm.DEFERRED_KEY) == queued
    assert pm._cfg(paper_db, pm.MIRROR_REQUEST_PREFIX + "old") == request
    assert pm._cfg(paper_db, pm.MIRROR_REQUEST_PREFIX + "new") is None
    assert paper_db.query(LiveHolding).count() == paper_db.query(LiveTrade).count() == 0
    assert paper_db.get(LiveAccount, 1).cash_balance == 200000


def test_exit_notifications_do_not_mirror(paper_db, monkeypatch):
    from app.services import paper_exit_notify, paper_mirror as pm
    def forbidden(*args, **kwargs):
        raise AssertionError("tracker must not mirror")
    monkeypatch.setattr(pm, "submit_mirror", forbidden)
    events = paper_exit_notify.build_exit_events(paper_db, [{"code": "000001", "price": 10}])
    assert len(events) == 1
    assert events[0]["scope"] == "持仓追踪"


def test_audit_reports_without_repair(paper_db):
    from app.services import paper_mirror as pm
    from app.models.live_trading import LiveAccount
    account = paper_db.get(LiveAccount, 1)
    account.cash_balance = 199900
    paper_db.commit()
    assert not pm.audit_mirror(paper_db)["ok"]
    assert account.cash_balance == 199900
    assert not paper_db.new and not paper_db.dirty and not paper_db.deleted


def test_notify_exit_leaves_existing_account_holdings_untouched(paper_db, monkeypatch):
    from app.services import paper_exit_notify, trigger_monitor as tm
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade
    paper_db.add(LiveHolding(account_id=1, code="000001", name="x", quantity=1000, avg_cost=10))
    paper_db.commit()
    monkeypatch.setattr(tm, "_configured_notification_targets", lambda db: [])
    def forbidden(*args, **kwargs):
        raise AssertionError("must not deliver notifications")
    monkeypatch.setattr(tm, "_deliver_trigger_notification_outbox", forbidden)
    paper_exit_notify.notify_post_close_exits(paper_db, [{"code": "000001", "price": 9}], deliver=False)
    assert paper_db.query(LiveHolding).one().quantity == 1000
    assert paper_db.query(LiveTrade).count() == 0
    assert paper_db.get(LiveAccount, 1).cash_balance == 200000
