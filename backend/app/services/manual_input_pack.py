"""Lossless, read-only access to manual task inputs, with explicit coverage."""

import hashlib
import json


def _text_groups(rows):
    groups, seen = [], {}
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or not isinstance(row.get("title"), str)
                or not isinstance(row.get("content"), str) or not row["content"].strip()):
            groups.append({"original_indices": [index], "raw": row})
            continue
        key = (row["title"], row["content"])
        if key not in seen:
            seen[key] = len(groups)
            groups.append({"title": key[0], "content": key[1], "members": [], "original_indices": []})
        group = groups[seen[key]]
        group["original_indices"].append(index)
        group["members"].append({"index": index, "metadata": {
            k: v for k, v in row.items() if k not in {"title", "content"}
        }})
    return groups


def build_input_pack(task, *, section=None, offset=0, limit=50, expected_sha256=None,
                     pointer="", index_only=False, view="raw"):
    raw = task.input_json or "{}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if expected_sha256 is not None and expected_sha256 != digest:
        raise ValueError("Input changed; reload the manifest before continuing.")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Input is not an object; inspect the full task.")
    result = {
        "task_id": task.id, "run_id": task.run_id, "task_type": task.task_type,
        "status": task.status, "input_sha256": digest,
        "read_only": True, "freshness_verified": False,
    }
    if view not in {"raw", "text_groups"}:
        raise ValueError("Unknown input view")
    value = payload if section is None else payload[section]
    if pointer:
        if not pointer.startswith("/"):
            raise ValueError("Pointer must start with /")
        for token in pointer[1:].split("/"):
            # Decode JSON Pointer escapes once; never interpret dots as paths.
            token = token.replace("~1", "/").replace("~0", "~")
            if isinstance(value, dict):
                value = value[token]
            elif isinstance(value, list) and token.isdigit() and int(token) < len(value):
                value = value[int(token)]
            else:
                raise KeyError(token)
    result.update(section=section, pointer=pointer, view=view)
    if view == "text_groups":
        if not isinstance(value, list):
            raise ValueError("Text grouping requires an array")
        result["original_total"] = len(value)
        value = _text_groups(value)
        result["notice"] = "Exact text reuse only, not event equivalence. Preserve member dates/sources and original indices; no automatic shared scores."
    if (section is None and not pointer and view == "raw") or index_only:
        if not isinstance(value, dict):
            raise ValueError("Index requires an object; use array pagination instead")
        result["sections"] = [
            {"name": key, "type": type(value).__name__,
             "chars": len(json.dumps(value, ensure_ascii=False)),
             "items": len(value) if isinstance(value, list) else None}
            for key, value in value.items()
        ]
        result["notice"] = (
            "Index only, not research evidence. Read all required sections, guardrails "
            "and audit data. Arrays require all pages for full coverage. A hash "
            "detects changes, not freshness; existing pre-submit checks still apply."
        )
        return result
    if isinstance(value, list):
        limit = max(1, min(limit, 200))
        if offset < 0 or offset > len(value):
            raise ValueError("Offset outside section bounds.")
        end = min(offset + limit, len(value))
        result.update(data=value[offset:end], offset=offset, total=len(value),
                      next_offset=end if end < len(value) else None,
                      complete_section=offset == 0 and end == len(value))
    else:
        if offset:
            raise ValueError("Offset is only supported for arrays.")
        result.update(data=value, complete_section=True)
    return result
