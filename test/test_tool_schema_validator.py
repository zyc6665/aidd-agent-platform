"""Tool parameter schema validation: offline ``$ref`` handling."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.tools.schema_validator import (  # noqa: E402
    SchemaValidationError,
    ToolSchemaValidator,
    schema_accepts_null,
    validate_json_schema_definition,
)


def test_schema_accepts_null_for_boolean_schemas() -> None:
    # Draft-07 boolean schemas: ``true`` accepts every instance (null
    # included), ``false`` accepts none.  An inline boolean property must
    # behave like the same schema reached through ``$ref``.
    assert schema_accepts_null(True) is True
    assert schema_accepts_null(False) is False
    schema = {"type": "object", "properties": {"anything": True, "nothing": False}}
    assert schema_accepts_null(schema["properties"]["anything"], root=schema) is True
    assert schema_accepts_null(schema["properties"]["nothing"], root=schema) is False


def test_definition_accepts_resolvable_local_reference() -> None:
    schema = {
        "type": "object",
        "properties": {"mode": {"$ref": "#/definitions/mode"}},
        "definitions": {"mode": {"type": "string", "enum": ["fast", "slow"]}},
    }

    assert validate_json_schema_definition(schema) is schema


def test_definition_rejects_external_reference() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "https://example.com/schema.json"}},
    }

    with pytest.raises(ValueError, match="external"):
        validate_json_schema_definition(schema)


def test_definition_rejects_unresolvable_local_reference() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/definitions/missing"}},
        "definitions": {},
    }

    with pytest.raises(ValueError, match="unresolvable"):
        validate_json_schema_definition(schema)


def test_definition_rejects_whole_document_reference() -> None:
    schema = {"type": "object", "properties": {"x": {"$ref": "#"}}}

    with pytest.raises(ValueError, match="whole document"):
        validate_json_schema_definition(schema)


def test_input_params_report_external_reference_as_validation_error() -> None:
    # Schemas persisted before registration-time checks existed may still carry
    # an external reference.  Validation must fail closed instead of resolving
    # it over the network.
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "https://example.com/schema.json"}},
    }

    with pytest.raises(SchemaValidationError) as exc_info:
        ToolSchemaValidator.validate_input_params({"x": 1}, schema, raise_exception=True)

    assert exc_info.value.schema_path == "$ref"
    assert "offline" in exc_info.value.message


def test_definition_decodes_percent_encoded_pointer_tokens() -> None:
    schema = {
        "type": "object",
        "properties": {"mode": {"$ref": "#/definitions/a%20b"}},
        "definitions": {"a b": {"type": "string", "enum": ["fast"]}},
    }

    assert validate_json_schema_definition(schema) is schema


def test_definition_decodes_encoded_slash_before_pointer_split() -> None:
    # ``%2F`` is a separator once the whole fragment is percent-decoded, so it
    # must address a nested schema position, not a definition literally named
    # ``x/properties/y``.  Registration and run time must agree on this.
    schema = {
        "type": "object",
        "properties": {"mode": {"$ref": "#/definitions/nested%2Fproperties%2Fmode"}},
        "definitions": {
            "nested": {
                "type": "object",
                "properties": {"mode": {"type": "string", "enum": ["fast"]}},
            },
        },
    }

    assert validate_json_schema_definition(schema) is schema
    ToolSchemaValidator.validate_input_params(
        {"mode": "fast"}, schema, raise_exception=True
    )


def test_definition_accepts_boolean_subschema_reference() -> None:
    # Draft-07 allows ``true``/``false`` as schemas; a ``$ref`` to one must not
    # be rejected as "not a schema object".
    schema = {
        "type": "object",
        "properties": {"anything": {"$ref": "#/definitions/anything"}},
        "definitions": {"anything": True},
    }

    assert validate_json_schema_definition(schema) is schema
    ToolSchemaValidator.validate_input_params(
        {"anything": {"nested": [1, 2]}}, schema, raise_exception=True
    )


def test_definition_accepts_false_subschema_reference_and_rejects_all() -> None:
    schema = {
        "type": "object",
        "properties": {"nothing": {"$ref": "#/definitions/nothing"}},
        "definitions": {"nothing": False},
    }

    assert validate_json_schema_definition(schema) is schema
    with pytest.raises(SchemaValidationError):
        ToolSchemaValidator.validate_input_params(
            {"nothing": 1}, schema, raise_exception=True
        )


def test_definition_resolves_slash_named_definition_via_rfc6901_escape() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/definitions/a~1b"}},
        "definitions": {"a/b": {"type": "string"}},
    }

    assert validate_json_schema_definition(schema) is schema


def test_definition_rejects_reference_into_instance_value() -> None:
    # ``#/properties/x/default`` resolves to an object that merely looks like a
    # schema; the runtime rejects it, so registration must reject it too.
    schema = {
        "type": "object",
        "properties": {
            "x": {"type": "object", "default": {"type": "string"}},
        },
        "definitions": {},
    }
    schema["properties"]["y"] = {"$ref": "#/properties/x/default"}

    with pytest.raises(ValueError, match="not to a value"):
        validate_json_schema_definition(schema)


def test_definition_rejects_reference_cycle_through_all_of() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/definitions/a"}},
        "definitions": {
            "a": {"allOf": [{"$ref": "#/definitions/a"}]},
        },
    }

    with pytest.raises(ValueError, match="circular"):
        validate_json_schema_definition(schema)


def test_definition_ignores_ref_like_literals_in_default_values() -> None:
    # ``default`` holds an instance value, not a schema: a literal object with a
    # ``$ref`` key must not be treated as a reference.
    schema = {
        "type": "object",
        "properties": {
            "mode": {
                "type": "object",
                "default": {"$ref": "#/definitions/missing"},
            },
        },
    }

    assert validate_json_schema_definition(schema) is schema


def test_definition_rejects_circular_local_reference_chain() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/definitions/a"}},
        "definitions": {
            "a": {"$ref": "#/definitions/b"},
            "b": {"$ref": "#/definitions/a"},
        },
    }

    with pytest.raises(ValueError, match="circular"):
        validate_json_schema_definition(schema)


def test_definition_rejects_reference_to_non_schema_value() -> None:
    # ``#/type`` resolves to the string "object"; at run time jsonschema would
    # crash with AttributeError instead of reporting a validation error.
    schema = {"type": "object", "properties": {"x": {"$ref": "#/type"}}}

    with pytest.raises(ValueError, match="must point to a schema object"):
        validate_json_schema_definition(schema)


def test_definition_rejects_nested_id_declaration() -> None:
    # A nested ``$id`` changes the base URI, so the root-resolved check here
    # could pass while run-time resolution points elsewhere.
    schema = {
        "type": "object",
        "properties": {"x": {"$id": "nested/", "type": "string"}},
    }

    with pytest.raises(ValueError, match="must not declare '\\$id'"):
        validate_json_schema_definition(schema)


def test_input_params_fail_closed_for_non_schema_reference_target() -> None:
    schema = {"type": "object", "properties": {"x": {"$ref": "#/type"}}}

    with pytest.raises(SchemaValidationError) as exc_info:
        ToolSchemaValidator.validate_input_params({"x": 1}, schema, raise_exception=True)

    assert exc_info.value.schema_path == "$ref"
    assert "cannot be validated offline" in exc_info.value.message


def test_input_params_fail_closed_for_reference_cycle() -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/definitions/a"}},
        "definitions": {
            "a": {"$ref": "#/definitions/b"},
            "b": {"$ref": "#/definitions/a"},
        },
    }

    with pytest.raises(SchemaValidationError) as exc_info:
        ToolSchemaValidator.validate_input_params({"x": 1}, schema, raise_exception=True)

    assert exc_info.value.schema_path == "$ref"
    assert "cannot be validated offline" in exc_info.value.message
