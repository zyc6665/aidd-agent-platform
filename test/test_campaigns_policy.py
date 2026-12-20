"""Campaign policy 纯函数测试（DD01）：摘要口径、范围覆盖、未知字段与预算边界。"""

from __future__ import annotations

import pytest

from app.services.campaigns.policy import (
    NON_SEMANTIC_SCOPE_FIELDS,
    REQUIRED_SCOPE_FIELDS,
    SCOPE_DIGEST_FIELDS,
    PolicyViolationError,
    scope_covers,
    scope_digest,
    validate_budget_limit,
    validate_scope,
)

OPTIONAL_SEMANTIC_FIELDS = tuple(
    field for field in SCOPE_DIGEST_FIELDS if field not in REQUIRED_SCOPE_FIELDS
)


def _base_scope() -> dict:
    return {
        "project_id": "P1",
        "campaign_id": "C1",
        "revision": 1,
        "input_refs": ["S1", "S2"],
        "tool_versions": {"dock": "1.0"},
        "allowed_actions": ["preview", "authorize"],
        "derivation_limits": {"max_rounds": 2},
    }


def test_scope_digest_is_stable_across_key_order():
    base = _base_scope()
    reordered = dict(reversed(list(base.items())))
    assert scope_digest(base) == scope_digest(reordered)


@pytest.mark.parametrize(
    "patch",
    [
        {"project_id": "P2"},
        {"campaign_id": "C2"},
        {"revision": 2},
        {"input_refs": ["S1"]},
        {"tool_versions": {"dock": "2.0"}},
        {"allowed_actions": ["preview"]},
        {"derivation_limits": {"max_rounds": 3}},
    ],
)
def test_scope_digest_is_sensitive_to_every_semantic_field(patch: dict):
    base = _base_scope()
    assert scope_digest({**base, **patch}) != scope_digest(base)


def test_scope_digest_rejects_unknown_field():
    scope = {**_base_scope(), "mystery_flag": True}
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_digest(scope)
    assert exc_info.value.reason == "UNKNOWN_SCOPE_FIELDS"
    assert exc_info.value.fields == ("mystery_flag",)


@pytest.mark.parametrize("field", NON_SEMANTIC_SCOPE_FIELDS)
def test_scope_digest_ignores_non_semantic_fields(field: str):
    base = _base_scope()
    assert scope_digest({**base, field: "metadata-value"}) == scope_digest(base)


def test_scope_digest_ignores_explicit_metadata_examples():
    base = _base_scope()
    decorated = {
        **base,
        "display_name": "方案 A",
        "created_at": "2026-12-20T00:00:00Z",
        "request_id": "req-001",
    }
    assert scope_digest(decorated) == scope_digest(base)


def test_validate_scope_accepts_valid_scope_and_non_semantic_fields():
    scope = {
        **_base_scope(),
        "display_name": "方案 A",
        "created_at": "2026-12-20T00:00:00Z",
        "request_id": "req-001",
    }
    assert validate_scope(scope) == []


def test_validate_scope_reports_missing_required_fields():
    assert set(validate_scope({"project_id": "P1"})) == {"input_refs", "tool_versions"}


def test_validate_scope_rejects_unknown_field():
    scope = {**_base_scope(), "mystery_flag": True}
    with pytest.raises(PolicyViolationError) as exc_info:
        validate_scope(scope)
    assert exc_info.value.reason == "UNKNOWN_SCOPE_FIELDS"
    assert exc_info.value.fields == ("mystery_flag",)


def test_scope_covers_accepts_subset_and_list_subset():
    grant = _base_scope()
    requested = {
        **_base_scope(),
        "input_refs": ["S1"],
        "allowed_actions": ["preview"],
    }
    assert scope_covers(grant, requested)


@pytest.mark.parametrize("field", OPTIONAL_SEMANTIC_FIELDS)
def test_scope_covers_rejects_when_requested_omits_grant_field(field: str):
    """requested 省略但 grant 带有该限制 → 未覆盖，不能默默放宽。"""
    grant = _base_scope()
    requested = {key: value for key, value in _base_scope().items() if key != field}
    assert not scope_covers(grant, requested)


def test_scope_covers_skips_fields_absent_on_both_sides():
    grant = _base_scope()
    requested = _base_scope()
    for key in ("allowed_actions", "derivation_limits"):
        grant.pop(key)
        requested.pop(key)
    assert scope_covers(grant, requested)


def test_scope_covers_rejects_both_empty_scopes():
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_covers({}, {})
    assert exc_info.value.reason == "INCOMPLETE_SCOPE"
    assert set(exc_info.value.fields) == set(REQUIRED_SCOPE_FIELDS)


def test_scope_covers_rejects_when_both_sides_miss_project_id():
    grant = {key: value for key, value in _base_scope().items() if key != "project_id"}
    requested = {key: value for key, value in _base_scope().items() if key != "project_id"}
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_covers(grant, requested)
    assert exc_info.value.reason == "INCOMPLETE_SCOPE"
    assert exc_info.value.fields == ("project_id",)


@pytest.mark.parametrize("side", ["grant", "requested"])
@pytest.mark.parametrize("field", REQUIRED_SCOPE_FIELDS)
@pytest.mark.parametrize("empty_value", [None, "", [], {}])
def test_scope_covers_rejects_empty_required_field(side: str, field: str, empty_value):
    grant = _base_scope()
    requested = _base_scope()
    if side == "grant":
        grant[field] = empty_value
    else:
        requested[field] = empty_value
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_covers(grant, requested)
    assert exc_info.value.reason == "INCOMPLETE_SCOPE"
    assert exc_info.value.fields == (field,)


@pytest.mark.parametrize("blank", ["   ", "\t\n"])
def test_scope_covers_rejects_whitespace_project_id_on_both_sides(blank: str):
    grant = {**_base_scope(), "project_id": blank}
    requested = {**_base_scope(), "project_id": blank}
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_covers(grant, requested)
    assert exc_info.value.reason == "INCOMPLETE_SCOPE"
    assert exc_info.value.fields == ("project_id",)


@pytest.mark.parametrize("side", ["grant", "requested"])
@pytest.mark.parametrize("blank", ["   ", "\t\n", " \t \n"])
def test_scope_covers_rejects_whitespace_project_id_on_one_side(side: str, blank: str):
    grant = _base_scope()
    requested = _base_scope()
    if side == "grant":
        grant["project_id"] = blank
    else:
        requested["project_id"] = blank
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_covers(grant, requested)
    assert exc_info.value.reason == "INCOMPLETE_SCOPE"
    assert "project_id" in exc_info.value.fields


@pytest.mark.parametrize("project_id", ["P1", "P 1", " P1 "])
def test_scope_covers_accepts_non_blank_project_id(project_id: str):
    grant = {**_base_scope(), "project_id": project_id}
    requested = {**_base_scope(), "project_id": project_id}
    assert scope_covers(grant, requested)


def test_validate_scope_reports_whitespace_required_field():
    scope = {**_base_scope(), "project_id": "   "}
    assert validate_scope(scope) == ["project_id"]


def test_scope_covers_reports_union_of_missing_required_fields():
    grant = {**_base_scope(), "input_refs": []}
    requested = {key: value for key, value in _base_scope().items() if key != "tool_versions"}
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_covers(grant, requested)
    assert exc_info.value.reason == "INCOMPLETE_SCOPE"
    assert exc_info.value.fields == ("input_refs", "tool_versions")


@pytest.mark.parametrize(
    "patch",
    [
        {"input_refs": ["S1", "S9"]},
        {"tool_versions": {"dock": "2.0"}},
        {"allowed_actions": ["preview", "handoff"]},
        {"revision": 2},
    ],
)
def test_scope_covers_rejects_uncovered_semantic_changes(patch: dict):
    grant = _base_scope()
    requested = {**_base_scope(), **patch}
    assert not scope_covers(grant, requested)


def test_scope_covers_rejects_semantic_field_missing_from_grant():
    grant = {key: value for key, value in _base_scope().items() if key != "allowed_actions"}
    requested = _base_scope()
    assert not scope_covers(grant, requested)


@pytest.mark.parametrize("side", ["grant", "requested"])
def test_scope_covers_rejects_unknown_field(side: str):
    grant = _base_scope()
    requested = _base_scope()
    if side == "grant":
        grant["mystery_flag"] = True
    else:
        requested["mystery_flag"] = True
    with pytest.raises(PolicyViolationError) as exc_info:
        scope_covers(grant, requested)
    assert exc_info.value.reason == "UNKNOWN_SCOPE_FIELDS"
    assert exc_info.value.fields == ("mystery_flag",)


def test_scope_covers_ignores_non_semantic_fields():
    grant = {**_base_scope(), "display_name": "grant view", "request_id": "g-1"}
    requested = {
        **_base_scope(),
        "display_name": "request view",
        "created_at": "2026-12-20T00:00:00Z",
        "request_id": "r-1",
    }
    assert scope_covers(grant, requested)


@pytest.mark.parametrize("value", [0, 0.0, 1, 12.5])
def test_validate_budget_limit_accepts_non_negative_finite(value):
    validate_budget_limit(value)


@pytest.mark.parametrize(
    "value",
    [-0.01, -1, float("inf"), float("-inf"), float("nan")],
)
def test_validate_budget_limit_rejects_invalid(value):
    with pytest.raises(PolicyViolationError) as exc_info:
        validate_budget_limit(value)
    assert exc_info.value.reason == "INVALID_BUDGET_LIMIT"
    assert exc_info.value.fields == ("budget_limit",)
