"""Prepare tool runs from parameters, files, and standard Artifact bindings."""

from __future__ import annotations

import copy
import re
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import ValidationException
from app.models.files import File as FileModel
from app.services.artifact_binding_resolver import resolve_artifact_binding
from app.services.run_input_validation import (
    dedupe_ordered,
    input_bindings_requiring_validation,
    require_existing_file_id,
    validate_standard_input_bindings,
)
from app.services.run_input_normalization import normalize_string_mapping
from app.services.run_legacy_projection import (
    existing_input_file_fields,
    project_file_to_legacy_params,
    tool_version_config,
)
from app.services.standard_input_slots import (
    artifact_input_slots_by_name,
    artifact_input_slots_for_run,
    tool_accepts_standard_input_bindings,
)
from app.services.tool_contracts import (
    RESERVED_WORKFLOW_PARAM_NAMESPACE,
    build_tool_contract,
)
from app.services.workflow_run_input_sources import (
    WorkflowInputSources,
    resolve_workflow_input_sources,
)
from app.tool_packages.config_resolver import tool_package_manifest_data
from app.tools.schema_validator import (
    SchemaValidationError,
    ToolSchemaValidator,
    resolve_local_schema_ref,
    schema_accepts_null,
)


RunSurface = Literal["tool_detail", "standalone_node", "workflow_node", "agent_plan"]

# Keys the platform (not the user) injects into task params: workflow routing,
# loop/map state, and legacy executor inputs.  They are not part of any tool's
# user-facing ``parameters_schema`` and must not trip ``additionalProperties``.
# Routing/lineage keys that only the server-side workflow context may set.
# A normal (non-workflow) submission must not persist them (Q-08).
_PLATFORM_INJECTED_PARAM_KEYS = frozenset({
    "workflow_run_id",
    "workflow_node_id",
    "workflow_definition_id",
    "workflow_node_type",
    "workflow_node_attempt",
    "loop_iteration",
    "map_item",
    "map_index",
    "input_files",
    "builtin_inputs",
})


# 保留命名空间的声明在 ``tool_contracts.RESERVED_WORKFLOW_PARAM_NAMESPACE``：
# ``workflow_`` 前缀整体保留，工具契约声明同前缀参数也不会被持久化（Q-08b）。
def is_reserved_workflow_param(name: Any) -> bool:
    """Whether ``name`` lives in the platform-reserved ``workflow_`` namespace.

    ``workflow_`` 前缀是平台保留的参数命名空间（Q-08b）。这些键只由服务端的
    工作流归属上下文写入；客户端提交的同名值在落库前一律剥除，即使工具的
    ``parameters_schema`` 显式声明了它们。工具契约不得占用该前缀。
    """
    return str(name).startswith(RESERVED_WORKFLOW_PARAM_NAMESPACE)


@dataclass(frozen=True)
class RunContext:
    """Context shared by all run surfaces before a task is created."""

    surface: RunSurface
    user_id: str
    project_id: str | None = None
    workflow_run_id: str | None = None
    workflow_definition_id: str | None = None
    workflow_node_id: str | None = None


@dataclass(frozen=True)
class RunPreparationInput:
    """Raw run request values before platform preparation."""

    tool: Any
    tool_version: Any
    context: RunContext
    params: dict[str, Any]
    file_ids: list[str]
    input_bindings: dict[str, str]
    standard_input_uploads: dict[str, str]
    workflow_node: dict[str, Any] | None = None


@dataclass(frozen=True)
class PreparedRun:
    """Prepared task inputs and readiness decisions."""

    ready: bool
    project_id: str | None
    params: dict[str, Any]
    file_ids: list[str]
    input_bindings: dict[str, str]
    standard_input_uploads: dict[str, str]
    binding_decisions: dict[str, dict[str, Any]]
    blocked_reason: str | None = None


async def prepare_run(db: AsyncSession, *, input: RunPreparationInput) -> PreparedRun:
    """Normalize and validate inputs for a tool task without creating the task."""
    params = dict(input.params or {})
    file_ids = list(input.file_ids or [])
    project_id = input.context.project_id
    file_ids = await _include_legacy_input_files(
        db,
        params=params,
        file_ids=file_ids,
        project_id=project_id,
    )
    _validate_parameters_schema(input.tool_version, params)
    input_bindings = normalize_string_mapping(input.input_bindings)
    standard_input_uploads = normalize_string_mapping(input.standard_input_uploads)

    for file_id in dedupe_ordered(file_ids):
        await require_existing_file_id(
            db,
            file_id=file_id,
            project_id=project_id,
        )

    contract = build_tool_contract(input.tool, tool_version=input.tool_version)
    artifact_inputs = artifact_input_slots_for_run(contract, input.workflow_node)
    artifact_inputs_by_name = artifact_input_slots_by_name(artifact_inputs)
    accepts_standard_bindings = tool_accepts_standard_input_bindings(
        tool_version_config(input.tool_version)
    )
    input_bindings_to_validate = input_bindings_requiring_validation(
        input_bindings,
        artifact_inputs_by_name,
        accepts_standard_bindings=accepts_standard_bindings,
        surface=input.context.surface,
    )
    await validate_standard_input_bindings(
        db,
        project_id=project_id,
        input_bindings=input_bindings_to_validate,
    )
    binding_decisions: dict[str, dict[str, Any]] = {}
    ready = True
    blocked_reason: str | None = None
    legacy_projection_fields = existing_input_file_fields(params)

    for slot_name, version_id in input_bindings.items():
        slot = artifact_inputs_by_name.get(slot_name)
        if not slot or accepts_standard_bindings:
            continue

        decision = await resolve_artifact_binding(
            db,
            input_slot=slot,
            candidate_artifact_version_id=version_id,
        )
        decision_dict = asdict(decision)
        binding_decisions[slot_name] = decision_dict
        if decision.status != "ready":
            ready = False
            blocked_reason = blocked_reason or decision.reason or decision.status
            continue
        if not decision.selected_file_id or accepts_standard_bindings:
            continue

        await require_existing_file_id(
            db,
            file_id=decision.selected_file_id,
            project_id=project_id,
        )
        file_ids.append(decision.selected_file_id)
        await project_file_to_legacy_params(
            db,
            tool_version=input.tool_version,
            input_slot=slot,
            file_id=decision.selected_file_id,
            params=params,
            used_fields=legacy_projection_fields,
        )

    if ready:
        for slot_name, file_id in standard_input_uploads.items():
            slot = artifact_inputs_by_name.get(slot_name)
            if not slot:
                continue
            await require_existing_file_id(db, file_id=file_id, project_id=project_id)
            file_ids.append(file_id)
            if not accepts_standard_bindings:
                await project_file_to_legacy_params(
                    db,
                    tool_version=input.tool_version,
                    input_slot=slot,
                    file_id=file_id,
                    params=params,
                    used_fields=legacy_projection_fields,
                )
    task_input_bindings = dict(input_bindings) if accepts_standard_bindings else {}

    return PreparedRun(
        ready=ready,
        project_id=project_id,
        params=params,
        file_ids=dedupe_ordered(file_ids) if ready else [],
        input_bindings=task_input_bindings,
        standard_input_uploads=standard_input_uploads,
        binding_decisions=binding_decisions,
        blocked_reason=blocked_reason,
    )


def _parameters_schema(tool_version: Any) -> dict[str, Any] | None:
    """Return the run-time parameter schema for the exact tool version, if any.

    The version config is authoritative whenever it carries a schema—including
    an intentionally strict empty one (``{properties: {}, additionalProperties:
    false}``).  The tool-package manifest is only a fallback for legacy versions
    that never copied the schema into ``config``.
    """
    if tool_version is None:
        return None
    config = tool_version_config(tool_version)
    schema = config.get("parameters_schema")
    if isinstance(schema, dict):
        return schema
    manifest = tool_package_manifest_data(config) or {}
    manifest_schema = manifest.get("parameters_schema")
    return manifest_schema if isinstance(manifest_schema, dict) else None


def parameters_schema_for_version(tool_version: Any) -> dict[str, Any] | None:
    """Public accessor for the schema a task created with this version validates against."""
    return _parameters_schema(tool_version)


def _schema_declares_parameter(
    schema: Any,
    key: str,
    *,
    root: dict[str, Any] | None = None,
    visited: set[str] | None = None,
) -> bool:
    """Return whether a schema declares ``key`` anywhere it constrains instances.

    Platform-injected keys must only be exempt from validation when the tool
    contract does not mention them.  A schema may declare a colliding name
    through ``$ref``, ``allOf``/``anyOf``/``oneOf`` branches, or
    ``patternProperties``; missing those forms silently strips a value the
    contract requires.
    """
    if not isinstance(schema, dict):
        return False
    if root is None:
        root = schema
    if visited is None:
        visited = set()
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#") and ref != "#" and ref not in visited:
        visited.add(ref)
        try:
            target = resolve_local_schema_ref(root, ref)
        except (KeyError, ValueError, IndexError):
            target = None
        if isinstance(target, dict) and _schema_declares_parameter(
            target,
            key,
            root=root,
            visited=visited,
        ):
            return True
    properties = schema.get("properties")
    if isinstance(properties, dict) and key in properties:
        return True
    pattern_properties = schema.get("patternProperties")
    if isinstance(pattern_properties, dict):
        for pattern in pattern_properties:
            try:
                if re.search(str(pattern), key):
                    return True
            except re.error:
                continue
    for combinator in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(combinator)
        if isinstance(branches, list) and any(
            _schema_declares_parameter(branch, key, root=root, visited=visited)
            for branch in branches
            if isinstance(branch, dict)
        ):
            return True
    return False


def schema_declares_parameter(schema: Any, key: str) -> bool:
    """Public accessor for surfaces deciding whether a key belongs to the contract."""
    return _schema_declares_parameter(schema, key)


def _schema_allows_null(schema: Any, *, root: dict[str, Any] | None = None) -> bool:
    """Return whether ``null`` is a valid instance for this schema.

    Delegated to the same offline Draft-07 validator used to enforce the
    contract, so ``$ref`` targets, ``oneOf`` exclusivity, and ``allOf``
    intersections are evaluated exactly instead of approximated.  ``root`` is
    required for field schemas that reference the document's ``definitions``.
    """
    return schema_accepts_null(schema, root=root)


def _unconditionally_required_names(
    schema: Any,
    *,
    root: dict[str, Any] | None = None,
    visited: set[str] | None = None,
) -> set[str]:
    """Collect ``required`` names that apply to every valid instance.

    ``allOf`` combines schemas with AND, so a ``required`` declared in any
    branch (or behind a local ``$ref``) is unconditional.  ``anyOf``/``oneOf``
    requirements are conditional and deliberately ignored: treating them as
    unconditional would reject valid instances.
    """
    if not isinstance(schema, dict):
        return set()
    if root is None:
        root = schema
    if visited is None:
        visited = set()
    names: set[str] = set()
    required = schema.get("required")
    if isinstance(required, list):
        names.update(str(name) for name in required)
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#") and ref != "#" and ref not in visited:
        visited.add(ref)
        try:
            target = resolve_local_schema_ref(root, ref)
        except (KeyError, ValueError, IndexError):
            target = None
        if isinstance(target, dict):
            names.update(
                _unconditionally_required_names(target, root=root, visited=visited)
            )
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for branch in all_of:
            names.update(
                _unconditionally_required_names(branch, root=root, visited=visited)
            )
    return names


def _platform_parameter_keys(
    schema: dict[str, Any],
    params: dict[str, Any],
) -> set[str]:
    """Return platform-injected keys that are not part of this tool's contract.

    A schema that explicitly declares a key owns it: the user value must be
    validated like any other parameter, even if its name collides with a
    platform-injected routing/loop/map key.
    """
    return {
        key
        for key in params
        if key in _PLATFORM_INJECTED_PARAM_KEYS
        and not _schema_declares_parameter(schema, key)
    }


def _normalized_parameters(schema: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """Build the instance validated against ``schema``.

    - Platform-injected routing/loop/map keys are never user parameters unless
      the schema declares them.
    - ``null`` is dropped only for top-level optional properties whose schema
      does not accept null: optional form fields submit null when cleared, but
      a required null must still fail, a null the schema explicitly allows
      (``type: [..., "null"]``) must be preserved, and an unknown null key must
      still trip ``additionalProperties``.  Nested object values are validated
      as-is.
    - Declared defaults are applied for absent keys, matching the UI form and
      allowing schemas that mark a defaulted field as required.  A ``null``
      default is only materialized when the field schema accepts null;
      otherwise it would validate the same absent value twice.
    """
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    required_names = _unconditionally_required_names(schema)
    platform_keys = _platform_parameter_keys(schema, params)
    instance: dict[str, Any] = {}
    for key, value in params.items():
        if key in platform_keys:
            continue
        field_schema = properties.get(key)
        if (
            value is None
            and key in properties
            and key not in required_names
            and not _schema_allows_null(field_schema, root=schema)
        ):
            continue
        instance[key] = value
    for key, field_schema in properties.items():
        if key in instance or not isinstance(field_schema, dict):
            continue
        if "default" not in field_schema:
            continue
        default = field_schema["default"]
        if default is None and not _schema_allows_null(field_schema, root=schema):
            continue
        instance[key] = copy.deepcopy(default)
    return instance


def _validate_parameters_schema(tool_version: Any, params: dict[str, Any]) -> None:
    """Enforce ``parameters_schema`` so API creation and the UI share one limit set."""
    schema = _parameters_schema(tool_version)
    if schema is None:
        return
    instance = _normalized_parameters(schema, params)
    try:
        ToolSchemaValidator.validate_input_params(instance, schema, raise_exception=True)
    except SchemaValidationError as exc:
        # Keep both keys even when the failing schema node is the root: callers
        # rely on a stable shape, not on which fields happened to be present.
        detail = {"field": exc.field, "schema_path": exc.schema_path}
        raise ValidationException(
            f"参数校验失败：{exc.field or 'params'} {exc.message}",
            detail=detail,
        ) from exc
    # Persist exactly the instance that was validated: defaults are applied,
    # and optional-null values the schema accepted as absent are removed
    # instead of reaching the runner as explicit ``null``.
    platform_params = {
        key: params[key] for key in _platform_parameter_keys(schema, params)
    }
    params.clear()
    params.update(platform_params)
    params.update(instance)


def strip_client_workflow_attribution_params(
    params: dict[str, Any],
) -> dict[str, Any]:
    """Drop server-only workflow routing keys from a non-workflow task.

    Workflow attribution must come from the server-side
    :class:`~app.common.task_context.WorkflowTaskContext`, never from request
    params.  If a normal submission keeps ``workflow_run_id`` in
    ``TaskInput.params``, the scheduler's legacy recovery path could later
    "claim" that task into somebody else's run, so remove the keys before they
    are persisted.

    Q-08b：不再豁免工具 schema 声明的同名字段。历史认领侧只接受服务端上下
    文写入的规范键名，若这里因为 schema 碰撞而放过同名值，客户端仍能伪造
    一条可被认领的 params。``workflow_`` 前缀整体属于保留命名空间，工具契约
    不能占用；同前缀的任何键都在这里剥除。
    """
    return {
        key: value
        for key, value in params.items()
        if not is_reserved_workflow_param(key)
    }


def validate_parameters_schema(tool_version: Any, params: dict[str, Any]) -> None:
    """Validate and normalize ``params`` in place against ``tool_version``'s schema.

    Workflow map/loop schedulers assemble per-item parameters after the shared
    preparation pass; they must re-validate those exact parameters (not only the
    placeholder used for the shared pass) before scheduling any sub-task.
    """
    _validate_parameters_schema(tool_version, params)


async def _include_legacy_input_files(
    db: AsyncSession,
    *,
    params: dict[str, Any],
    file_ids: list[str],
    project_id: str | None,
) -> list[str]:
    """Resolve legacy input_files file IDs into the task's staged file list."""
    input_files = params.get("input_files")
    if not isinstance(input_files, dict):
        return file_ids

    referenced_ids = [
        str(value)
        for value in input_files.values()
        if value and _looks_like_file_id(value)
    ]
    if not referenced_ids:
        return file_ids

    query = select(FileModel.id, FileModel.filename).where(
        FileModel.id.in_(referenced_ids)
    )
    if project_id:
        query = query.where(
            (FileModel.project_id == project_id) | (FileModel.project_id.is_(None))
        )
    result = await db.execute(query)
    file_records = {
        str(file_id): str(filename)
        for file_id, filename in result.all()
    }
    params["input_files"] = {
        field: (
            f"input/{file_records[str(value)]}"
            if str(value) in file_records
            else value
        )
        for field, value in input_files.items()
    }
    return dedupe_ordered(
        [*file_ids, *[file_id for file_id in referenced_ids if file_id in file_records]]
    )


def _looks_like_file_id(value: Any) -> bool:
    """Avoid treating legacy relative paths and ordinary values as file IDs."""
    candidate = str(value).strip()
    return "/" not in candidate and "\\" not in candidate


async def prepare_workflow_node_run(
    db: AsyncSession,
    *,
    run: Any,
    node_id: str,
    node: dict[str, Any],
    node_states: dict[str, Any],
    tool: Any,
    current_user: Any,
    params: dict[str, Any],
    tool_version: Any | None = None,
) -> PreparedRun | None:
    """Prepare a workflow tool invocation, returning None while upstream is pending.

    ``tool_version`` must be the version resolved for this run snapshot.  Falling
    back to ``tool.current_version`` here would validate an old run's params
    against a newer contract than the task is actually scheduled with.
    """
    resolved_tool_version = tool_version or getattr(tool, "current_version", None)
    sources = await resolve_workflow_input_sources(
        db,
        run=run,
        node=node,
        node_states=node_states,
    )
    if sources is None:
        return None
    if sources.binding_decisions:
        return PreparedRun(
            ready=False,
            project_id=getattr(run, "project_id", None),
            params=dict(params),
            file_ids=[],
            input_bindings={},
            standard_input_uploads={},
            binding_decisions=sources.binding_decisions,
            blocked_reason=_first_blocking_binding_reason(sources.binding_decisions),
        )

    preparation_input = RunPreparationInput(
        tool=tool,
        tool_version=resolved_tool_version,
        context=RunContext(
            surface="workflow_node",
            user_id=str(getattr(current_user, "id", "")),
            project_id=getattr(run, "project_id", None),
            workflow_run_id=str(getattr(run, "id", "")),
            workflow_definition_id=str(getattr(run, "workflow_definition_id", "")),
            workflow_node_id=str(node_id),
        ),
        params=dict(params),
        file_ids=sources.file_ids,
        input_bindings=sources.input_bindings,
        standard_input_uploads=sources.standard_input_uploads,
        workflow_node=node,
    )
    prepared = await prepare_run(db, input=preparation_input)
    if _can_fallback_to_workflow_files(prepared, sources):
        fallback_input_bindings = {
            slot_name: version_id
            for slot_name, version_id in preparation_input.input_bindings.items()
            if slot_name not in sources.legacy_file_bindings
        }
        fallback = await prepare_run(
            db,
            input=replace(
                preparation_input,
                input_bindings=fallback_input_bindings,
            ),
        )
        if fallback.ready:
            prepared = fallback
    if not prepared.ready:
        return prepared

    next_params = dict(prepared.params)
    if tool_version_config(resolved_tool_version).get("type") == "builtin":
        for standard_type, file_id in sources.semantic_file_bindings.items():
            await project_file_to_legacy_params(
                db,
                tool_version=resolved_tool_version,
                input_slot={"name": standard_type, "type": standard_type},
                file_id=file_id,
                params=next_params,
            )
    if not prepared.input_bindings:
        for slot_name, file_id in sources.legacy_file_bindings.items():
            slot = sources.artifact_slots.get(slot_name) or {"name": slot_name}
            await project_file_to_legacy_params(
                db,
                tool_version=resolved_tool_version,
                input_slot=slot,
                file_id=file_id,
                params=next_params,
            )

    return replace(prepared, params=next_params)


def _first_blocking_binding_reason(decisions: dict[str, dict[str, Any]]) -> str | None:
    for decision in decisions.values():
        if not isinstance(decision, dict) or decision.get("status") == "ready":
            continue
        return str(
            decision.get("reason")
            or decision.get("status")
            or "Artifact binding blocked"
        )
    return None


def _can_fallback_to_workflow_files(
    prepared: PreparedRun,
    sources: WorkflowInputSources,
) -> bool:
    if prepared.ready or not sources.legacy_file_bindings:
        return False

    fallbackable_slots = 0
    for slot_name, decision in prepared.binding_decisions.items():
        if not isinstance(decision, dict) or decision.get("status") == "ready":
            continue
        if slot_name not in sources.legacy_file_bindings:
            return False
        reason = str(decision.get("reason") or "")
        if (
            decision.get("status") != "invalid"
            or not reason.startswith("ArtifactVersion ")
            or not reason.endswith(" was not found.")
        ):
            return False
        fallbackable_slots += 1

    return fallbackable_slots > 0
