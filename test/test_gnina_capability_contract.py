"""GNINA tool capability registration and template contract tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.tool_contracts import collect_tool_contract_config_validation_errors  # noqa: E402
from app.services.tool_import_config import validate_tool_import_config  # noqa: E402
from app.tool_packages.loader import load_tool_package  # noqa: E402
from app.tool_packages.schemas import ToolPackageManifest  # noqa: E402
from app.tool_packages.validator import validate_tool_package  # noqa: E402
from app.tool_templates.loader import (  # noqa: E402
    build_tool_import_config_from_template,
    load_tool_template,
)
from app.tools.capabilities import (  # noqa: E402
    MODEL_FAMILY_BY_SLUG,
    get_capability,
)
from app.tools.schema_validator import (  # noqa: E402
    SchemaValidationError,
    ToolSchemaValidator,
)


EXAMPLE_GNINA_PACKAGE = PROJECT_ROOT / "example" / "gnina" / "tool-package"

# 前端 ScreenConfig.vue 实际提交的 GNINA dock / template_dock payload。
# 与 GNINA_SHARED_PARAM_KEYS + buildGninaParams() 保持一致：Vina 漏斗专属参数
# （pharmacophore_min_features / docking_score_cutoff / top_n）不会发给 GNINA。
GNINA_DOCK_PAYLOAD = {
    "mode": "dock",
    "cnn_scoring": "rescore",
    "box_size": 22.0,
    "exhaustiveness": 8,
    "n_poses": 9,
    "seed": 42,
    "device": "auto",
}
GNINA_TEMPLATE_DOCK_PAYLOAD = {
    **GNINA_DOCK_PAYLOAD,
    "mode": "template_dock",
    "template_mode": "mcs",
    "core_smarts": "c1ccccc1",
    "max_core_rmsd": 2.0,
    "template_num_confs": 10,
    "autobox_add": 4.0,
}
# 前端 library-vina（自动对接 Vina）实际提交的 params（SCREENING_PARAM_DEFAULTS）。
VINA_LIBRARY_PAYLOAD = {
    "box_size": 22,
    "exhaustiveness": 8,
    "n_poses": 9,
    "pharmacophore_min_features": 3,
    "docking_score_cutoff": -8.0,
    "top_n": 100,
    "seed": 42,
}


def _gnina_parameters_schemas() -> dict[str, dict]:
    template = load_tool_template("gnina-docking")
    manifest = load_tool_package(EXAMPLE_GNINA_PACKAGE)
    assert isinstance(manifest, ToolPackageManifest)
    return {
        "tool_template": template.input_schema,
        "tool_package": manifest.parameters_schema,
    }


def _vina_parameters_schema() -> dict:
    from app.services.platform_tool_seeding import build_platform_tool_specs

    for spec in build_platform_tool_specs():
        if spec.slug == "autodock-vina-docking":
            schema = spec.config.get("parameters_schema")
            assert isinstance(schema, dict), "Vina 1.1.0 parameters_schema missing"
            return schema
    raise AssertionError("autodock-vina-docking spec not found")


def test_gnina_capability_is_registered_with_expected_contract():
    capability = get_capability("gnina-docking")

    assert capability.tool_slug == "gnina-docking"
    assert capability.capability == "gnina-docking"
    assert capability.stage == "gnina-docking"
    assert capability.virtual is False
    assert MODEL_FAMILY_BY_SLUG["gnina-docking"] == "docking"

    assert [
        (item.semantic_type, item.field, item.required) for item in capability.inputs
    ] == [
        ("protein_structure@1", "protein_pdb", True),
        ("ligand_structure@1", "ligand_sdf", False),
        ("molecule_table@1", "ligand_smiles", False),
        ("binding_pocket@1", "binding_pocket", False),
        ("ligand_structure@1", "template_ligand", False),
    ]
    assert [
        (item.semantic_type, item.source, item.path, item.required)
        for item in capability.outputs
    ] == [
        ("molecule_table@1", "artifact", "docking_results", True),
        ("ligand_structure@1", "artifact", "docked_poses", True),
        ("run_report@1", "artifact", "report", False),
    ]


def test_gnina_template_loads_and_declares_required_inputs():
    template = load_tool_template("gnina-docking")

    assert template.metadata.template_key == "gnina-docking"
    assert template.metadata.slug == "gnina-docking"
    assert template.metadata.name == "GNINA CNN Docking & Template Docking"
    assert template.metadata.family == "drug_discovery"
    assert template.implementation.runtime == "gnina"
    assert template.resource_profile.timeout_minutes >= template.resource_profile.expected_minutes

    properties = template.input_schema["properties"]
    for key in (
        "mode",
        "cnn_scoring",
        "exhaustiveness",
        "n_poses",
        "output_poses",
        "box_size",
        "autobox_add",
        "template_mode",
        "core_smarts",
        "max_core_rmsd",
        "template_num_confs",
        "device",
        "seed",
    ):
        assert key in properties
    assert properties["mode"]["enum"] == ["dock", "template_dock", "minimize", "score_only"]
    assert properties["output_poses"]["type"] == "string"
    assert properties["output_poses"]["enum"] == ["best", "all"]
    assert properties["output_poses"]["default"] == "best"

    # P1-3：box_size 是标量（不再是与 Vina 1.0 一样的 [x,y,z] 数组），
    # 并与 tool-package/frontend 的 10~40 Å 口径一致。
    assert properties["box_size"] == {
        **properties["box_size"],
        "type": "number",
        "minimum": 10.0,
        "maximum": 40.0,
        "default": 22.0,
    }
    assert properties["autobox_add"]["type"] == "number"
    assert properties["autobox_add"]["minimum"] == 0.0
    assert properties["autobox_add"]["maximum"] == 20.0
    assert properties["autobox_add"]["default"] == 4.0
    assert properties["template_num_confs"]["type"] == "integer"
    assert properties["template_num_confs"]["minimum"] == 1
    assert properties["template_num_confs"]["maximum"] == 100
    assert properties["template_num_confs"]["default"] == 10
    assert template.input_schema["additionalProperties"] is False

    artifact_inputs = {slot.name: slot for slot in template.artifacts.inputs}
    assert set(artifact_inputs) == {
        "protein_pdb",
        "ligand_sdf",
        "ligand_smiles",
        "binding_pocket",
        "template_ligand",
    }
    assert artifact_inputs["protein_pdb"].type == "protein_structure@1"
    assert artifact_inputs["protein_pdb"].required is True
    assert artifact_inputs["ligand_sdf"].type == "ligand_structure@1"
    assert artifact_inputs["ligand_sdf"].required is False
    assert artifact_inputs["ligand_smiles"].type == "molecule_table@1"
    assert artifact_inputs["ligand_smiles"].required is False
    assert artifact_inputs["binding_pocket"].type == "binding_pocket@1"
    assert artifact_inputs["binding_pocket"].required is False
    assert artifact_inputs["template_ligand"].type == "ligand_structure@1"
    assert artifact_inputs["template_ligand"].required is False

    # P2-12：agent_capability 的槽位名与 capabilities.py 完全一致。
    capability = get_capability("gnina-docking")
    assert [
        (item.semantic_type, item.field, item.required)
        for item in template.agent_capability.inputs
    ] == [
        (item.semantic_type, item.field, item.required) for item in capability.inputs
    ]
    assert [slot.name for slot in template.artifacts.inputs] == [
        item.field for item in capability.inputs
    ]

    assert {slot.name: slot.type for slot in template.artifacts.outputs} == {
        "docked_poses": "ligand_structure@1",
        "report": "run_report@1",
        "docking_results": "molecule_table@1",
    }


def test_gnina_template_and_tool_package_schemas_are_identical():
    template = load_tool_template("gnina-docking")
    manifest = load_tool_package(EXAMPLE_GNINA_PACKAGE)

    assert isinstance(manifest, ToolPackageManifest)
    assert validate_tool_package(manifest).is_valid is True
    assert template.input_schema == manifest.parameters_schema


def test_gnina_smoke_inputs_have_no_dangling_example_paths():
    template = load_tool_template("gnina-docking")

    # P2-11：仓库里没有 examples/ 目录，smoke 样例不再引用不存在的文件。
    for sample in template.sample_inputs:
        assert sample.artifacts == {}
    assert template.smoke_test.input_artifacts == {}

    for params in (
        *[sample.params for sample in template.sample_inputs],
        template.smoke_test.params,
    ):
        for schema in _gnina_parameters_schemas().values():
            ToolSchemaValidator.validate_input_params(params, schema, raise_exception=True)


@pytest.mark.parametrize("schema_name", ["tool_template", "tool_package"])
def test_gnina_frontend_dock_payload_passes_real_schema(schema_name: str):
    schema = _gnina_parameters_schemas()[schema_name]

    # 不应抛 SchemaValidationError；前端 dock 模式真实 payload 必须被接受。
    ToolSchemaValidator.validate_input_params(
        dict(GNINA_DOCK_PAYLOAD), schema, raise_exception=True
    )


@pytest.mark.parametrize("schema_name", ["tool_template", "tool_package"])
def test_gnina_frontend_template_dock_payload_passes_real_schema(schema_name: str):
    schema = _gnina_parameters_schemas()[schema_name]

    ToolSchemaValidator.validate_input_params(
        dict(GNINA_TEMPLATE_DOCK_PAYLOAD), schema, raise_exception=True
    )


def test_gnina_template_dock_payload_accepts_optional_center_coordinates():
    payload = {
        **GNINA_DOCK_PAYLOAD,
        "center_x": 1.5,
        "center_y": -2.0,
        "center_z": 3.25,
    }

    for schema in _gnina_parameters_schemas().values():
        ToolSchemaValidator.validate_input_params(payload, schema, raise_exception=True)


def test_vina_library_payload_matches_vina_schema():
    schema = _vina_parameters_schema()

    # library-vina 真实 payload（含 Vina 漏斗参数）必须通过 Vina 契约。
    ToolSchemaValidator.validate_input_params(
        dict(VINA_LIBRARY_PAYLOAD), schema, raise_exception=True
    )


@pytest.mark.parametrize("schema_name", ["tool_template", "tool_package"])
def test_gnina_rejects_vina_only_funnel_parameters(schema_name: str):
    schema = _gnina_parameters_schemas()[schema_name]

    # P1-1：additionalProperties: false 必须明确拒绝误传给 GNINA 的 Vina 参数。
    for key in ("top_n", "pharmacophore_min_features", "docking_score_cutoff"):
        payload = {**GNINA_DOCK_PAYLOAD, key: VINA_LIBRARY_PAYLOAD[key]}
        with pytest.raises(SchemaValidationError):
            ToolSchemaValidator.validate_input_params(
                payload, schema, raise_exception=True
            )


def test_gnina_template_projects_to_valid_tool_import_config():
    template = load_tool_template("gnina-docking")
    config = build_tool_import_config_from_template(
        template,
        executor_type="docker_image",
        executor_config={"image": "registry.example/aidd/gnina:latest", "command": ["/app/run"]},
    )

    validated = validate_tool_import_config(config)
    tool_config = validated["tool_config"]

    assert validated["slug"] == "gnina-docking"
    assert tool_config["template_key"] == "gnina-docking"
    assert tool_config["tool_family"] == "drug_discovery"
    assert tool_config["agent_capability"]["capability"] == "molecular_docking"
    assert tool_config["output_schema"]["properties"]["result_version"]["const"] == (
        "aidd.platform/result"
    )
    assert collect_tool_contract_config_validation_errors(
        tool_slug=validated["slug"],
        config=tool_config,
    ) == []
