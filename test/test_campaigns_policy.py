"""Campaign policy 纯函数测试（DD01）：摘要口径、范围覆盖、未知字段与预算边界。"""

from __future__ import annotations

import pytest

from app.services.campaigns.policy import (
    NON_SEMANTIC_SCOPE_FIELDS,
    PolicyViolationError,
    scope_covers,
    scope_digest,
    validate_budget_limit,
    validate_scope,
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


def test_scope_digest_is_sensitive_to_extra_semantic_field():
    base = _base_scope()
    with_extra = {**base, "extra_semantic_scope": "delta"}
    assert scope_digest(with_extra) != scope_digest(base)
    assert scope_digest({**base, "extra_semantic_scope": "delta"}) != scope_digest(
        {**base, "extra_semantic_scope": "other"}
    )


def test_scope_digest_changes_when_semantic_value_changes():
    base = _base_scope()
    assert scope_digest({**base, "allowed_actions": ["preview"]}) != scope_digest(base)
    assert scope_digest({**base, "revision": 2}) != scope_digest(base)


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


@pytest.mark.parametrize(
    "patch",
    [
        {"input_refs": ["S1", "S9"]},
        {"tool_versions": {"dock": "2.0"}},
        {"allowed_actions": ["preview", "handoff"]},
        {"revision": 2},
        {"extra_semantic_scope": "delta"},
    ],
)
def test_scope_covers_rejects_uncovered_semantic_changes(patch: dict):
    grant = _base_scope()
    requested = {**_base_scope(), **patch}
    assert not scope_covers(grant, requested)


def test_scope_covers_ignores_non_semantic_fields():
    grant = {**_base_scope(), "display_name": "grant view", "request_id": "g-1"}
    requested = {
        **_base_scope(),
        "display_name": "request view",
        "created_at": "2026-12-20T00:00:00Z",
        "request_id": "r-1",
    }
    assert scope_covers(grant, requested)


def test_scope_covers_allows_grant_with_extra_semantic_field():
    grant = {**_base_scope(), "extra_grant_field": "allowed"}
    assert scope_covers(grant, _base_scope())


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
