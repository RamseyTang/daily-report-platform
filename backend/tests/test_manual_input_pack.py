import json
from types import SimpleNamespace

import pytest

from app.services.manual_input_pack import build_input_pack
from app.services.manual_ai_service import task_to_dict


def task():
    return SimpleNamespace(
        id=42, run_id=7, task_type="pipeline_scoring", status="pending",
        input_json=json.dumps({"news": list(range(123)), "workflow_guardrails": {"price": "snapshot"}}),
        output_json=None, input_ref="{}", result_ref=json.dumps({"body": "x" * 100000}),
        error_msg="x" * 600, applying_at=None, notification_state="pending",
        schema_version=1, created_at=None, submitted_at=None, applied_at=None,
    )


def test_compact_omits_payload_and_refs_without_changing_legacy():
    source = task()
    compact = task_to_dict(source, compact=True)
    assert not {"input_json", "output_json", "schema", "result_ref", "input_ref"} & compact.keys()
    assert compact["error_truncated"] is True
    assert len(compact["error_msg"]) == 500
    assert task_to_dict(source, include_payload=False)["result_ref"]["body"] == "x" * 100000


def test_manifest_and_pages_are_lossless_and_read_only():
    source = task()
    original = vars(source).copy()
    manifest = build_input_pack(source)
    assert [s["name"] for s in manifest["sections"]] == ["news", "workflow_guardrails"]
    assert "data" not in manifest
    recovered, offset = [], 0
    while offset is not None:
        page = build_input_pack(source, section="news", offset=offset, limit=50,
                                expected_sha256=manifest["input_sha256"])
        recovered.extend(page["data"])
        offset = page["next_offset"]
    assert recovered == list(range(123))
    assert build_input_pack(source, section="workflow_guardrails")["data"] == {"price": "snapshot"}
    assert vars(source) == original


def test_changed_input_missing_section_and_invalid_offsets():
    source = task()
    digest = build_input_pack(source)["input_sha256"]
    source.input_json = "{}"
    with pytest.raises(ValueError, match="changed"):
        build_input_pack(source, expected_sha256=digest)
    with pytest.raises(KeyError):
        build_input_pack(source, section="missing")
    with pytest.raises(ValueError, match="bounds"):
        build_input_pack(task(), section="news", offset=124)
    with pytest.raises(ValueError, match="arrays"):
        build_input_pack(task(), section="workflow_guardrails", offset=1)


def test_compact_and_pack_api(client, auth_headers, db):
    from app.models.manual_ai import ManualAITask

    source = ManualAITask(task_type="pipeline_scoring", status="pending",
                          input_json='{"news":[1,2,3]}', result_ref='{"large":"body"}')
    db.add(source)
    db.commit()
    url = f"/api/manual-ai/tasks/{source.id}"
    assert client.get(url + "/input-pack").status_code in (401, 403)
    compact = client.get(url + "?compact=true", headers=auth_headers).json()["data"]
    assert "result_ref" not in compact
    listing = client.get("/api/manual-ai/tasks?compact=true", headers=auth_headers).json()["data"]
    assert all("result_ref" not in row for row in listing)
    assert "result_ref" in client.get(url, headers=auth_headers).json()["data"]
    manifest = client.get(url + "/input-pack", headers=auth_headers).json()["data"]
    page = client.get(url + "/input-pack", params={"section": "news", "limit": 2,
        "expected_sha256": manifest["input_sha256"]}, headers=auth_headers).json()["data"]
    assert page["data"] == [1, 2] and page["next_offset"] == 2
    assert client.get(url + "/input-pack?section=missing", headers=auth_headers).status_code == 404
    assert client.get(url + "/input-pack?expected_sha256=old", headers=auth_headers).status_code == 409


def test_nested_audit_index_and_escaped_pointer_are_lossless():
    source = task()
    source.input_json = json.dumps({"state_audit": {"account": {"a/b": {"~key": [1, 2]}}}})
    index = build_input_pack(source, section="state_audit", index_only=True)
    assert [item["name"] for item in index["sections"]] == ["account"]
    page = build_input_pack(source, section="state_audit", pointer="/account/a~1b/~0key", limit=1)
    assert page["data"] == [1] and page["next_offset"] == 1
    with pytest.raises(KeyError):
        build_input_pack(source, section="state_audit", pointer="/missing")
    with pytest.raises(ValueError):
        build_input_pack(source, section="state_audit", pointer="account")


def test_text_group_round_trip_keeps_dates_sources_indices_and_empty_rows():
    rows = [
        {"title": "A", "content": "exact body", "source": "one", "date": "2026-09-14"},
        {"title": "A", "content": "exact body", "source": "two", "date": "2026-09-15"},
        {"title": "A", "content": "different body", "url": "example"},
        {"title": "A", "content": ""}, {"title": "A", "content": ""}, None,
    ]
    source = task()
    source.input_json = json.dumps({"news": rows})
    before = source.input_json
    groups = []
    offset = 0
    while offset is not None:
        page = build_input_pack(source, section="news", view="text_groups", offset=offset, limit=2)
        assert page["original_total"] == 6
        groups.extend(page["data"])
        offset = page["next_offset"]
    assert len(groups) == 5
    recovered = {}
    for group in groups:
        if "raw" in group:
            recovered[group["original_indices"][0]] = group["raw"]
        else:
            for member in group["members"]:
                recovered[member["index"]] = dict(member["metadata"], title=group["title"], content=group["content"])
    assert [recovered[i] for i in range(6)] == rows
    assert source.input_json == before


def test_input_view_parameters_are_authenticated_and_validated(client, auth_headers, db):
    from app.models.manual_ai import ManualAITask
    source = ManualAITask(task_type="pipeline_scoring", status="pending",
        input_json='{"state_audit":{"account":{"cash":1}},"news":[]}')
    db.add(source)
    db.commit()
    url = f"/api/manual-ai/tasks/{source.id}/input-pack"
    response = client.get(url, params={"section": "state_audit", "pointer": "/account", "index_only": True}, headers=auth_headers)
    assert response.json()["data"]["sections"][0]["name"] == "cash"
    assert client.get(url, params={"section": "news", "view": "text_groups"}, headers=auth_headers).json()["data"]["original_total"] == 0
    assert client.get(url, params={"view": "invalid"}, headers=auth_headers).status_code == 409
