from datetime import date, datetime, timedelta


def _item(audit_date, *, code="000001"):
    return {
        "id": f"watch_{code}_audit", "code": code, "name": "审计测试股",
        "added_date": str(audit_date), "recommend_date": str(audit_date),
        "added_at": datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=30),
        "ref_price": 10.0, "target_price": 14.0, "stop_loss": 9.0,
        "position_size": "累计2%", "holding_type": "短线1-2周",
        "evidence_level": "",
        "trigger_condition": "突破 10.50 元", "invalidate_condition": "跌破 9.00 元",
        "trigger_rule": {
            "trigger_type": "breakout", "breakout_price": 10.5,
            "min_volume_ratio": 1.0, "max_chase_pct": 5.0,
        },
        "candidate_valid_days": 21,
    }


def _sample(db, audit_date, *, code="000001", price=10.6):
    from app.models.live_trading import LiveQuoteSample
    from app.models.snapshot import StockSnapshot

    db.add(StockSnapshot(
        date=audit_date - timedelta(days=1), code=code, name="审计测试股",
        price=10.0, volume=1000,
    ))
    db.add(LiveQuoteSample(
        code=code, name="审计测试股", price=price, change_pct=1.0,
        volume=1000, sampled_at=datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10),
    ))
    db.commit()


def test_as_of_factor_never_reads_future_row(app_module, db):
    from app.models.factor import StockFactor
    from app.services.trigger_monitor import _latest_factor

    audit_date = date(2026, 7, 20)
    db.add(StockFactor(
        date=audit_date + timedelta(days=1), technical_as_of=audit_date + timedelta(days=1),
        code="000001", name="未来因子", macd=9.0,
    ))
    db.commit()

    assert _latest_factor(db, "000001", as_of_date=audit_date) is None


def test_intraday_factor_falls_back_when_same_day_factor_was_created_after_close(app_module, db):
    from app.models.factor import StockFactor
    from app.services.trigger_monitor import _latest_factor

    audit_date = date(2026, 7, 20)
    sample_time = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10)
    db.add_all([
        StockFactor(
            date=audit_date - timedelta(days=3), technical_as_of=audit_date - timedelta(days=3),
            code="000001", name="前日因子", macd=1.0,
            created_at=sample_time - timedelta(days=3), updated_at=sample_time - timedelta(days=3),
        ),
        StockFactor(
            date=audit_date, technical_as_of=audit_date,
            code="000001", name="收盘后因子", macd=9.0,
            created_at=sample_time + timedelta(hours=8), updated_at=sample_time + timedelta(hours=8),
        ),
    ])
    db.commit()

    factor = _latest_factor(
        db, "000001", as_of_date=audit_date, as_of_datetime=sample_time,
    )

    assert factor is not None
    assert factor["macd"] == 1.0


def test_as_of_volume_ratio_never_reads_future_snapshot(app_module, db):
    from app.models.snapshot import StockSnapshot
    from app.services.trigger_monitor import _volume_ratio

    audit_date = date(2026, 7, 20)
    db.add_all([
        StockSnapshot(
            date=audit_date - timedelta(days=1), code="000099", name="历史",
            price=10.0, volume=1000,
        ),
        StockSnapshot(
            date=audit_date + timedelta(days=1), code="000099", name="未来",
            price=10.0, volume=1000000,
        ),
    ])
    db.commit()

    value = _volume_ratio(
        db, "000099", 1000,
        now=datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=10),
        as_of_date=audit_date,
    )

    assert value == 4.0


def test_legacy_archive_without_archive_date_is_not_put_in_daily_audit(
    app_module, monkeypatch,
):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 20)
    legacy = _item(audit_date)
    legacy["status"] = "archived"
    monkeypatch.setattr(
        audit.position_repo,
        "load_full",
        lambda: {"watchlist": [], "watchlist_archive": [legacy]},
    )

    assert audit._tracker_items(audit_date) == []


def test_audit_reports_triggered_but_not_executed(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 20)
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [_item(audit_date)])
    _sample(db, audit_date)

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "error"
    assert result["counts"]["triggered_but_not_executed"] == 1
    assert result["items"][0]["trigger"]["price"] == 10.6


def test_audit_does_not_flag_existing_tracker_position(app_module, db, monkeypatch):
    from app.models.position import Position
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 21)
    item = _item(audit_date, code="000011")
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    _sample(db, audit_date, code=item["code"])
    db.add(Position(
        id="pos_audit", code=item["code"], name="审计测试股", entry_date=audit_date,
        entry_price=10.6, source_watchlist_item_id=item["id"], status="open",
        created_at=datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=59),
    ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "ok"
    assert result["counts"]["triggered_and_executed"] == 1
    assert result["counts"]["triggered_but_not_executed"] == 0


def test_audit_does_not_treat_future_execution_as_same_day_completion(app_module, db, monkeypatch):
    from app.models.position import Position
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 21)
    item = _item(audit_date, code="000012")
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    monkeypatch.setattr(audit.position_repo, "load_full", lambda: {"open": [], "closed": []})
    _sample(db, audit_date, code=item["code"])
    db.add(Position(
        id="pos_future", code=item["code"], name="审计测试股", entry_date=audit_date + timedelta(days=1),
        entry_price=10.6, source_watchlist_item_id=item["id"], status="open",
    ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "error"
    assert result["counts"]["triggered_but_not_executed"] == 1


def test_audit_marks_same_day_candidate_without_lifecycle_time_as_insufficient(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 22)
    item = _item(audit_date, code="000013")
    item.pop("added_at")
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    _sample(db, audit_date, code=item["code"])

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "warning"
    assert result["counts"]["evidence_insufficient"] == 1
    assert "added_at" in result["items"][0]["reason"]


def test_audit_excludes_samples_after_same_day_archive(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 22)
    item = _item(audit_date, code="000014")
    item["added_date"] = str(audit_date - timedelta(days=1))
    item["archived_date"] = str(audit_date)
    item["archived_at"] = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=45)
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    _sample(db, audit_date, code=item["code"])

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "warning"
    assert result["counts"]["evidence_insufficient"] == 1
    assert result["items"][0]["reason"] == "当日没有分钟行情样本"


def test_audit_marks_missing_samples_as_insufficient_not_missed_execution(app_module, db, monkeypatch):
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 22)
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [_item(audit_date, code="000015")])

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "warning"
    assert result["counts"]["evidence_insufficient"] == 1
    assert result["counts"]["triggered_but_not_executed"] == 0


def test_early_expected_minute_warmup_does_not_make_whole_day_insufficient(
    app_module, db, monkeypatch,
):
    from app.models.live_trading import LiveQuoteSample
    from app.models.snapshot import StockSnapshot
    from app.services import trigger_execution_audit as audit

    audit_date = date(2026, 7, 23)
    item = _item(audit_date)
    item["trigger_rule"] = {
        "trigger_type": "breakout",
        "breakout_price": 10.5,
        "confirm_condition": "连续15分钟站稳10.50",
        "max_chase_pct": 5.0,
    }
    monkeypatch.setattr(audit, "_tracker_items", lambda _: [item])
    db.add(StockSnapshot(
        date=audit_date - timedelta(days=1), code="000001", name="审计测试股",
        price=10.0, volume=1000,
    ))
    start = datetime.combine(audit_date, datetime.min.time()) + timedelta(hours=9, minutes=30)
    for minute in range(31):
        db.add(LiveQuoteSample(
            code="000001", name="审计测试股", price=10.2, change_pct=0.0,
            volume=100 + minute, sampled_at=start + timedelta(minutes=minute),
        ))
    db.commit()

    result = audit.audit_tracker_trigger_execution(db, audit_date)

    assert result["status"] == "ok"
    assert result["counts"]["condition_not_met"] == 1
    assert result["counts"]["evidence_insufficient"] == 0
