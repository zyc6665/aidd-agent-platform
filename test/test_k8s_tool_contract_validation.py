"""Semantic validation for managed K8s Job tool contracts."""

from types import SimpleNamespace


_IMAGE_DIGEST = "sha256:" + "b" * 64
_IMAGE_REFERENCE = f"registry.example/aidd/compute-boltz2-affinity@{_IMAGE_DIGEST}"


def _tool_package_v2_manifest(*, resources: dict | None = None) -> dict:
    return {
        "api_version": "aidd.sciminer/tool-package",
        "kind": "ToolPackage",
        "metadata": {
            "slug": "boltz2-affinity-prediction",
            "name": "Boltz-2 affinity prediction",
            "version": "1.0.0",
        },
        "parameters_schema": {"type": "object", "properties": {}},
        "runtime": {
            "artifacts": {
                "primary": {
                    "kind": "container",
                    "image": _IMAGE_REFERENCE,
                    "image_digest": _IMAGE_DIGEST,
                },
                "fallback": {
                    "kind": "container",
                    "image": _IMAGE_REFERENCE,
                    "image_digest": _IMAGE_DIGEST,
                },
            }
        },
        "variants": [
            {
                "name": "nvidia-cuda",
                "resources": resources or {},
            }
        ],
    }


def test_k8s_job_is_a_supported_tool_executor_type():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="managed-model",
        config={
            "type": "k8s_job",
            "runtime": {"image": f"registry.example/model@sha256:{'a' * 64}"},
            "resource_profile": "gpu-large",
        },
    )

    assert not any("executor.type" in error for error in errors)


def test_k8s_job_contract_rejects_tool_selected_cluster_credentials():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="managed-model",
        config={
            "type": "k8s_job",
            "resource_profile": "gpu-large",
            "runtime": {"image": f"registry.example/model@sha256:{'a' * 64}"},
            "namespace": "other-tenant",
        },
    )

    assert "k8s_job.namespace is platform-managed" in errors


def test_k8s_job_contract_rejects_unregistered_resource_profile():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="managed-model",
        config={
            "type": "k8s_job",
            "runtime": {"image": f"registry.example/model@sha256:{'a' * 64}"},
            "resource_profile": "unknown-profile",
        },
    )

    assert "k8s_job.resource_profile is not registered: unknown-profile" in errors


def test_tool_package_v2_config_accepts_config_image_and_dict_profile():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="boltz2-affinity-prediction",
        config={
            "type": "k8s_job",
            "image": _IMAGE_REFERENCE,
            "runtime": {"weights": {"mounts": []}},
            "resource_profile": {
                "tier": "gpu",
                "cpu": 8,
                "memory_gb": 32,
                "gpu_required": True,
            },
            "tool_package_manifest": _tool_package_v2_manifest(),
        },
    )

    assert errors == []


def test_tool_package_v2_config_rejects_manifest_only_image_and_variant_resources():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="boltz2-affinity-prediction",
        config={
            "type": "k8s_job",
            "variant": "nvidia-cuda",
            "tool_package_manifest": _tool_package_v2_manifest(
                resources={
                    "cpu": 8,
                    "memory_mb": 32768,
                    "gpu_memory_mb": 32768,
                }
            ),
        },
    )

    assert "k8s_job.runtime.image must use an immutable sha256 digest" in errors
    assert "k8s_job.resource_profile is required" in errors


def test_tool_package_v2_config_rejects_unsupported_dict_resource_profile_keys():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="boltz2-affinity-prediction",
        config={
            "type": "k8s_job",
            "image": _IMAGE_REFERENCE,
            "resource_profile": {
                "tier": "gpu",
                "cpu": 8,
                "memory_mb": 32768,
            },
            "tool_package_manifest": _tool_package_v2_manifest(),
        },
    )

    assert "k8s_job.resource_profile contains unsupported keys: memory_mb" in errors


def test_tool_package_v2_config_rejects_missing_immutable_image():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    config = {
        "type": "k8s_job",
        "image": "registry.example/aidd/compute-boltz2-affinity:latest",
        "resource_profile": {"tier": "gpu"},
        "tool_package_manifest": _tool_package_v2_manifest(),
    }
    manifest = config["tool_package_manifest"]
    manifest["runtime"]["artifacts"]["primary"] = {
        "kind": "container",
        "image": config["image"],
    }

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="boltz2-affinity-prediction",
        config=config,
    )

    assert "k8s_job.runtime.image must use an immutable sha256 digest" in errors


def test_tool_package_v2_config_rejects_missing_resource_profile():
    from app.services.tool_contract_validation import collect_tool_contract_config_validation_errors

    errors = collect_tool_contract_config_validation_errors(
        tool_slug="boltz2-affinity-prediction",
        config={
            "type": "k8s_job",
            "image": _IMAGE_REFERENCE,
            "tool_package_manifest": _tool_package_v2_manifest(),
        },
    )

    assert "k8s_job.resource_profile is required" in errors


def test_validated_tool_contract_serializes_tool_package_v2_k8s_job_as_valid():
    from app.services.tool_presentation import build_validated_tool_contract

    tool = SimpleNamespace(
        id="tool-boltz2-affinity",
        slug="boltz2-affinity-prediction",
        name="Boltz-2 affinity prediction",
        description=None,
        status="published",
        is_public=True,
        current_version=SimpleNamespace(
            id="version-boltz2-affinity",
            version="1.0.0",
            is_active=True,
            deprecated=False,
            config={
                "type": "k8s_job",
                "image": _IMAGE_REFERENCE,
                "resource_profile": {"tier": "gpu", "cpu": 8, "memory_gb": 32},
                "input_schema": {"type": "object", "properties": {}},
                "output_schema": {"type": "object", "properties": {}},
                "tool_package_manifest": _tool_package_v2_manifest(),
            },
        ),
    )

    contract = build_validated_tool_contract(tool)

    assert contract["validation"] == {"status": "valid", "errors": []}
