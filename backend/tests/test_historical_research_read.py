"""Subprocess checks for the standalone readonly CLI's working-directory contract."""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND / "scripts" / "historical_research_read.py"


@pytest.fixture
def cli_database(app_module, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.models.historical_research import HistoricalResearchProjection, HistoricalResearchAssessment
    from app.services import historical_research_projection as service
    path = tmp_path / "same_research_database.db"
    engine = create_engine("sqlite:///" + str(path))
    HistoricalResearchProjection.__table__.create(bind=engine)
    HistoricalResearchAssessment.__table__.create(bind=engine)
    receipt = {"purpose": "historical_research_only", "market_period": "2026-10-21", "news_binding": {"final_count": 0, "pending_count": 3}}
    payload = dict(receipt=receipt, market_rows=[], news_rows=[], index_evidence=[], limitations=["fixture only"], scoring_unresolved=[])
    projection = "a" * 32
    with Session(engine) as db:
        db.add(HistoricalResearchProjection(id=projection, run_id=1, task_id=1, request_id="cli-test",
            request_hash="b" * 64, content_hash=service._hash(payload), receipt_json=json.dumps(receipt), payload_json=json.dumps(payload)))
        db.commit()
        expected_hash = service.input_metadata(db, projection, "phase_b")["input_hash"]
    engine.dispose()
    return path, projection, expected_hash


def _env(database):
    env = dict(os.environ)
    env["DATABASE_URL"] = "sqlite:///" + os.path.relpath(database, BACKEND).replace(os.sep, "/")
    env["CODEX_THREAD_ID"] = "readonly-cli-fixture"
    return env


@pytest.mark.parametrize("location", ["project_root", "other_directory"])
@pytest.mark.parametrize("mode", ["metadata", "read"])
def test_cli_uses_backend_relative_database_from_any_cwd(cli_database, tmp_path, location, mode):
    database, projection, expected_hash = cli_database
    cwd = BACKEND.parent if location == "project_root" else tmp_path / "unrelated"
    cwd.mkdir(exist_ok=True)
    rollout = tmp_path / "caller_rollout.jsonl"
    events = [{"type": "session_meta", "payload": {"id": "readonly-cli-fixture"}},
        {"type": "event_msg", "timestamp": datetime.now(timezone.utc).isoformat(),
         "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 1000}}}}]
    rollout.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    command = [sys.executable, str(SCRIPT), mode, "--projection", projection]
    if mode == "read":
        # This path must be interpreted relative to cwd, not backend.
        command.extend(["--expected-hash", expected_hash, "--section", "receipt", "--rollout",
            os.path.relpath(rollout, cwd), "--context-thread", "readonly-cli-fixture"])
    result = subprocess.run(command, cwd=cwd, env=_env(database), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["reading_recorded"] is False
    if mode == "metadata":
        assert value["input_hash"] == expected_hash and value["projection_id"] == projection
    else:
        assert value["data"]["market_period"] == "2026-10-21"
        assert value["data"]["news_binding"]["pending_count"] == 3


def test_readonly_cli_refuses_to_create_missing_configured_database(tmp_path):
    missing = tmp_path / "must_not_be_created.db"
    result = subprocess.run([sys.executable, str(SCRIPT), "metadata", "--projection", "a" * 32],
        cwd=BACKEND.parent, env=_env(missing), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 2 and "blocked" in result.stderr
    assert not missing.exists()
