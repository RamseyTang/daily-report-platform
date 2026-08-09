import json
import os
import sqlite3
from types import SimpleNamespace

def test_tracker_backfill_uses_consistent_sqlite_backup(app_module, tmp_path, monkeypatch):
    from scripts import backfill_tracker_performance as script

    source = tmp_path / "source.db"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE sample(value INTEGER)")
    connection.execute("INSERT INTO sample VALUES (7)")
    connection.commit()
    connection.close()

    positions = tmp_path / "positions.json"
    positions.write_text(json.dumps({"open": []}), encoding="utf-8")
    monkeypatch.setattr(script, "BACKEND_DIR", str(tmp_path))
    monkeypatch.setattr(script, "engine", SimpleNamespace(url=SimpleNamespace(database=str(source))))
    monkeypatch.setattr(script.position_tracker, "POSITIONS_FILE", str(positions))

    backup_dir = script._backup_inputs()
    backup = sqlite3.connect(f"{backup_dir}/daily_report.db")
    try:
        assert backup.execute("SELECT value FROM sample").fetchone()[0] == 7
    finally:
        backup.close()


def test_tracker_backup_retention_keeps_recent_and_monthly_baselines(app_module, tmp_path):
    from scripts.backfill_tracker_performance import _prune_managed_backups

    archive = tmp_path / "archive"
    archive.mkdir()
    names = [
        "tracker_performance_20260101_000000",
        "tracker_performance_20260102_000000",
        "tracker_performance_20260103_000000",
        "tracker_performance_20260201_000000",
        "tracker_performance_20260202_000000",
        "tracker_performance_20260203_000000",
    ]
    for index, name in enumerate(names):
        path = archive / name
        path.mkdir()
        os.utime(path, (index + 1, index + 1))

    _prune_managed_backups(str(archive), keep_recent=2)

    remaining = {path.name for path in archive.iterdir()}
    assert remaining == {
        "tracker_performance_20260103_000000",
        "tracker_performance_20260202_000000",
        "tracker_performance_20260203_000000",
    }
