"""p8-1: must_score / policy must_keep cannot silently default."""
import json
from app.services.manual_ai_lean import must_score_indices, audit_scoring, expand_lean_output, MAX_DEFAULT_SCORE


def test_policy_must_keep_in_must_score_indices():
    sources = [
        {"title": "普通新闻无关紧要", "k": ""},
        {"title": "央行、证监会将于明天召开座谈会 研究推动支持资本市场工具使用",
         "k": "policy", "_prefilter": {"hits": ["policy"], "tier": "A"}},
        {"title": "某公司中标重大合同", "k": "order"},
    ]
    must = must_score_indices(sources, focus=[])
    assert 1 in must
    assert "政策" in must[1]


def test_missing_policy_must_score_fails_check():
    sources = [
        {"title": "央行、证监会将于明天召开座谈会 研究推动支持资本市场工具使用",
         "k": "policy", "_prefilter": {"hits": ["policy"]}},
        {"title": "例行资讯", "k": ""},
    ]
    output = {"default_score": 3, "items": []}  # silent default everything
    rep = audit_scoring(output, sources, focus=[])
    assert not rep["ok"]
    assert 0 in rep["must_missing"]
    assert any("必须逐条打分" in p for p in rep["problems"])


def test_expand_still_defaults_non_must_but_audit_catches_must():
    sources = [
        {"title": "央行召开股票回购增持再贷款座谈会", "k": "policy",
         "_prefilter": {"hits": ["policy"]}},
        {"title": "天气不错", "k": ""},
    ]
    raw = {"default_score": 3, "items": []}
    expanded = expand_lean_output(json.loads(json.dumps(raw)), sources)
    # expand fills defaults for coverage
    assert len(expanded["items"]) == 2
    assert all(r.get("rule") == "manual_default_score" for r in expanded["items"])
    # but audit on the *raw* output (CLI path) fails for must
    rep = audit_scoring(raw, sources, focus=[])
    assert not rep["ok"]
    assert rep["must_missing"] == [0]
