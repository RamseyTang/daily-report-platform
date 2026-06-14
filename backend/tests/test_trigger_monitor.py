import json
import time
from datetime import date, datetime


def _watch_item(**overrides):
    today = datetime.now().strftime("%Y-%m-%d")
    item = {
        "id": "watch_000001_test",
        "code": "000001",
        "name": "平安银行",
        "ref_price": 10.0,
        "target_price": 14.0,
        "stop_loss": 9.0,
        "position_size": "轻仓5%",
        "holding_type": "中线3-6月",
        "reason": "测试买入逻辑",
        "news_title": "测试新闻",
        "catalyst": "测试催化",
        "recommend_date": today,
        "added_date": today,
        "status": "watching",
        "trigger_condition": "突破 10.5 元",
        "invalidate_condition": "跌破 9 元",
        "max_active_days": 21,
    }
    item.update(overrides)
    return item


def test_evaluate_breakout_trigger_and_overheat_archive(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item()
    triggered = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=0,
    )
    assert triggered["action"] == "trigger"
    assert "触发条件满足" in triggered["reason"]

    overheated = evaluate_trigger_candidate(
        item,
        {"price": 11.0, "change_pct": 9.5},
        volume_ratio=0,
    )
    assert overheated["action"] == "archive"
    assert "追价上限" in overheated["reason"]


def test_pullback_without_confirmation_does_not_auto_trigger(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        trigger_condition="回踩 10.5 元低吸",
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    pending = evaluate_trigger_candidate(
        item,
        {"price": 10.4, "change_pct": -1.0},
        volume_ratio=0,
    )

    assert pending["action"] == "pending"
    assert pending["trigger_rule"]["trigger_type"] == "pullback"
    assert "缺少可机器确认" in pending["reason"]


def test_structured_breakout_rule_requires_volume_confirmation(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        trigger_condition="放量突破 10.5 元",
        trigger_rule={
            "trigger_type": "breakout",
            "breakout_price": 10.5,
            "min_volume_ratio": 1.5,
        },
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    weak_volume = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=1.1,
    )
    assert weak_volume["action"] == "pending"
    assert "量比" in weak_volume["reason"]

    strong_volume = evaluate_trigger_candidate(
        item,
        {"price": 10.6, "change_pct": 2.0},
        volume_ratio=1.6,
    )
    assert strong_volume["action"] == "trigger"
    assert strong_volume["trigger_rule_source"] == "structured"


def test_pullback_minute_hold_confirmation_uses_local_quote_history(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = 100000.0
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    item = _watch_item(
        trigger_condition="回踩 10.0-10.5 区间低吸",
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 10.0,
            "price_max": 10.5,
            "confirm_required": True,
            "confirm_condition": "5分钟不破",
        },
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 300, 10.10),
        (now - 240, 10.12),
        (now - 180, 10.20),
        (now - 120, 10.18),
        (now - 60, 10.25),
        (now, 10.30),
    ]
    triggered = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.3, "change_pct": -0.5},
        volume_ratio=0,
    )
    assert triggered["action"] == "trigger"
    assert "5分钟最低价" in triggered["reason"]

    trigger_monitor._QUOTE_HISTORY["000001"][2] = (now - 180, 9.95)
    pending = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.3, "change_pct": -0.5},
        volume_ratio=0,
    )
    assert pending["action"] == "pending"
    assert "不破线" in pending["reason"]


def test_text_pullback_minute_hold_confirmation_is_inferred(app_module, monkeypatch):
    from app.services import trigger_monitor

    now = 100000.0
    monkeypatch.setattr(trigger_monitor.time, "time", lambda: now)
    trigger_monitor._QUOTE_HISTORY.clear()
    item = _watch_item(
        trigger_condition="回踩 10.0-10.5 区间低吸，5分钟不破",
        trigger_rule=None,
        ref_price=10.0,
        target_price=14.0,
        stop_loss=9.0,
    )

    trigger_monitor._QUOTE_HISTORY["000001"] = [
        (now - 300, 10.10),
        (now - 240, 10.12),
        (now - 180, 10.20),
        (now - 120, 10.18),
        (now - 60, 10.25),
        (now, 10.30),
    ]
    decision = trigger_monitor.evaluate_trigger_candidate(
        item,
        {"price": 10.3, "change_pct": -0.5},
        volume_ratio=0,
    )

    assert decision["action"] == "trigger"
    assert decision["trigger_rule"]["source"] == "inferred_text"
    assert decision["trigger_rule"]["confirm_condition"] == "5分钟不破"
    assert "5分钟最低价" in decision["reason"]


def test_evaluate_technical_condition_uses_local_factor(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        trigger_condition="MACD 金叉转强",
        ref_price=10.0,
        target_price=20.0,
        stop_loss=8.0,
    )
    pending = evaluate_trigger_candidate(
        item,
        {"price": 10.2, "change_pct": 1.0},
        factor={"macd": 0.1, "macd_signal": 0.2, "macd_hist": -0.1},
    )
    assert pending["action"] == "pending"

    triggered = evaluate_trigger_candidate(
        item,
        {"price": 10.2, "change_pct": 1.0},
        factor={"macd": 0.3, "macd_signal": 0.2, "macd_hist": 0.2},
    )
    assert triggered["action"] == "trigger"
    assert "MACD" in triggered["reason"]


def test_sector_condition_is_not_treated_as_stock_change(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    sector_only = _watch_item(
        trigger_condition="军工板块当日涨幅>2%",
        ref_price=10.0,
        target_price=20.0,
        stop_loss=8.0,
    )
    pending = evaluate_trigger_candidate(
        sector_only,
        {"price": 10.2, "change_pct": 3.0},
        volume_ratio=0,
    )
    assert pending["action"] == "pending"
    assert "板块/指数" in pending["reason"]

    mixed = _watch_item(
        trigger_condition="军工板块当日涨幅>2% 或 突破 10.5 元",
        ref_price=10.0,
        target_price=20.0,
        stop_loss=8.0,
    )
    triggered = evaluate_trigger_candidate(
        mixed,
        {"price": 10.6, "change_pct": 1.0},
        volume_ratio=0,
    )
    assert triggered["action"] == "trigger"
    assert "10.50" in triggered["reason"]


def test_external_market_condition_is_not_treated_as_stock_price(app_module):
    from app.services.trigger_monitor import evaluate_trigger_candidate

    item = _watch_item(
        ref_price=36.9,
        target_price=100.0,
        stop_loss=30.0,
        trigger_condition="化工板块指数确认反弹",
        invalidate_condition="原油跌破85美元",
    )
    pending = evaluate_trigger_candidate(
        item,
        {"price": 37.08, "change_pct": 0.49},
        volume_ratio=0,
    )

    assert pending["action"] == "pending"
    assert "37.08 <= 85.00" not in pending["reason"]


def test_auto_stop_loss_pending_sell_requires_confirmation(app_module, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "_is_near_market_close", lambda now=None: False)
    item = {
        "id": "pending_sell_auto_stop_loss_000001",
        "position_id": "pos_000001",
        "code": "000001",
        "name": "平安银行",
        "exit_price": 9.0,
        "exit_reason": "自动止损",
        "status": "pending",
        "trigger_kind": "auto_stop_loss",
        "auto_stop_loss": True,
        "stop_guard_hits": 0,
    }

    first = trigger_monitor.evaluate_pending_sell_candidate(
        item,
        {"price": 8.95, "change_pct": -3.0},
        volume_ratio=0,
    )
    assert first["action"] == "pending"
    assert first["pending_update"]["stop_guard_hits"] == 1
    assert first["notify_warning"] is True

    item.update(first["pending_update"])
    second = trigger_monitor.evaluate_pending_sell_candidate(
        item,
        {"price": 8.92, "change_pct": -3.4},
        volume_ratio=0,
    )
    assert second["action"] == "trigger"
    assert "连续 2/2 次" in second["reason"]


def test_auto_stop_loss_can_trigger_on_strong_volume(app_module, monkeypatch):
    from app.services import trigger_monitor

    monkeypatch.setattr(trigger_monitor, "_is_near_market_close", lambda now=None: False)
    item = {
        "id": "pending_sell_auto_stop_loss_000001",
        "position_id": "pos_000001",
        "code": "000001",
        "name": "平安银行",
        "exit_price": 9.0,
        "exit_reason": "自动止损",
        "status": "pending",
        "trigger_kind": "auto_stop_loss",
        "auto_stop_loss": True,
        "stop_guard_hits": 0,
    }

    decision = trigger_monitor.evaluate_pending_sell_candidate(
        item,
        {"price": 8.95, "change_pct": -3.0},
        volume_ratio=1.6,
    )

    assert decision["action"] == "trigger"
    assert "量比" in decision["reason"]


def test_fetch_candidate_quotes_falls_back_to_sina(app_module, monkeypatch):
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import utils.no_proxy_http as no_proxy_http

    class FakeResp:
        def __init__(self, text):
            self.text = text
            self.encoding = "gbk"

        def raise_for_status(self):
            return None

    class FakeSession:
        def get(self, url, **kwargs):
            if "qt.gtimg.cn" in url:
                raise RuntimeError("dns failed")
            assert "hq.sinajs.cn" in url
            return FakeResp(
                'var hq_str_sh603867="新化股份,36.380,37.330,37.720,'
                '38.680,36.150,37.710,37.720,9763783,366312497.000,'
                '0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
                '2026-06-08,14:30:00,00";'
            )

    monkeypatch.setattr(no_proxy_http, "no_proxy_session", lambda: FakeSession())

    quotes = trigger_monitor.fetch_candidate_quotes(["603867"])

    assert quotes["603867"]["price"] == 37.72
    assert quotes["603867"]["quote_source"] == "sina"
    assert round(quotes["603867"]["change_pct"], 2) == 1.04


def test_notify_trigger_uses_db_multi_webhooks_and_stock_title(app_module, db, monkeypatch):
    from app.services.config_service import update_config
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    init_legacy_path()
    import notifier.dingtalk as dingtalk

    update_config(
        db,
        "notification.dingtalk_webhook",
        "https://example.test/a\nhttps://example.test/b",
    )
    update_config(db, "notification.dingtalk_secret", "SEC_A\nSEC_B")

    sent = []

    def _fake_send(self, *, title, content, webhook, secret, target_idx):
        sent.append({
            "title": title,
            "content": content,
            "webhook": webhook,
            "secret": secret,
            "target_idx": target_idx,
        })
        return True

    monkeypatch.setattr(dingtalk.DingTalkNotifier, "_do_send", _fake_send)

    trigger_monitor._notify_trigger(
        db,
        "盘中待触发候选已执行",
        ["### 盘中待触发候选已执行", "- 实盘模拟买入：平安银行(000001)"],
        stock_names=["平安银行"],
    )

    assert len(sent) == 2
    assert {row["webhook"] for row in sent} == {
        "https://example.test/a",
        "https://example.test/b",
    }
    assert sent[0]["title"] == "盘中待触发候选已执行：平安银行"
    assert sent[1]["title"] == "盘中待触发候选已执行：平安银行"


def test_run_once_triggers_tracker_and_live_candidate(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.models.position import Position
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    item = _watch_item()
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [item],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)

    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(RecommendationOutcome).delete()
    db.query(Position).filter(Position.code == "000001").delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    live_candidate = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=123)
    db.add(RecommendationOutcome(
        run_id=123,
        code="000001",
        name="平安银行",
        rec_type="buy",
        rec_date=date.today(),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id=item["id"],
        live_candidate_id=live_candidate.id,
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )

    assert result["tracker_triggered"] == 1
    assert result["live_triggered"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["watchlist"] == []
    assert data["open"][0]["code"] == "000001"
    assert data["open"][0]["entry_price"] == 10.6
    assert len(data["pending_sells"]) == 1
    assert data["pending_sells"][0]["trigger_kind"] == "auto_stop_loss"
    assert data["pending_sells"][0]["exit_price"] == 9.0
    assert data["pending_sells"][0]["position_id"] == data["open"][0]["id"]

    holding = db.query(LiveHolding).filter_by(code="000001").first()
    trade = db.query(LiveTrade).filter_by(code="000001").first()
    pos = db.query(Position).filter_by(code="000001", status="open").first()
    assert holding is not None
    assert holding.quantity >= 100
    assert trade is not None
    assert trade.source == "trigger_monitor"
    assert pos is not None
    assert pos.entry_price == 10.6
    assert pos.source_watchlist_item_id == item["id"]
    outcome = db.query(RecommendationOutcome).filter_by(code="000001").first()
    assert outcome.execution_status == "executed"
    assert outcome.position_id == pos.id
    assert outcome.execution_price == 10.6
    assert outcome.live_trade_id == trade.id


def test_run_once_triggers_add_position_and_syncs_db(app_module, db, tmp_path, monkeypatch):
    from app.models.position import Position
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    open_pos = {
        "id": "pos_add_000001",
        "code": "000001",
        "name": "平安银行",
        "entry_price": 10.0,
        "entry_date": datetime.now().strftime("%Y-%m-%d"),
        "report_date": datetime.now().strftime("%Y-%m-%d"),
        "reason": "已有持仓",
        "news_title": "测试新闻",
        "target_price": 13.0,
        "stop_loss": 9.0,
        "position_size": "轻仓5%",
        "holding_type": "中线",
        "current_price": 10.2,
        "highest_price": 10.5,
        "unrealized_pnl": 2.0,
        "days_held": 1,
        "last_updated": datetime.now().strftime("%Y-%m-%d"),
        "status": "open",
        "add_position_notes": [],
    }
    add_item = _watch_item(
        id="watch_add_000001",
        is_add_position=True,
        target_position_id="pos_add_000001",
        position_size="轻仓5%",
        trigger_condition="突破 10.5 元",
        ref_price=10.0,
        target_price=13.0,
        stop_loss=9.0,
    )
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [open_pos],
        "watchlist": [add_item],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)

    db.query(Position).filter(Position.id == "pos_add_000001").delete()
    db.add(Position(
        id="pos_add_000001",
        code="000001",
        name="平安银行",
        entry_price=10.0,
        entry_date=date.today(),
        report_date=date.today(),
        reason="已有持仓",
        target_price=13.0,
        stop_loss=9.0,
        position_size="轻仓5%",
        holding_type="中线",
        status="open",
        current_price=10.2,
        highest_price=10.5,
        unrealized_pnl=2.0,
        days_held=1,
        last_updated=date.today(),
        sector="银行",
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {"price": 10.6, "change_pct": 2.0, "volume": 100000}},
    )

    assert result["tracker_triggered"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["open"][0]["position_size"] == "累计10%"
    assert data["open"][0]["add_position_notes"][0]["action"] == "add"

    row = db.query(Position).filter_by(id="pos_add_000001").first()
    assert row.position_size == "累计10%"
    notes = json.loads(row.add_position_notes)
    assert notes[0]["action"] == "add"


def test_run_once_archives_invalid_candidate_without_live_trade(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveAccount, LiveHolding, LiveTrade, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    item = _watch_item()
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [item],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)

    db.query(LiveTrade).delete()
    db.query(LiveHolding).delete()
    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(RecommendationOutcome).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.flush()
    live_candidate = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=123)
    db.add(RecommendationOutcome(
        run_id=123,
        code="000001",
        name="平安银行",
        rec_type="buy",
        rec_date=date.today(),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id=item["id"],
        live_candidate_id=live_candidate.id,
        pnl_1d=1.23,
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000001": {"price": 8.8, "change_pct": -5.0, "volume": 100000}},
    )

    assert result["archived"] == 2
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["watchlist"] == []
    assert data["watchlist_archive"][0]["code"] == "000001"
    assert db.query(LiveTrade).count() == 0
    live_candidate = db.query(LiveTriggerCandidate).filter_by(code="000001").first()
    assert live_candidate.status == "archived"
    assert "止损" in live_candidate.archive_reason
    outcome = db.query(RecommendationOutcome).filter_by(code="000001").first()
    assert outcome.execution_status == "skipped"
    assert outcome.candidate_status == "skipped_archived"
    assert outcome.pnl_1d is None
    assert "止损" in outcome.skip_reason


def test_run_once_refreshes_tracker_watchlist_and_pending_sell_prices(app_module, db, tmp_path, monkeypatch):
    from app.models.live_trading import LiveTriggerCandidate
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    watch_item = _watch_item(trigger_condition="突破 10.5 元")
    pending_sell = {
        "id": "pending_sell_000002_test",
        "position_id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "exit_price": 9.5,
        "exit_reason": "测试待卖",
        "urgency": "medium",
        "status": "pending",
        "added_date": datetime.now().strftime("%Y-%m-%d"),
    }
    open_pos = {
        "id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "entry_price": 9.0,
        "current_price": 9.1,
    }
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [open_pos],
        "watchlist": [watch_item],
        "pending_sells": [pending_sell],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    db.query(LiveTriggerCandidate).delete()
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={
            "000001": {"price": 10.1, "change_pct": 1.0, "volume": 100000},
            "000002": {"price": 9.2, "change_pct": -0.5, "volume": 100000},
        },
    )

    assert result["checked"] == 1
    assert result["pending_sell_checked"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["watchlist"][0]["current_price"] == 10.1
    assert data["watchlist"][0]["last_trigger_price"] == 10.1
    assert data["pending_sells"][0]["current_price"] == 9.2
    assert data["pending_sells"][0]["last_trigger_price"] == 9.2


def test_pending_sell_triggers_tracker_close_and_db_sync(app_module, db, tmp_path, monkeypatch):
    from app.models.position import Position
    from app.repositories import position_repo
    from app.services import trigger_monitor
    from app.utils.legacy_bridge import init_legacy_path

    pending_sell = {
        "id": "pending_sell_000002_test",
        "position_id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "exit_price": 9.5,
        "exit_reason": "止损破位",
        "urgency": "high",
        "status": "pending",
        "added_date": datetime.now().strftime("%Y-%m-%d"),
        "trigger_condition": "现价低于或跌破 9.5 元",
    }
    open_pos = {
        "id": "pos_000002_test",
        "code": "000002",
        "name": "万科A",
        "entry_price": 10.0,
        "entry_date": datetime.now().strftime("%Y-%m-%d"),
        "report_date": datetime.now().strftime("%Y-%m-%d"),
        "reason": "测试持仓",
        "news_title": "测试新闻",
        "target_price": 12.0,
        "stop_loss": 9.0,
        "position_size": "轻仓5%",
        "holding_type": "中线",
        "current_price": 9.6,
        "highest_price": 10.5,
        "unrealized_pnl": -4.0,
        "days_held": 1,
        "last_updated": datetime.now().strftime("%Y-%m-%d"),
        "status": "open",
    }
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [open_pos],
        "watchlist": [],
        "pending_sells": [pending_sell],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))
    monkeypatch.setattr(trigger_monitor, "_notify_trigger", lambda *args, **kwargs: None)

    db.query(Position).filter(Position.id == "pos_000002_test").delete()
    db.add(Position(
        id="pos_000002_test",
        code="000002",
        name="万科A",
        entry_price=10.0,
        entry_date=date.today(),
        report_date=date.today(),
        reason="测试持仓",
        news_title="测试新闻",
        target_price=12.0,
        stop_loss=9.0,
        position_size="轻仓5%",
        holding_type="中线",
        status="open",
        current_price=9.6,
        highest_price=10.5,
        unrealized_pnl=-4.0,
        days_held=1,
        last_updated=date.today(),
        sector="地产",
    ))
    db.commit()

    result = trigger_monitor.run_trigger_monitor_once(
        db,
        require_trading_hours=False,
        quotes={"000002": {"price": 9.4, "change_pct": -2.0, "volume": 100000}},
    )

    assert result["pending_sell_checked"] == 1
    assert result["pending_sell_triggered"] == 1
    data = json.loads(positions_file.read_text(encoding="utf-8"))
    assert data["pending_sells"] == []
    assert data["open"] == []
    assert data["closed"][0]["code"] == "000002"
    assert data["closed"][0]["exit_price"] == 9.4

    row = db.query(Position).filter(Position.id == "pos_000002_test").first()
    assert row.status == "closed"
    assert row.exit_price == 9.4
    assert row.realized_pnl == -6.0


def test_watchlist_id_uses_run_id_to_avoid_same_day_reuse(app_module, tmp_path, monkeypatch):
    from app.repositories import position_repo
    from app.utils.legacy_bridge import init_legacy_path

    positions_file = tmp_path / "positions.json"
    positions_file.write_text(json.dumps({
        "open": [],
        "watchlist": [],
        "pending_sells": [],
        "closed": [],
        "history_stats": {},
    }, ensure_ascii=False), encoding="utf-8")

    init_legacy_path()
    import tracker.position_tracker as pt
    from tracker.position_tracker import PositionTracker

    monkeypatch.setattr(position_repo, "_positions_file", lambda: str(positions_file))
    monkeypatch.setattr(pt, "POSITIONS_FILE", str(positions_file))

    tracker = PositionTracker()
    first = tracker.add_to_watchlist(
        code="000001", name="平安银行", ref_price=10,
        reason="测试", target_price=12, stop_loss=9,
        position_size="轻仓5%", holding_type="中线", run_id=11,
    )
    tracker.archive_watchlist_item(first["id"], "测试归档", price=10.1)
    second = tracker.add_to_watchlist(
        code="000001", name="平安银行", ref_price=10.2,
        reason="再次推荐", target_price=12, stop_loss=9,
        position_size="轻仓5%", holding_type="中线", run_id=12,
    )

    assert first["id"] != second["id"]
    assert first["id"].endswith("_run11")
    assert second["id"].endswith("_run12")


def test_live_trigger_candidates_expose_reference_and_current_price(client, db, auth_headers):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.models.snapshot import StockSnapshot

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(StockSnapshot).filter(StockSnapshot.code == "000003").delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.add(LiveTriggerCandidate(
        account_id=1,
        run_id=123,
        tracker_item_id="watch_000003_test",
        code="000003",
        name="测试银行",
        ref_price=10.0,
        target_price=12.0,
        stop_loss=9.0,
        position_size="轻仓5%",
        status="pending",
    ))
    db.add(StockSnapshot(
        date=date.today(),
        code="000003",
        name="测试银行",
        price=10.35,
        change_pct=1.2,
    ))
    db.commit()

    resp = client.get("/api/live-trading/trigger-candidates?status=all", headers=auth_headers)
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert row["ref_price"] == 10.0
    assert row["reference_price"] == 10.0
    assert row["current_price"] == 10.35
    assert row["current_price_source"] == "snapshot"


def test_upsert_live_trigger_candidate_persists_rule_and_lifecycle(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services import trigger_monitor

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.commit()

    item = _watch_item(
        trigger_rule={
            "trigger_type": "pullback",
            "price_min": 10.0,
            "price_max": 10.5,
            "confirm_required": True,
            "confirm_condition": "MACD 金叉",
        },
        lifecycle_status="watching",
        lifecycle_reason="等待回踩确认",
    )
    row = trigger_monitor.upsert_live_trigger_candidate(db, item, run_id=321)
    db.commit()

    saved = db.query(LiveTriggerCandidate).filter_by(id=row.id).first()
    assert saved is not None
    assert saved.lifecycle_status == "watching"
    assert saved.lifecycle_reason == "等待回踩确认"
    rule = json.loads(saved.trigger_rule_json)
    assert rule["trigger_type"] == "pullback"
    assert rule["confirm_condition"] == "MACD 金叉"


def test_candidate_lifecycle_review_archive_closes_outcome(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.models.recommendation_outcome import RecommendationOutcome
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews

    class FakeTracker:
        def __init__(self):
            self.items = [_watch_item()]
            self.archived = []

        def get_watchlist(self):
            return list(self.items)

        def archive_watchlist_item(self, item_id, reason, *, price=0.0):
            item = next((x for x in self.items if x["id"] == item_id), None)
            if not item:
                return None
            self.items = [x for x in self.items if x["id"] != item_id]
            item["status"] = "archived"
            item["archive_reason"] = reason
            self.archived.append(item)
            return item

        def update_watchlist_item(self, item_id, **fields):
            return None

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.query(RecommendationOutcome).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    live = LiveTriggerCandidate(
        account_id=1,
        run_id=100,
        tracker_item_id="watch_000001_test",
        code="000001",
        name="平安银行",
        status="pending",
    )
    db.add(live)
    db.flush()
    db.add(RecommendationOutcome(
        run_id=100,
        code="000001",
        name="平安银行",
        rec_type="buy",
        rec_date=date.today(),
        entry_price=10.0,
        execution_status="pending",
        candidate_status="accepted",
        watchlist_item_id="watch_000001_test",
        live_candidate_id=live.id,
    ))
    db.commit()

    tracker = FakeTracker()
    updated = _apply_candidate_lifecycle_reviews(
        db,
        tracker,
        {"candidate_reviews": [{
            "watchlist_item_id": "watch_000001_test",
            "review_action": "archive",
            "reason": "催化证伪",
        }]},
        run_id=100,
    )
    db.commit()

    assert updated == 1
    assert tracker.archived[0]["archive_reason"] == "催化证伪"
    live = db.query(LiveTriggerCandidate).filter_by(code="000001").first()
    assert live.status == "archived"
    assert live.lifecycle_status == "archived"
    outcome = db.query(RecommendationOutcome).filter_by(code="000001").first()
    assert outcome.execution_status == "skipped"
    assert outcome.candidate_status == "skipped_archived"


def test_candidate_lifecycle_review_downgrade_syncs_live_candidate(app_module, db):
    from app.models.live_trading import LiveAccount, LiveTriggerCandidate
    from app.services.pipeline_service import _apply_candidate_lifecycle_reviews

    class FakeTracker:
        def __init__(self):
            self.items = [_watch_item()]

        def get_watchlist(self):
            return self.items

        def archive_watchlist_item(self, item_id, reason, *, price=0.0):
            return None

        def update_watchlist_item(self, item_id, **fields):
            item = next((x for x in self.items if x["id"] == item_id), None)
            if not item:
                return None
            for k, v in fields.items():
                if v not in (None, "", {}, []):
                    item[k] = v
            return item

    db.query(LiveTriggerCandidate).delete()
    db.query(LiveAccount).delete()
    db.add(LiveAccount(id=1, name="测试账户", initial_capital=100000, cash_balance=100000))
    db.commit()

    tracker = FakeTracker()
    updated = _apply_candidate_lifecycle_reviews(
        db,
        tracker,
        {"watchlist_reviews": [{
            "code": "000001",
            "review_action": "downgrade",
            "reason": "板块强度下降，保留但降低优先级",
            "trigger_rule": {"trigger_type": "breakout", "breakout_price": 10.8},
        }]},
        run_id=101,
    )
    db.commit()

    assert updated == 1
    assert tracker.items[0]["lifecycle_status"] == "downgraded"
    row = db.query(LiveTriggerCandidate).filter_by(code="000001").first()
    assert row is not None
    assert row.lifecycle_status == "downgraded"
    assert "降低优先级" in row.lifecycle_reason
    assert json.loads(row.trigger_rule_json)["breakout_price"] == 10.8
