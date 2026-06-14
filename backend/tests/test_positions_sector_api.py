from datetime import date


def test_closed_sector_avg_pnl_uses_average_not_sum(client, db):
    from app.models.position import Position

    db.query(Position).delete()
    db.commit()

    db.add_all([
        Position(
            id="closed_a", code="000001", name="平仓A",
            sector="测试板块", status="closed",
            entry_date=date(2026, 5, 1), exit_date=date(2026, 5, 8),
            realized_pnl=10.0,
        ),
        Position(
            id="closed_b", code="000002", name="平仓B",
            sector="测试板块", status="closed",
            entry_date=date(2026, 5, 2), exit_date=date(2026, 5, 9),
            realized_pnl=-4.0,
        ),
    ])
    db.commit()

    resp = client.get("/api/positions/sectors", params={"status": "closed"})

    assert resp.status_code == 200
    group = resp.json()["data"][0]
    assert group["sector"] == "测试板块"
    assert group["count"] == 2
    assert group["avg_pnl"] == 3.0
