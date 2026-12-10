"""工具导入配置归一化与校验。"""

from __future__ import annotations

import copy
import json
import shlex
from pathlib import Path
from typing import Any, Dict

from app.services.tool_runtime_reference import (
    has_immutable_k8s_job_image,
    resolve_k8s_job_resource_profile,
    unknown_k8s_job_resource_profile_keys,
)

try:
    from jsonschema import Draft7Validator

    HAS_JSONSCHEMA = True
except ImportError:  # pragma: no cover - 兜底分支
    HAS_JSONSCHEMA = False


class ToolImportConfigError(ValueError):
    """工具导入配置错误。"""


# SSH 执行通道已退役（2026-11 执行通道收敛，统一 k8s_job）；导入配置不再接受 ssh_job。
SUPPORTED_TOOL_TYPES = {"docker_image", "python_script", "k8s_job"}


def resolve_script_relative_path(script_file: str | Path, target_path: str | Path) -> Path:
    """基于脚本文件位置解析目标路径。"""
    return Path(script_file).resolve().parent / Path(target_path)


def load_tool_import_config(config_path: str | Path) -> Dict[str, Any]:
    """从 JSON 文件读取并校验工具导入配置。"""
    path = Path(config_path)
    with open(path, "r", encoding="utf-8") as config_file:
        raw_config = json.load(config_file)

    normalized_config = normalize_tool_import_config(raw_config)
    return validate_tool_import_config(normalized_config)


def normalize_tool_import_config(raw_config: Dict[str, Any]) -> Dict[str, Any]:
    """将历史配置归一化为当前平台导入格式。"""
    config = copy.deepcopy(raw_config)

    if "display_name" in config and not config.get("name"):
        config["name"] = config["display_name"]

    tool_config = config.get("tool_config")
    if not isinstance(tool_config, dict):
        return config

    _move_root_schema_to_tool_config(config, tool_config, "input_schema")
    _move_root_schema_to_tool_config(config, tool_config, "output_schema")
    _move_root_schema_to_tool_config(config, tool_config, "example_params")

    if "timeout" in tool_config and "timeout_sec" not in tool_config:
        tool_config["timeout_sec"] = tool_config.pop("timeout")

    tool_type = tool_config.get("type")
    if tool_type == "python_script":
        if "script" in tool_config and "script_path" not in tool_config:
            tool_config["script_path"] = tool_config.pop("script")
    elif tool_type == "docker_image":
        command = tool_config.get("command")
        if isinstance(command, str):
            tool_config["command"] = shlex.split(command)

    return config


def validate_tool_import_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """校验工具导入配置。"""
    normalized_config = normalize_tool_import_config(config)

    _require_non_empty_string(normalized_config, "name")
    _require_non_empty_string(normalized_config, "slug")
    _require_non_empty_string(normalized_config, "version")

    tool_config = normalized_config.get("tool_config")
    if not isinstance(tool_config, dict):
        raise ToolImportConfigError("tool_config is required and must be an object")

    tool_type = tool_config.get("type")
    if tool_type not in SUPPORTED_TOOL_TYPES:
        raise ToolImportConfigError(
            f"tool_config.type must be one of {sorted(SUPPORTED_TOOL_TYPES)}"
        )

    if tool_type == "docker_image":
        _validate_docker_tool_config(tool_config)
    elif tool_type == "python_script":
        _validate_python_script_tool_config(tool_config)
    elif tool_type == "k8s_job":
        _validate_k8s_job_tool_config(tool_config)

    _validate_schema_object(tool_config, "input_schema")
    _validate_schema_object(tool_config, "output_schema")

    return normalized_config


def _move_root_schema_to_tool_config(
    root_config: Dict[str, Any],
    tool_config: Dict[str, Any],
    field_name: str,
) -> None:
    """将旧版顶层字段迁移到 tool_config 内部。"""
    if field_name in root_config and field_name not in tool_config:
        tool_config[field_name] = root_config.pop(field_name)
    elif field_name in root_config:
        root_config.pop(field_name)


def _require_non_empty_string(config: Dict[str, Any], field_name: str) -> None:
    """要求字段为非空字符串。"""
    value = config.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise ToolImportConfigError(f"{field_name} is required and must be a non-empty string")


def _validate_docker_tool_config(tool_config: Dict[str, Any]) -> None:
    """校验 docker_image 配置。"""
    image = tool_config.get("image")
    if not isinstance(image, str) or not image.strip():
        raise ToolImportConfigError("tool_config.image is required for docker_image")

    command = tool_config.get("command", [])
    if isinstance(command, str):
        command = shlex.split(command)
        tool_config["command"] = command

    if not isinstance(command, list) or not all(isinstance(item, str) for item in command):
        raise ToolImportConfigError("tool_config.command must be a string array for docker_image")


def _validate_python_script_tool_config(tool_config: Dict[str, Any]) -> None:
    """校验 python_script 配置。"""
    script_path = tool_config.get("script_path")
    script_content = tool_config.get("script_content")
    if not isinstance(script_path, str) and not isinstance(script_content, str):
        raise ToolImportConfigError(
            "tool_config.script_path or tool_config.script_content is required for python_script"
        )


def _validate_k8s_job_tool_config(tool_config: Dict[str, Any]) -> None:
    """Validate an image runtime and approved Resource Profile reference."""
    if not has_immutable_k8s_job_image(tool_config):
        raise ToolImportConfigError(
            "tool_config.runtime.image must use an immutable sha256 digest for k8s_job"
        )

    resource_profile, resources = resolve_k8s_job_resource_profile(tool_config)
    if not resource_profile and not resources:
        raise ToolImportConfigError(
            "tool_config.resource_profile must reference an approved profile for k8s_job"
        )
    if resource_profile:
        from app.tasks.resource_profile import resolve_registered_resource_profile

        try:
            resolve_registered_resource_profile(resource_profile)
        except ValueError as exc:
            raise ToolImportConfigError(str(exc)) from exc
    elif resources is not None:
        unknown_keys = unknown_k8s_job_resource_profile_keys(resources)
        if unknown_keys:
            raise ToolImportConfigError(
                "tool_config.resource_profile contains unsupported keys for k8s_job: "
                + ", ".join(unknown_keys)
            )

    for platform_field in (
        "cluster_alias",
        "namespace",
        "credential_ref",
        "service_account",
        "token",
        "private_key",
        "password",
        "credentials",
    ):
        if platform_field in tool_config:
            raise ToolImportConfigError(
                f"tool_config.{platform_field} is platform-managed for k8s_job"
            )


def _validate_schema_object(tool_config: Dict[str, Any], field_name: str) -> None:
    """校验 JSON Schema 对象。"""
    schema = tool_config.get(field_name)
    if not isinstance(schema, dict):
        raise ToolImportConfigError(f"tool_config.{field_name} is required and must be an object")

    schema_type = schema.get("type")
    if schema_type != "object":
        raise ToolImportConfigError(f"tool_config.{field_name}.type must be 'object'")

    if HAS_JSONSCHEMA:
        try:
            Draft7Validator.check_schema(schema)
        except Exception as exc:  # pragma: no cover - 依赖库错误包装
            raise ToolImportConfigError(
                f"tool_config.{field_name} is not a valid JSON Schema: {exc}"
            ) from exc
