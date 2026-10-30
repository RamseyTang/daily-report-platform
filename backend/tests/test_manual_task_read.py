import importlib.util
import json
from pathlib import Path

import pytest


def test_projections_preserve_real_pipeline_fields(reader):
    page = {'data': [{'title': 'Event', 'pub_time': '2026-09-22', 'source_type': 'official_filing',
                      'trust_level': 'primary', 'content': 'not displayed'}], 'offset': 7}
    output = reader.project_section(page, 'titles')
    assert output['data'][0]['fields']['pub_time'] == '2026-09-22'
    assert output['data'][0]['original_index'] == 7
    assert 'content' in output['data'][0]['omitted_fields']
    candidate = {'data': [{'code': '600048', 'price': 5.68, 'candidate_score': 12,
                           'factor_brief': 'money flow missing'}], 'offset': 0}
    fields = reader.project_section(candidate, 'candidates')['data'][0]['fields']
    assert fields['price'] == 5.68 and fields['factor_brief'] == 'money flow missing'


@pytest.fixture
def reader(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "manual_task_read.py"
    spec = importlib.util.spec_from_file_location("manual_task_read", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "dotenv_values", lambda _: {"ADMIN_TOKEN": "test-only"})
    # These tests isolate pagination/API contracts; real gate tests live separately.
    monkeypatch.setattr(module, "require_context", lambda _: None)
    return module


def test_old_server_payload_is_projected(reader, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["reader", "status", "--limit", "2"])

    def get(url, **kwargs):
        assert url == "http://127.0.0.1:8000/api/manual-ai/tasks"
        assert kwargs["allow_redirects"] is False
        assert kwargs["params"]["compact"] == "true"
        return type("Response", (), {"status_code": 200, "json": lambda self: {
            "data": [{"id": 1, "status": "applied", "result_ref": "large-private-body"}]
        }})()

    monkeypatch.setattr(reader.requests, "get", get)
    reader.main()
    output = capsys.readouterr().out
    assert json.loads(output) == [{"id": 1, "status": "applied"}]
    assert "test-only" not in output


def test_section_requires_manifest_hash_before_request(reader, monkeypatch):
    monkeypatch.setattr("sys.argv", ["reader", "section", "--task", "1", "--section", "news"])
    monkeypatch.setattr(reader.requests, "get", lambda *a, **k: pytest.fail("unexpected request"))
    with pytest.raises(SystemExit) as error:
        reader.main()
    assert error.value.code == 2


def test_read_error_does_not_retry_or_dump_body(reader, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["reader", "manifest", "--task", "1"])
    calls = []

    def get(*args, **kwargs):
        calls.append(args)
        return type("Response", (), {"status_code": 409})()

    monkeypatch.setattr(reader.requests, "get", get)
    with pytest.raises(SystemExit) as error:
        reader.main()
    assert error.value.code == 1 and len(calls) == 1
    assert "test-only" not in capsys.readouterr().err


@pytest.mark.parametrize("status,notification,expected", [
    ("pending", "pending", "read_evidence"),
    ("submitted", "pending", "verify_current_audit"),
    ("applied", "sent", "complete_no_reapply"),
    ("applied", "pending", "inspect_notification"),
    ("failed", "pending", "inspect_failure"),
    ("cancelled", "pending", "stop_find"),
    ("mystery", "pending", "inspect_unknown"),
    ("finalizing", "unknown", "inspect_error_or_notification"),
])
def test_resume_state_guidance(reader, status, notification, expected):
    assert reader.next_step({"status": status, "notification_state": notification}).startswith(expected)


def test_wait_has_no_intermediate_output_and_stops_on_completion(reader, capsys):
    states = iter(["applying", "finalizing", "applied"])
    now = [0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    result = reader.wait_task(lambda: {"id": 1, "run_id": 2, "status": next(states),
        "notification_state": "sent"}, 1, run_id=2, clock=lambda: now[0], sleep=sleep)
    assert result["polls"] == 3 and result["next_step"] == "complete_no_reapply"
    assert sleeps == [30, 30]
    assert capsys.readouterr().out == ""


def test_wait_timeout_does_not_claim_completion(reader):
    now = [0]

    def sleep(seconds):
        now[0] += seconds

    result = reader.wait_task(lambda: {"id": 1, "status": "applying"}, 1,
        timeout=35, interval=30, clock=lambda: now[0], sleep=sleep)
    assert now[0] == 35 and result["polls"] == 3
    assert result["stop_reason"] == "timeout"
    assert result["next_step"] == "wait_no_duplicate_apply"


def test_wait_identity_error_and_recorded_failure_fail_closed(reader):
    with pytest.raises(ValueError, match="run identity"):
        reader.wait_task(lambda: {"id": 1, "run_id": 3}, 1, run_id=2)
    with pytest.raises(ValueError, match="task identity"):
        reader.wait_task(lambda: {"id": 2}, 1)
    result = reader.wait_task(lambda: {"id": 1, "status": "finalizing", "error_msg": "failure"}, 1)
    assert result["polls"] == 1 and result["next_step"].startswith("inspect_error")


def test_resume_cli_uses_only_one_get(reader, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["reader", "resume", "--task", "1", "--run", "2"])
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        assert kwargs["allow_redirects"] is False
        return type("Response", (), {"status_code": 200, "json": lambda self: {"data": {
            "id": 1, "run_id": 2, "status": "applied", "notification_state": "sent",
            "result_ref": "large-body"}}})()

    monkeypatch.setattr(reader.requests, "get", get)
    reader.main()
    output = json.loads(capsys.readouterr().out)
    assert len(calls) == 1 and output["next_step"] == "complete_no_reapply"
    assert "result_ref" not in output


def mock_get(reader, monkeypatch, args, data):
    monkeypatch.setattr("sys.argv", ["reader", *args])
    calls = []

    def get(url, **kwargs):
        assert url.startswith("http://127.0.0.1:8000/api/")
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == 30
        calls.append((url, dict(kwargs["params"])))
        payload = data(kwargs["params"]) if callable(data) else data
        return type("Response", (), {"status_code": 200,
                    "json": lambda self: {"data": payload}})()

    monkeypatch.setattr(reader.requests, "get", get)
    return calls


@pytest.mark.parametrize("details", [False, True])
def test_diagnostics_exact_check(reader, monkeypatch, capsys, details):
    row = {"id": "news", "status": "warning", "message": "missing bodies",
           "details": {"missing": [3, 8]}, "observed": 2}
    args = ["diagnostics", "--check", "news"] + (["--details"] if details else [])
    calls = mock_get(reader, monkeypatch, args, {"checks": [row, {
        "id": "news_extra", "status": "ok", "details": "unselected body"}]})
    reader.main()
    assert json.loads(capsys.readouterr().out) == [row if details else {
        "id": "news", "status": "warning", "message": "missing bodies"}]
    assert calls == [("http://127.0.0.1:8000/api/diagnostics", {})]


def test_diagnostics_default_all_compact(reader, monkeypatch, capsys):
    mock_get(reader, monkeypatch, ["diagnostics"], {"checks": [
        {"id": str(i), "status": "ok", "message": "ready", "details": "large"}
        for i in range(2)], "other": "large"})
    reader.main()
    assert json.loads(capsys.readouterr().out) == [
        {"id": str(i), "status": "ok", "message": "ready"} for i in range(2)]


def test_missing_diagnostic_check_fails_closed(reader, monkeypatch, capsys):
    mock_get(reader, monkeypatch, ["diagnostics", "--check", "absent"], {"checks": []})
    with pytest.raises(SystemExit) as error:
        reader.main()
    assert error.value.code == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ["diagnostics", "--details"], ["pipeline", "--check", "news"],
    ["status", "--max-chars", "512"],
    ["section", "--task", "1", "--max-chars", "511"],
    ["section", "--task", "1", "--view", "titles", "--index-only"],
])
def test_invalid_compact_options_make_no_request(reader, monkeypatch, args):
    monkeypatch.setattr("sys.argv", ["reader", *args])
    monkeypatch.setattr(reader.requests, "get", lambda *a, **k: pytest.fail("unexpected GET"))
    with pytest.raises(SystemExit) as error:
        reader.main()
    assert error.value.code == 2


def test_pipeline_projects_nested_state(reader, monkeypatch, capsys):
    calls = mock_get(reader, monkeypatch, ["pipeline"], {
        "run_id": 8, "running": False, "progress": 65, "state_recovery_required": True,
        "manual_waiting": {"task_id": 9, "phase": "decision", "payload": "large"},
        "resumable": {"run_id": 8, "reason": "interrupted", "cache": "large"},
        "logs": ["large"], "result": {"large": True}})
    reader.main()
    assert json.loads(capsys.readouterr().out) == {
        "run_id": 8, "running": False, "progress": 65, "state_recovery_required": True,
        "manual_waiting": {"task_id": 9, "phase": "decision"},
        "resumable": {"run_id": 8, "reason": "interrupted"}, "paused": None}
    assert calls[0][0].endswith("/pipeline/status")


SECTION_ARGS = ["section", "--task", "1", "--section", "news", "--sha256", "digest"]


def array_page(rows, query):
    start = query["offset"]
    end = min(start + query["limit"], len(rows))
    return {"input_sha256": "digest", "section": "news", "pointer": query["pointer"],
            "view": query["view"], "data": rows[start:end], "offset": start,
            "total": len(rows), "next_offset": end if end < len(rows) else None,
            "complete_section": start == 0 and end == len(rows)}


def test_budget_adapts_and_pages_every_row_without_truncation(reader, monkeypatch, capsys):
    rows = [{"title": str(i), "content": "body" * 60} for i in range(7)]
    offset, consumed = 0, []
    while offset is not None:
        calls = mock_get(reader, monkeypatch, SECTION_ARGS + ["--limit", "6", "--offset",
            str(offset), "--max-chars", "850"], lambda q: array_page(rows, q))
        reader.main()
        output = capsys.readouterr().out
        assert len(output) <= 850
        page = json.loads(output)
        consumed.extend(page["data"])
        assert all(q["expected_sha256"] == "digest" and q["offset"] == offset for _, q in calls)
        assert all(a[1]["limit"] > b[1]["limit"] for a, b in zip(calls, calls[1:]))
        offset = page["next_offset"]
    assert consumed == rows


@pytest.mark.parametrize("array", [False, True])
def test_oversized_object_returns_pointer_guidance(reader, monkeypatch, capsys, array):
    value = {"content": "never-dump-this" * 1000}
    mock_get(reader, monkeypatch, SECTION_ARGS + ["--max-chars", "600", "--pointer", "/nested"],
             lambda q: array_page([value], q) if array else {
                 "input_sha256": "digest", "data": value, "complete_section": True})
    reader.main()
    output = capsys.readouterr().out
    result = json.loads(output)
    assert len(output) <= 600 and "never-dump-this" not in output
    assert result["pointer"] == ("/nested/0" if array else "/nested")
    assert result["data_emitted"] is False and result["complete_section"] is False
    assert "--index-only" in result["guidance"]


@pytest.mark.parametrize("view,fields", [("titles", {"title": "headline", "source": "issuer"}),
                                        ("candidates", {"code": "000001", "name": "name"})])
def test_client_projection_preserves_indices_and_omissions(reader, monkeypatch, capsys, view, fields):
    rows = [{}, dict(fields, content="unread-body", nested={"details": "large"}), "non-object"]
    calls = mock_get(reader, monkeypatch, SECTION_ARGS + ["--view", view, "--offset", "1"],
                     lambda q: array_page(rows, q))
    reader.main()
    output = capsys.readouterr().out
    page = json.loads(output)
    assert calls[0][1]["view"] == "raw"
    assert page["full_body_reviewed"] is False
    assert page["data"] == [
        {"original_index": 1, "fields": fields, "omitted_fields": ["content", "nested"]},
        {"original_index": 2, "fields": {}, "omitted_fields": ["$value"]}]
    assert "unread-body" not in output


@pytest.mark.parametrize("change", [
    {"input_sha256": "changed"}, {"offset": 5}, {"next_offset": 1},
])
def test_bad_hash_or_pagination_fails_without_payload(reader, monkeypatch, capsys, change):
    mock_get(reader, monkeypatch, SECTION_ARGS, lambda q: dict(
        array_page([{"content": "private-body"}], q), **change))
    with pytest.raises(SystemExit) as error:
        reader.main()
    assert error.value.code == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize("view", ["raw", "text_groups"])
def test_existing_section_views_unchanged_without_budget(reader, monkeypatch, capsys, view):
    rows = [{"original_indices": [0, 2], "content": "whole body"}]
    calls = mock_get(reader, monkeypatch, SECTION_ARGS + ["--view", view],
                     lambda q: array_page(rows, q))
    reader.main()
    assert json.loads(capsys.readouterr().out) == array_page(rows, calls[0][1])
    assert calls[0][1]["view"] == view


def test_adaptive_hash_conflict_stops_without_output(reader, monkeypatch, capsys):
    calls = []

    def data(query):
        calls.append(dict(query))
        page = array_page([{"content": "x" * 700}] * 4, query)
        if len(calls) > 1:
            page["input_sha256"] = "changed-during-read"
        return page

    mock_get(reader, monkeypatch, SECTION_ARGS + ["--max-chars", "600"], data)
    with pytest.raises(SystemExit) as error:
        reader.main()
    assert error.value.code == 1 and len(calls) == 2
    assert not capsys.readouterr().out


def test_group_overflow_points_to_original_member(reader, monkeypatch, capsys):
    rows = [{"original_indices": [2, 4], "content": "small"},
            {"original_indices": [7, 9], "content": "x" * 900}]
    mock_get(reader, monkeypatch, SECTION_ARGS + ["--max-chars", "600", "--view", "text_groups",
        "--offset", "1", "--pointer", "/a~1b"], lambda q: array_page(rows, q))
    reader.main()
    assert json.loads(capsys.readouterr().out)["pointer"] == "/a~1b/7"


def test_oversized_index_and_pointer_still_give_bounded_guidance(reader, monkeypatch, capsys):
    mock_get(reader, monkeypatch, SECTION_ARGS + ["--max-chars", "512", "--index-only",
        "--pointer", "/" + "long" * 200], {"input_sha256": "digest",
        "sections": [{"name": "field" * 200, "type": "str"}]})
    reader.main()
    output = capsys.readouterr().out
    assert len(output) <= 512
    assert "--index-only" in json.loads(output)["guidance"]
    assert "fieldfield" not in output


def test_empty_array_keeps_terminal_pagination(reader, monkeypatch, capsys):
    mock_get(reader, monkeypatch, SECTION_ARGS + ["--max-chars", "512"],
             lambda q: array_page([], q))
    reader.main()
    page = json.loads(capsys.readouterr().out)
    assert page["data"] == [] and page["next_offset"] is None
    assert page["complete_section"] is True


def test_http_conflict_during_adaptation_is_not_retried(reader, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["reader", *SECTION_ARGS, "--max-chars", "600"])
    calls = []

    def get(url, **kwargs):
        calls.append(dict(kwargs["params"]))
        if len(calls) == 2:
            return type("Response", (), {"status_code": 409})()
        page = array_page([{"content": "x" * 700}] * 4, kwargs["params"])
        return type("Response", (), {"status_code": 200, "json": lambda self: {"data": page}})()

    monkeypatch.setattr(reader.requests, "get", get)
    with pytest.raises(SystemExit) as error:
        reader.main()
    output = capsys.readouterr()
    assert error.value.code == 1 and len(calls) == 2
    assert not output.out and "HTTP 409" in output.err
