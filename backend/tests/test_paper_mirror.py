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
    db.query(SystemConfig).filter(SystemConfig.key.in_(["paper.deferred_sells", "paper.auto_mirror"])).delete(synchronize_session=False)
    db.commit()
    db.close()


def test_buy_sizes_lot_100_with_fees(paper_db):
    from app.services.paper_mirror import mirror_buy, fees
    from app.models.live_trading import LiveAccount, LiveHolding
    ev = mirror_buy(paper_db, code="000001", name="平安银行", price=10.6, position_size="10%", reason="回踩到价")
    assert ev["scope"] == "模拟实盘" and ev["quantity"] == 1800
    amount = 10.6 * 1800
    assert ev["fee"] == fees(amount, "buy") == 5.19
    acc = paper_db.get(LiveAccount, 1)
    assert acc.cash_balance == round(200000 - amount - 5.19, 2)
    assert paper_db.query(LiveHolding).one().quantity == 1800


def test_same_day_sell_deferred_t_plus_1(paper_db, monkeypatch):
    from app.services import paper_mirror
    from app.models.live_trading import LiveHolding, LiveTrade
    paper_mirror.mirror_buy(paper_db, code="000002", name="万科A", price=10.0, position_size="10%")
    assert paper_mirror.mirror_sell(paper_db, code="000002", name="万科A", price=9.4, reason="止损") is None
    assert paper_mirror.deferred_codes(paper_db) == {"000002"}
    # next day: deferred sell executes on quote
    for t in paper_db.query(LiveTrade).all():
        t.traded_at = t.traded_at - timedelta(days=1)
    rows = paper_mirror._cfg(paper_db, paper_mirror.DEFERRED_KEY)
    for r in rows:
        r["since"] = "2000-01-01"
    paper_mirror._set_cfg(paper_db, paper_mirror.DEFERRED_KEY, rows)
    evs = paper_mirror.process_deferred_sells(paper_db, {"000002": {"price": 9.5}})
    assert len(evs) == 1 and evs[0]["quantity"] == 2000 and evs[0]["realized_pnl"] < 0
    assert paper_db.query(LiveHolding).count() == 0
    assert paper_mirror.deferred_codes(paper_db) == set()


def test_disabled_in_live_mode(paper_db, monkeypatch):
    from app.services.paper_mirror import mirror_buy
    monkeypatch.setenv("DRP_DEFAULT_TRADING_MODE", "live")
    assert mirror_buy(paper_db, code="000001", name="x", price=10, position_size="10%") is None


def test_disabled_by_flag(paper_db):
    from app.services.paper_mirror import mirror_buy, _set_cfg
    _set_cfg(paper_db, "paper.auto_mirror", "off")
    assert mirror_buy(paper_db, code="000001", name="x", price=10, position_size="10%") is None


def test_post_close_exit_pushes_both_scopes_without_network(paper_db, monkeypatch):
    from app.services import paper_mirror, paper_exit_notify, trigger_monitor as tm
    from app.models.live_trading import LiveTrade, LiveNotificationOutbox
    paper_mirror.mirror_buy(paper_db, code="000001", name="平安银行", price=10.0, position_size="10%")
    for t in paper_db.query(LiveTrade).all():
        t.traded_at = t.traded_at - timedelta(days=1)
    paper_db.commit()
    monkeypatch.setattr(tm, "_configured_notification_targets", lambda db: [{"webhook": "https://example.invalid/hook"}])
    delivered = []
    monkeypatch.setattr(tm, "_deliver_trigger_notification_outbox", lambda db, ids=None: delivered.append(ids))
    ids = paper_exit_notify.notify_post_close_exits(
        paper_db, [{"code": "000001", "name": "平安银行", "price": 9.3, "reason": "收盘-6%止损", "category": "hard_stop"}])
    rows = paper_db.query(LiveNotificationOutbox).filter(LiveNotificationOutbox.id.in_(ids)).all()
    titles = sorted(r.title for r in rows)
    assert titles[0].startswith("【持仓追踪】【紧急·卖出】平安银行(000001)")
    assert titles[1].startswith("【模拟实盘】【紧急·卖出】平安银行(000001)")
    sim = next(r for r in rows if r.title.startswith("【模拟实盘】"))
    assert "成交后总权益" in sim.content and "模拟盘账本，非真实下单" in sim.content
    assert delivered == [ids]