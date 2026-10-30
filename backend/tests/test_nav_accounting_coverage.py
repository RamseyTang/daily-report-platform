from datetime import date

from app.models.strategy_metrics import TrackerDailyNav
from app.services.tracker_nav import nav_accounting_coverage
from app.services.strategy_reporting import _nav_summary


def test_empty_nav_is_not_evidence_of_complete_net_returns():
    row = TrackerDailyNav(metric_version="net-v1", open_count=0, closed_count=0)
    coverage = nav_accounting_coverage(row)
    assert coverage["sample_status"] == "no_positions"
    assert coverage["cost_basis"] == "modeled_not_actual"
    assert coverage["complete_net_return_pct"] is None
    assert not coverage["complete_net_return_ready"]


def test_gross_nav_explicitly_excludes_costs_and_dividends():
    row = TrackerDailyNav(metric_version="gross-v1", open_count=4, closed_count=2)
    coverage = nav_accounting_coverage(row)
    assert coverage["sample_count"] == 6
    assert coverage["cost_basis"] == "excluded"
    assert coverage["dividend_status"] == "unreconciled"


def test_report_does_not_sum_cumulative_costs(app_module, db):
    version = "test-accounting-cumulative-cost"
    rows = [TrackerDailyNav(
        trade_date=date(2026, 9, day), strategy_version=version,
        metric_version="net-v1", cost_policy="test", benchmark_policy="test",
        estimated_cost_pct=cost, open_count=1, closed_count=0,
    ) for day, cost in [(7, 0.1), (8, 0.1), (9, 0.2)]]
    try:
        db.add_all(rows)
        db.flush()
        result = next(r for r in _nav_summary(db, date(2026, 9, 7), date(2026, 9, 9))
                      if r["strategy_version"] == version)
        assert result["estimated_cost_pct"] == 0.2
        assert result["estimated_cost_basis"] == "cumulative_as_of_last_date"
        assert result["accounting_coverage"]["sample_count"] == 1
    finally:
        db.rollback()
