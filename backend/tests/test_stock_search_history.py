from datetime import date, datetime


def _kline(StockKline, code, day, *, close, basis="unadjusted", version="test_v1", active=True):
    return StockKline(
        code=code,
        name="测试股",
        date=day,
        year=day.year,
        open=close - 0.2,
        high=close + 0.3,
        low=close - 0.4,
        close=close,
        volume=12345,
        change_pct=1.25,
        adjustment_basis=basis,
        source_dataset_version=version,
        is_active=active,
    )


def test_history_uses_one_active_kline_dataset_and_keeps_legacy_price(client, db):
    from app.models.kline import StockKline

    code = "HISTORY01"
    db.add_all([
        _kline(StockKline, code, date(2098, 1, 2), close=10.0, version="old", active=False),
        _kline(StockKline, code, date(2098, 1, 3), close=11.0, version="v1"),
        _kline(StockKline, code, date(2098, 1, 4), close=12.0, version="v1"),
        # A corrupt second active dataset must not be mixed into the response.
        _kline(StockKline, code, date(2098, 1, 5), close=20.0, basis="qfq", version="v2"),
    ])
    db.commit()

    response = client.get(f"/api/stock/{code}/history", params={"days": 3})

    assert response.status_code == 200
    rows = response.json()["data"]
    assert [row["date"] for row in rows] == ["2098-01-05"]
    assert rows[0] == {
        "date": "2098-01-05",
        "price": 20.0,
        "open": 19.8,
        "high": 20.3,
        "low": 19.6,
        "close": 20.0,
        "change_pct": 1.25,
        "volume": 12345,
    }


def test_history_appends_only_trusted_current_day_final_snapshot(client, db, monkeypatch):
    from app.api import stock_search
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot

    today = date(2098, 1, 5)
    code = "HISTORY02"
    db.add(_kline(StockKline, code, date(2098, 1, 4), close=10.0))
    db.add(StockSnapshot(
        code=code,
        name="测试股",
        date=today,
        price=10.5,
        change_pct=5.0,
        volume=23456,
        is_final=True,
        quote_at=datetime(2098, 1, 5, 15, 5),
    ))
    db.commit()
    monkeypatch.setattr(stock_search, "local_today", lambda: today)
    monkeypatch.setattr(stock_search, "local_now", lambda: datetime(2098, 1, 5, 16, 0))
    monkeypatch.setattr(stock_search, "is_trading_day_safe", lambda day: day == today)

    rows = client.get(f"/api/stock/{code}/history", params={"days": 2}).json()["data"]

    assert [row["date"] for row in rows] == ["2098-01-05", "2098-01-04"]
    assert rows[0]["price"] == rows[0]["close"] == 10.5
    assert rows[0]["open"] is rows[0]["high"] is rows[0]["low"] is None


def test_history_never_uses_weekend_or_future_snapshot(client, db, monkeypatch):
    from app.api import stock_search
    from app.models.kline import StockKline
    from app.models.snapshot import StockSnapshot

    today = date(2098, 1, 10)
    code = "HISTORY03"
    db.add(_kline(StockKline, code, date(2098, 1, 9), close=10.0))
    db.add(StockSnapshot(
        code=code,
        name="测试股",
        date=today,
        price=10.5,
        volume=23456,
        is_final=True,
        quote_at=datetime(2098, 1, 10, 15, 5),
    ))
    db.commit()
    monkeypatch.setattr(stock_search, "local_today", lambda: today)
    monkeypatch.setattr(stock_search, "local_now", lambda: datetime(2098, 1, 10, 14, 0))
    monkeypatch.setattr(stock_search, "is_trading_day_safe", lambda day: False)

    rows = client.get(f"/api/stock/{code}/history", params={"days": 2}).json()["data"]

    assert [row["date"] for row in rows] == ["2098-01-09"]
