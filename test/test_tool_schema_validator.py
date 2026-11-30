"""Tool parameter schema validation: offline ``$ref`` handling."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.tools.schema_validator import (  # noqa: E402
    SchemaValidationError,
    ToolSchemaValidator,
    validate_json_schema_definition,
)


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
