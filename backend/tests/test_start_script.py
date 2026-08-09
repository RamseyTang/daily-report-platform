from pathlib import Path


def test_start_script_stops_before_frontend_when_backend_is_not_ready():
    script = Path(__file__).parents[2] / "start.sh"
    source = script.read_text(encoding="utf-8")
    frontend_start = source.index("# ── 启动前端 ──")
    backend_failure = source.index('echo "[!] 后端启动超时，未启动前端。"')

    assert backend_failure < frontend_start
    assert "cleanup 1" in source[backend_failure:frontend_start]
    assert '"$VENV_PYTHON" -m uvicorn app.main:app --host "$BIND_HOST" --port 8000 &' in source
    assert "--reload" not in source.split("-m uvicorn app.main:app", 1)[1]
    assert 'BACKEND_READY_TIMEOUT_SEC="${BACKEND_READY_TIMEOUT_SEC:-1800}"' in source
    assert 'seq 1 "$BACKEND_READY_TIMEOUT_SEC"' in source
    assert "可能正在迁移数据库" in source


def test_start_script_does_not_depend_on_a_relocatable_activate_script():
    script = Path(__file__).parents[2] / "start.sh"
    source = script.read_text(encoding="utf-8")

    assert "source .venv/bin/activate" not in source
    assert 'VENV_PYTHON="$PWD/.venv/bin/python"' in source
    assert '"$VENV_PYTHON" -m pip install --dry-run --no-index -q -r requirements.txt' in source
    assert '"$VENV_PYTHON" -m pip install -q -r requirements.txt' in source
