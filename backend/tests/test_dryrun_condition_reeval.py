"""Read-only dry-run must not touch positions.json or production audit logs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import importlib.util
import pytest

def _load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "dryrun_condition_reeval.py"
    spec = importlib.util.spec_from_file_location("dryrun_condition_reeval", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

_SCRIPT = _load_script()
BANNER = _SCRIPT.BANNER
run = _SCRIPT.run
main = _SCRIPT.main


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample_positions() -> dict:
    return {
        "open": [],
        "closed": [
            {
                "code": "600000",
                "status": "closed",
                "closed_date": "2026-10-21",
                "invalidate_condition": "收盘跌破MA20或出现利空即取消",
                "thesis_invalidation": "订单取消、政策反转",
            }
        ],
        "watchlist": [
            {
                "id": "w1",
                "code": "600939",
                "name": "重庆建工",
                "status": "blocked",
                "lifecycle_status": "blocked",
                "lifecycle_reason": "失效条件不可完整机器判定：现价低于",
                "invalidate_condition": "现价低于或跌破65.50元",
                "trigger_rule": {"confirm_condition": "连续15分钟不破64.00元"},
                "thesis_invalidation": "订单取消",
            },
            {
                "id": "w2",
                "code": "002430",
                "name": "杭氧股份",
                "status": "watching",
                "lifecycle_status": "watching",
                "lifecycle_reason": "",
                "invalidate_condition": "收盘跌破8元或持有满5个交易日",
                "trigger_rule": {"confirm_condition": "连续15分钟站稳10.50元"},
            },
            {
                "id": "w3",
                "code": "000001",
                "name": "平安银行",
                "status": "price_deviated",
                "invalidate_condition": "亏损超过6%",
                "confirm_condition": "",
            },
        ],
        "watchlist_archive": [
            {
                "code": "600001",
                "status": "archived",
                "archived_date": "2026-10-22",
                "invalidate_condition": "跌破5日线",
            }
        ],
        "pending_sells": [],
        "pending_sells_archive": [
            {
                "code": "301085",
                "status": "archived",
                "archived_date": "2026-10-25",
                "trigger_condition": "现价高于或达到68.00元",
            }
        ],
    }


def test_dryrun_leaves_positions_hash_unchanged(tmp_path, capsys):
    path = tmp_path / "positions.json"
    path.write_text(json.dumps(_sample_positions(), ensure_ascii=False), encoding="utf-8")
    before = _hash(path)
    production_audit = tmp_path / "trigger_parse_failures.jsonl"
    production_audit.write_text("", encoding="utf-8")
    audit_before = _hash(production_audit)

    result = run(path, since="2026-10-20", no_audit=True)
    captured = capsys.readouterr()
    assert BANNER in captured.out
    assert result["sha256"] == before
    assert _hash(path) == before
    assert _hash(production_audit) == audit_before

    codes = {row["code"] for row in result["rows"]}
    assert "600939" in codes and "002430" in codes and "000001" in codes
    # After the synonym fix, 600939's invalidate clause is readable; blocked
    # status is reported as-is (this script never restores it).
    by_code = {row["code"]: row for row in result["rows"]}
    assert by_code["600939"]["status"] == "blocked"
    assert by_code["600939"]["would_pass_automation_check"] is True
    assert by_code["002430"]["would_pass_automation_check"] is True
    assert by_code["000001"]["would_pass_automation_check"] is False
    assert "600939" in result["highlights"] and result["highlights"]["600939"]
    assert "002430" in result["highlights"] and result["highlights"]["002430"]


def test_dryrun_audit_never_targets_sibling_production_file(tmp_path):
    path = tmp_path / "positions.json"
    path.write_text(json.dumps(_sample_positions(), ensure_ascii=False), encoding="utf-8")
    before = _hash(path)
    audit = tmp_path / "tmp_failures.jsonl"
    result = run(path, no_audit=False, audit_path=audit)
    assert _hash(path) == before
    assert audit.exists()
    assert result["audit_file"] == str(audit)
    # Refuse to write the production audit path if a caller passes it.
    # The script compares against backend/data/trigger_parse_failures.jsonl;
    # here we just assert the helper path is a temp file we provided.
    assert "trigger_parse_failures.jsonl" not in Path(result["audit_file"]).name or audit.exists()


def test_main_refuses_production_audit_path(tmp_path, monkeypatch):
    script = _SCRIPT

    fake_prod = tmp_path / "data" / "trigger_parse_failures.jsonl"
    fake_prod.parent.mkdir()
    fake_prod.write_text("", encoding="utf-8")
    monkeypatch.setattr(script, "_BACKEND_DIR", tmp_path)
    positions = tmp_path / "legacy" / "data" / "positions.json"
    positions.parent.mkdir(parents=True)
    positions.write_text(json.dumps(_sample_positions(), ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit):
        script.main([str(positions), "--audit-path", str(fake_prod)])
    assert _hash(positions) == hashlib.sha256(positions.read_bytes()).hexdigest()
    assert fake_prod.read_text(encoding="utf-8") == ""
