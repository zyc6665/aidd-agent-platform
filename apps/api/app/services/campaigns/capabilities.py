"""统一能力发现与只读预演编译（DEV06）。

现有仓库存在两套「能力目录」视图：

* ``app.agent.context.build_tool_catalog`` —— 供模型上下文/旧工作台使用，
  只按工具状态与版本可用性列出真实工具，不带能力签名，也不包含内置虚拟能力；
* ``app.tools.capability_registry.load_available_tool_capabilities`` —— 供工具循环
  与提案校验使用，额外解析 DB 能力行 / ``agent_capability`` 配置 / Tool Package v2
  manifest / 静态注册表，并附带静态内置虚拟能力。

本模块把两者收敛成**同一投影**（:func:`discover_capabilities`）：

* 真实工具可执行判定与 ``capability_registry._tool_is_agent_available`` 完全一致：
  ``status == "published"``、``is_public is True``、``current_version`` 存在且
  ``is_active is True``、``deprecated is not True``；
* 停用 / 草稿 / 非公开 / 失活版本 / 废弃版本的工具**绝不进入**可执行集；
* 虚拟（内置）能力来自 ``AIDD_TOOL_CAPABILITIES`` 中 ``virtual=True`` 的条目，始终
  可发现；在统一模型中标 ``virtual=True``、``execution_type="virtual"``；
* 契约 ``GET /campaigns/{c}/capabilities`` 的条目只有 ``id``/``version`` 两个字段：
  虚拟能力保持 ``id=<builtin_slug>``、``version="virtual"`` 明确标识；真实工具使用
  ``id=<tool_slug>``、``version=<current_version.version>``。当真实工具当前版本恰好为保留字
  ``virtual``（或以 ``real:`` 开头）时，契约版本包装为 ``real:<version>``（例如
  ``real:virtual``），保证同名真实工具与虚拟能力的 ``(id, version)`` 不会冲突且仍能按
  前缀区分真实/虚拟；
* 真实工具与虚拟能力按 ``(id, version, virtual, execution_type)`` 去重（真实工具不吞掉同名虚拟
  能力，虚拟能力始终保留并标 ``version="virtual"``），输出按
  ``(id, version, execution_type, virtual)`` 稳定排序；
* 解析前先严格校验声明结构（manifest / artifacts / inputs / outputs / 版本）：
  缺省可选字段合法，畸形或缺少必需字段的工具被隔离并计入 ``invalid``，绝不进入可执行集；
  config 中顶层与嵌套（``tool_package.manifest`` 等）出现的所有 manifest 声明逐一经
  Pydantic 校验/规范化，任一畸形、缺少必需可投影槽位（``artifacts.inputs`` /
  ``artifacts.outputs``）或声明非 agent 暴露即整体隔离/排除，不得被另一份合法声明
  掩盖；暴露与槽位判断只使用 Pydantic 规范化后的同一模型值，不回读原始 config；
  任一 manifest 声明 ``exposure.agent=false``（含可被规范化为 ``False`` 的取值，如
  ``"false"`` / ``0``）时按非 agent 暴露排除并单独诊断，不回退到
  ``agent_capability`` / DB 行 / 静态登记；
* 单个工具的畸形 config / manifest 只影响该工具（跳过并记入诊断 ``invalid``），
  不拖垮整份能力目录或只读预演；日志只记录工具标识（slug/id）与脱敏异常类型，不记录
  Pydantic 原始字段值、payload、密钥、命令、镜像地址或内部配置；
* ``cursor`` / ``limit`` 在 strip 之前先限制原始字符串长度（≤32 位，含任何前后空白），
  再做转换与越界检查，非法统一 422。

只读预演（:func:`compile_preview`）复用同一可执行集，不创建/修改任何业务记录，
也不派发作业。
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.common.exceptions import ValidationException
from app.models.campaigns import Campaign, CampaignRevision
from app.models.tools import Tool, ToolStatus
from app.services.campaigns.compiler import (
    BLOCKER_MISSING_CAPABILITY,
    compute_plan_digest,
)
from app.services.campaigns.policy import canonical_json
from app.tools.capabilities import AIDD_TOOL_CAPABILITIES, ToolCapability
from app.tools.capability_registry import (
    capability_from_config,
    capability_from_tool_package_config,
)
from app.tool_packages.schemas import (
    ToolPackageManifest,
    is_tool_package_api_version,
)

#: 虚拟（内置）能力在契约 ``version`` 字段上的固定标识。
VIRTUAL_CAPABILITY_VERSION = "virtual"
#: 真实工具契约版本与保留字冲突时的包装前缀（保持虚拟标识唯一且可区分）。
REAL_TOOL_VERSION_PREFIX = "real:"
#: 虚拟能力的统一执行类型。
EXECUTION_TYPE_VIRTUAL = "virtual"
#: 真实工具缺少明确执行类型时的兜底值。
EXECUTION_TYPE_TOOL = "tool"

#: ``list_capabilities`` 默认单页条数与硬上限（超过上限按上限截断）。
DEFAULT_CAPABILITY_PAGE_SIZE = 50
MAX_CAPABILITY_PAGE_SIZE = 100

_OFFSET_PATTERN = re.compile(r"^[0-9]+$")
_SLUG_LIMIT = 32
#: 数字参数允许的最大有效位数；超过视为非法输入（422），避免 ``int()`` 超长转换抛错。
_MAX_NUMERIC_DIGITS = 18
#: 数字参数原始字符串长度上限（strip / 去前导零 / int 转换之前）。
_MAX_NUMERIC_RAW_LENGTH = 32
#: 数值上界（开区间）：字符串按有效位数拦截，直接传入的 int 也按同一上界校验。
_MAX_NUMERIC_VALUE = 10**_MAX_NUMERIC_DIGITS

logger = logging.getLogger(__name__)

#: 单个真实工具能力解析结果分类（用于区分畸形隔离与声明非 agent 暴露）。
_RESOLUTION_RESOLVED = "resolved"
_RESOLUTION_INVALID = "invalid"
_RESOLUTION_NON_AGENT_EXPOSED = "non_agent_exposed"
_RESOLUTION_ABSENT = "absent"


@dataclass(frozen=True)
class CapabilityEntry:
    """统一能力投影条目。

    属性：
        id: 真实工具为 slug，虚拟能力为内置能力 slug。
        version: 真实工具为契约展示版本（保留字冲突时包装 ``real:`` 前缀），虚拟能力固定 ``virtual``。
        virtual: 是否为内置虚拟能力（执行由平台内置逻辑承载，无工具版本行）。
        execution_type: 真实工具取版本 config 的 ``type``（缺省 ``tool``），虚拟能力为 ``virtual``。
        capability: 能力语义名（真实工具取解析结果，虚拟能力取静态登记值）。
        name: 展示名，仅内部最小上下文使用，不进入契约两字段条目。
        stage: 能力阶段，仅内部使用。
        inputs: 紧凑输入槽位摘要（semantic_type / field / required）。
        outputs: 紧凑输出槽位摘要（semantic_type / source / required）。
        signature: 稳定签名摘要（sha256），用于锁定工具签名。
    """

    id: str
    version: str
    virtual: bool
    execution_type: str
    capability: str
    name: str
    stage: str
    inputs: tuple[dict[str, Any], ...]
    outputs: tuple[dict[str, Any], ...]
    signature: str
    #: 内部诊断用完整槽位（含 accepted_extensions / path / match），不进入契约与最小上下文。
    detailed_inputs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    detailed_outputs: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_api_item(self) -> dict[str, str]:
        """契约条目：只含 ``id`` / ``version`` 两字段。"""
        return {"id": self.id, "version": self.version}

    def to_context_dict(self) -> dict[str, Any]:
        """最小上下文条目：紧凑字段，不含展示配置或密钥。"""
        return {
            "id": self.id,
            "version": self.version,
            "virtual": self.virtual,
            "execution_type": self.execution_type,
            "capability": self.capability,
            "inputs": [dict(item) for item in self.inputs],
            "outputs": [dict(item) for item in self.outputs],
        }


@dataclass(frozen=True)
class PreviewResult:
    """只读预演结果（字段与契约 PreviewResponse 一致）。"""

    plan_ref: str
    plan_digest: str
    scope_ref: str
    cost_bound: int
    blockers: tuple[str, ...]
    inputs: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_ref": self.plan_ref,
            "plan_digest": self.plan_digest,
            "scope_ref": self.scope_ref,
            "cost_bound": int(self.cost_bound),
            "blockers": list(self.blockers),
            "inputs": list(self.inputs),
        }


# ---------------------------------------------------------------------------
# 可用性判定与投影构建
# ---------------------------------------------------------------------------


def _tool_is_available(tool: Tool) -> bool:
    """真实工具可执行判定（与 capability_registry 的可用性过滤一致）。"""
    version = tool.current_version
    return (
        tool.status == ToolStatus.PUBLISHED.value
        and tool.is_public is True
        and version is not None
        and version.is_active is True
        and version.deprecated is not True
    )


def _execution_type(config: Any) -> str:
    """从工具版本 config 提取安全的执行类型字符串（不回显内部配置）。"""
    if not isinstance(config, dict):
        return EXECUTION_TYPE_TOOL
    raw = config.get("type")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()[:_SLUG_LIMIT]
    return EXECUTION_TYPE_TOOL


def _safe_exception_type(exc: BaseException) -> str:
    """脱敏异常类型名（不携带 Pydantic 原始字段值或异常消息）。"""
    return type(exc).__name__


def _log_isolated_failure(
    kind: str, identifier: str, exc: BaseException | None = None
) -> None:
    """统一安全日志：只记录工具标识（slug/id）与脱敏异常类型。

    不使用 ``exc_info``，也不记录异常消息——Pydantic 的 ``ValidationError`` 文本会带
    ``input_value`` 原始字段值，可能泄露输入或内部配置。
    """
    if exc is None:
        logger.warning("%s 声明畸形，已隔离：tool=%s", kind, identifier)
        return
    logger.warning(
        "%s 解析失败，已隔离：tool=%s error_type=%s",
        kind,
        identifier,
        _safe_exception_type(exc),
    )


def _contract_real_version(raw_version: Any) -> str:
    """真实工具在契约 ``version`` 上的展示值。

    虚拟能力固定占用 ``version="virtual"``；真实工具若恰好使用该保留值（或以 ``real:``
    开头）则统一包装为 ``real:<version>``，确保同名真实工具与虚拟能力的 ``(id, version)``
    可区分且不发生冲突。普通语义化版本（如 ``1.0.0``）保持原值不变。
    """
    version = str(raw_version or "").strip()
    if not version:
        return ""
    if version == VIRTUAL_CAPABILITY_VERSION or version.startswith(
        REAL_TOOL_VERSION_PREFIX
    ):
        return f"{REAL_TOOL_VERSION_PREFIX}{version}"
    return version


def _has_non_empty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _slot_list_malformed(raw: Any, *, output: bool) -> bool:
    """严格校验 inputs / outputs 声明结构（缺省可选字段合法，类型/必需字段错误为畸形）。"""
    if not isinstance(raw, list) or not raw:
        return True
    for item in raw:
        if not isinstance(item, dict):
            return True
        if not _has_non_empty_text(item.get("semantic_type")):
            return True
        field_value = item.get("field")
        if field_value is not None and not isinstance(field_value, str):
            return True
        if "required" in item and not isinstance(item.get("required"), bool):
            return True
        if not output:
            accepted = item.get("accepted_extensions")
            if accepted is not None:
                if isinstance(accepted, str):
                    pass
                elif isinstance(accepted, (list, tuple)):
                    if any(not isinstance(ext, str) for ext in accepted):
                        return True
                else:
                    return True
            continue
        source = item.get("source")
        if source is not None and not isinstance(source, str):
            return True
        path = item.get("path")
        if path is not None and not isinstance(path, str):
            return True
        match = item.get("match")
        if match is None:
            continue
        if not isinstance(match, dict):
            return True
        for key in ("extension", "content_type"):
            value = match.get(key)
            if value is not None and not isinstance(value, str):
                return True
        names = match.get("filename_contains_any")
        if names is not None:
            if isinstance(names, str):
                pass
            elif isinstance(names, (list, tuple)):
                if any(not isinstance(name, str) for name in names):
                    return True
            else:
                return True
    return False


def _agent_capability_malformed(raw: Any) -> bool:
    """严格校验 ``agent_capability`` 声明；未启用（enabled 非 True）视为合法缺省。"""
    if not isinstance(raw, dict):
        return True
    if "enabled" in raw and not isinstance(raw.get("enabled"), bool):
        return True
    if raw.get("enabled") is not True:
        return False
    if _slot_list_malformed(raw.get("inputs"), output=False):
        return True
    if _slot_list_malformed(raw.get("outputs"), output=True):
        return True
    for key in ("capability", "stage"):
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            return True
    defaults = raw.get("defaults")
    if defaults is not None and not isinstance(defaults, dict):
        return True
    return False


def _manifest_declarations(
    config: dict[str, Any],
) -> tuple[tuple[dict[str, Any], ...], bool]:
    """收集 config 中所有 manifest 声明（顶层 ``tool_package_manifest`` 与嵌套
    ``tool_package.manifest``）。

    返回 ``(declarations, shell_malformed)``：外壳结构畸形（非 dict、声明了
    ``tool_package`` 却缺失 manifest 等）时 ``shell_malformed=True``，且已收集的
    合法 dict 声明仍需逐一校验，避免另一份合法声明掩盖畸形声明。
    """
    declarations: list[dict[str, Any]] = []
    shell_malformed = False
    if "tool_package_manifest" in config:
        top_manifest = config.get("tool_package_manifest")
        if isinstance(top_manifest, dict):
            declarations.append(top_manifest)
        else:
            shell_malformed = True
    if "tool_package" in config:
        tool_package = config.get("tool_package")
        if not isinstance(tool_package, dict):
            shell_malformed = True
        else:
            nested_manifest = tool_package.get("manifest")
            if isinstance(nested_manifest, dict):
                declarations.append(nested_manifest)
            else:
                shell_malformed = True
    return tuple(declarations), shell_malformed


def _validate_manifest_model(manifest: dict[str, Any]) -> ToolPackageManifest | None:
    """对单个 manifest 声明做 Pydantic 严格校验并返回规范化模型。

    校验失败返回 ``None``；不使用异常消息或 Pydantic 原始字段值，避免敏感配置
    泄漏到日志。后续所有暴露/槽位判断都只读取该规范化模型，不回读原始 config。
    """
    if not is_tool_package_api_version(manifest.get("api_version")):
        return None
    try:
        return ToolPackageManifest.model_validate(manifest)
    except Exception:  # noqa: BLE001 - 畸形 manifest 只做隔离判定
        return None


def _manifest_slots_malformed(model: ToolPackageManifest) -> bool:
    """规范化模型是否缺少必需的可投影槽位（artifacts.inputs / outputs 为空）。"""
    artifacts = model.artifacts
    return not artifacts.inputs or not artifacts.outputs


def _manifest_agent_exposed(model: ToolPackageManifest) -> bool:
    """已通过校验的 manifest 模型是否声明对智能体暴露（缺省 exposure 视为启用）。

    读取 Pydantic 规范化后的 ``exposure.agent``，确保 ``"false"`` / ``0`` 等取值与
    schema 语义一致。
    """
    return model.exposure.agent is True


def _db_row_declarations_malformed(row: Any) -> bool:
    """严格校验 DB ``tool_capabilities`` 行的 inputs / outputs / defaults 声明。"""
    if _slot_list_malformed(row.inputs, output=False):
        return True
    if _slot_list_malformed(row.outputs, output=True):
        return True
    defaults = row.defaults
    if defaults is not None and not isinstance(defaults, dict):
        return True
    return False


async def _load_db_capabilities_isolated(
    db: AsyncSession,
) -> tuple[dict[str, ToolCapability], set[str]]:
    """逐行读取 DB 能力行；畸形的 ``tool_capabilities`` 行只影响对应工具。"""
    from app.models.tool_capabilities import ToolCapability as ToolCapabilityModel
    from app.tools.capability_registry import _db_row_to_capability

    rows = await db.execute(
        select(ToolCapabilityModel).where(
            ToolCapabilityModel.is_enabled.is_(True),
            ToolCapabilityModel.is_builtin.is_(False),
        )
    )
    db_caps: dict[str, ToolCapability] = {}
    invalid_tool_ids: set[str] = set()
    for row in rows.scalars().all():
        identifier = str(row.tool_id or "unknown")
        # 空 inputs/outputs 等缺必需声明同样按畸形归类并进入 invalid 诊断，不静默跳过。
        if _db_row_declarations_malformed(row):
            _log_isolated_failure("工具能力行", identifier)
            if row.tool_id:
                invalid_tool_ids.add(str(row.tool_id))
            continue
        try:
            capability = _db_row_to_capability(row)
        except Exception as exc:  # noqa: BLE001 - 单行畸形数据隔离
            _log_isolated_failure("工具能力行", identifier, exc)
            if row.tool_id:
                invalid_tool_ids.add(str(row.tool_id))
            continue
        if row.tool_id:
            db_caps[str(row.tool_id)] = capability
    return db_caps, invalid_tool_ids


def _resolve_capability(
    tool: Tool,
    db_caps: dict[str, ToolCapability],
    invalid_db_tool_ids: set[str] | None = None,
) -> tuple[ToolCapability | None, str]:
    """按 registry 同序解析真实工具能力：package → DB → config → 静态登记。

    返回 ``(capability, status)``，其中 ``status`` 为 ``resolved`` / ``invalid`` /
    ``non_agent_exposed`` / ``absent``。解析前先严格校验声明结构（config 中全部顶层与
    嵌套 manifest、artifacts / inputs / outputs / 版本 / exposure，以及
    ``agent_capability``）；任一畸形都只让该工具不可解析/不可执行（``invalid``，跳过并
    计入诊断），绝不拖垮整份能力目录。任一合法 manifest 声明 ``exposure.agent=false``
    时按声明非 agent 暴露排除（``non_agent_exposed``），不回退到 DB 行 /
    ``agent_capability`` / 静态登记。
    """
    identifier = str(tool.slug or tool.id)
    if invalid_db_tool_ids and tool.id in invalid_db_tool_ids:
        return None, _RESOLUTION_INVALID
    version = tool.current_version
    raw_config = version.config if version is not None else {}
    if raw_config is None:
        raw_config = {}
    if not isinstance(raw_config, dict):
        _log_isolated_failure("工具 config", identifier)
        return None, _RESOLUTION_INVALID
    config = raw_config
    declarations, manifest_shell_malformed = _manifest_declarations(config)
    if manifest_shell_malformed:
        _log_isolated_failure("Tool Package manifest", identifier)
        return None, _RESOLUTION_INVALID
    validated_manifests: list[ToolPackageManifest] = []
    for manifest in declarations:
        model = _validate_manifest_model(manifest)
        # 逐份 manifest 都要求 schema 合法且具备必需可投影槽位；任一失败即整体隔离，
        # 不允许另一份合法声明掩盖。
        if model is None or _manifest_slots_malformed(model):
            _log_isolated_failure("Tool Package manifest", identifier)
            return None, _RESOLUTION_INVALID
        validated_manifests.append(model)
    raw_agent_capability = config.get("agent_capability")
    if raw_agent_capability is not None and _agent_capability_malformed(
        raw_agent_capability
    ):
        _log_isolated_failure("agent_capability 配置", identifier)
        return None, _RESOLUTION_INVALID
    if any(not _manifest_agent_exposed(model) for model in validated_manifests):
        # 任一规范化 manifest 声明非 agent 暴露：按声明排除，不得回退到
        # agent_capability / DB 能力行 / 静态登记继续作为可执行能力。
        logger.info("Tool Package 声明非 agent 暴露，已排除：tool=%s", identifier)
        return None, _RESOLUTION_NON_AGENT_EXPOSED
    try:
        package_capability = capability_from_tool_package_config(tool.slug, config)
    except Exception as exc:  # noqa: BLE001 - 畸形 manifest 只隔离当前工具
        _log_isolated_failure("Tool Package manifest", identifier, exc)
        return None, _RESOLUTION_INVALID
    if package_capability is not None:
        return package_capability, _RESOLUTION_RESOLVED
    if declarations:
        # 所有规范化 manifest 均对 agent 暴露且具备必需槽位，但未能投影能力：
        # 按畸形隔离，不得回退到 agent_capability / DB 行 / 静态登记。
        _log_isolated_failure("Tool Package manifest", identifier)
        return None, _RESOLUTION_INVALID
    db_capability = db_caps.get(tool.id)
    if db_capability is not None:
        return db_capability, _RESOLUTION_RESOLVED
    try:
        config_capability = capability_from_config(tool.slug, config)
    except Exception as exc:  # noqa: BLE001 - 畸形 agent_capability 只隔离当前工具
        _log_isolated_failure("agent_capability 配置", identifier, exc)
        return None, _RESOLUTION_INVALID
    if config_capability is not None:
        return config_capability, _RESOLUTION_RESOLVED
    static_capability = AIDD_TOOL_CAPABILITIES.get(tool.slug)
    if static_capability is not None and not static_capability.virtual:
        return static_capability, _RESOLUTION_RESOLVED
    return None, _RESOLUTION_ABSENT


def _slot_summaries(
    capability: ToolCapability,
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    inputs = tuple(
        {
            "semantic_type": str(item.semantic_type),
            "field": str(item.field),
            "required": bool(item.required),
        }
        for item in capability.inputs
    )
    outputs = tuple(
        {
            "semantic_type": str(item.semantic_type),
            "source": str(item.source),
            "required": bool(item.required),
        }
        for item in capability.outputs
    )
    return inputs, outputs


def _slot_details(
    capability: ToolCapability,
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    """完整槽位投影（供目录对照检测 accepted_extensions / path / match 等执行属性变化）。"""
    inputs = tuple(
        {
            "semantic_type": str(item.semantic_type),
            "field": str(item.field),
            "required": bool(item.required),
            "accepted_extensions": [str(ext) for ext in item.accepted_extensions],
        }
        for item in capability.inputs
    )
    outputs = tuple(
        {
            "semantic_type": str(item.semantic_type),
            "source": str(item.source),
            "required": bool(item.required),
            "path": item.path,
            "match": None
            if item.match is None
            else {
                "extension": item.match.extension,
                "filename_contains_any": [
                    str(name) for name in item.match.filename_contains_any
                ],
                "content_type": item.match.content_type,
            },
        }
        for item in capability.outputs
    )
    return inputs, outputs


def _capability_signature(
    *,
    capability_id: str,
    version: str,
    virtual: bool,
    execution_type: str,
    capability: str,
    inputs: tuple[dict[str, Any], ...],
    outputs: tuple[dict[str, Any], ...],
) -> str:
    payload = {
        "id": capability_id,
        "version": version,
        "virtual": virtual,
        "execution_type": execution_type,
        "capability": capability,
        "inputs": list(inputs),
        "outputs": list(outputs),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _build_entry(
    *,
    capability_id: str,
    version: str,
    virtual: bool,
    execution_type: str,
    capability: ToolCapability,
    name: str,
) -> CapabilityEntry:
    inputs, outputs = _slot_summaries(capability)
    detailed_inputs, detailed_outputs = _slot_details(capability)
    capability_name = str(capability.capability or capability_id)
    signature = _capability_signature(
        capability_id=capability_id,
        version=version,
        virtual=virtual,
        execution_type=execution_type,
        capability=capability_name,
        inputs=inputs,
        outputs=outputs,
    )
    return CapabilityEntry(
        id=capability_id,
        version=version,
        virtual=virtual,
        execution_type=execution_type,
        capability=capability_name,
        name=name or capability_id,
        stage=str(capability.stage or ""),
        inputs=inputs,
        outputs=outputs,
        signature=signature,
        detailed_inputs=detailed_inputs,
        detailed_outputs=detailed_outputs,
    )


async def _discover_capabilities_with_invalid(
    db: AsyncSession,
) -> tuple[list[CapabilityEntry], list[str], list[str]]:
    """返回 ``(entries, invalid_slugs, non_agent_exposed_slugs)``。"""
    db_caps, invalid_db_tool_ids = await _load_db_capabilities_isolated(db)

    rows = await db.execute(
        select(Tool)
        .options(selectinload(Tool.current_version))
        .where(
            Tool.status == ToolStatus.PUBLISHED.value,
            Tool.is_public.is_(True),
        )
    )
    entries: list[CapabilityEntry] = []
    invalid_slugs: list[str] = []
    non_agent_exposed_slugs: list[str] = []
    # 去重键区分 id / version / virtual / execution_type：同名真实工具不会吞掉内置虚拟能力。
    seen_keys: set[tuple[str, str, bool, str]] = set()

    for tool in rows.scalars().all():
        if not _tool_is_available(tool):
            continue
        slug = str(tool.slug or "").strip()
        if not slug:
            continue
        version_text = _contract_real_version(tool.current_version.version)
        if not version_text:
            _log_isolated_failure("工具版本", slug)
            invalid_slugs.append(slug)
            continue
        capability, status = _resolve_capability(tool, db_caps, invalid_db_tool_ids)
        if status == _RESOLUTION_INVALID:
            invalid_slugs.append(slug)
            continue
        if status == _RESOLUTION_NON_AGENT_EXPOSED:
            non_agent_exposed_slugs.append(slug)
            continue
        if capability is None:
            continue
        try:
            entry = _build_entry(
                capability_id=slug,
                version=version_text,
                virtual=False,
                execution_type=_execution_type(tool.current_version.config),
                capability=capability,
                name=str(tool.name or slug),
            )
        except Exception as exc:  # noqa: BLE001 - 单工具投影失败隔离
            _log_isolated_failure("工具能力投影", slug, exc)
            invalid_slugs.append(slug)
            continue
        key = (entry.id, entry.version, entry.virtual, entry.execution_type)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        entries.append(entry)

    # 虚拟（内置）能力始终可发现，并以 version="virtual" 明确标识；
    # 与真实工具同名时两者都保留，不因 id 冲突被吞掉。
    for key_name, capability in AIDD_TOOL_CAPABILITIES.items():
        if not capability.virtual:
            continue
        capability_id = str(capability.tool_slug or key_name).strip()
        if not capability_id:
            continue
        try:
            entry = _build_entry(
                capability_id=capability_id,
                version=VIRTUAL_CAPABILITY_VERSION,
                virtual=True,
                execution_type=EXECUTION_TYPE_VIRTUAL,
                capability=capability,
                name=capability_id,
            )
        except Exception as exc:  # noqa: BLE001 - 单个虚拟能力投影失败隔离
            _log_isolated_failure("虚拟能力投影", capability_id, exc)
            continue
        key = (entry.id, entry.version, entry.virtual, entry.execution_type)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        entries.append(entry)

    entries.sort(
        key=lambda entry: (
            entry.id,
            entry.version,
            entry.execution_type,
            entry.virtual,
        )
    )
    return (
        entries,
        sorted(set(invalid_slugs)),
        sorted(set(non_agent_exposed_slugs)),
    )


async def discover_capabilities(db: AsyncSession) -> list[CapabilityEntry]:
    """统一能力发现：真实可用工具 + 内置虚拟能力，按
    ``(id, version, virtual, execution_type)`` 去重。

    单个工具的畸形 config / manifest 只跳过该工具，不拖垮整份目录；声明
    ``exposure.agent=false`` 的工具按非 agent 暴露排除。
    """
    entries, _, _ = await _discover_capabilities_with_invalid(db)
    return entries


async def discover_capabilities_with_diagnostics(
    db: AsyncSession,
) -> dict[str, Any]:
    """带诊断的统一能力发现：``entries`` + 被跳过工具的诊断信息。

    ``invalid_tools`` 为因畸形声明被隔离的 slug；``non_agent_exposed_tools`` 为
    合法声明 ``exposure.agent=false`` 而被排除（且未回退其他来源）的 slug。
    """
    entries, invalid_slugs, non_agent_exposed_slugs = (
        await _discover_capabilities_with_invalid(db)
    )
    return {
        "entries": entries,
        "invalid_tools": list(invalid_slugs),
        "invalid_count": len(invalid_slugs),
        "non_agent_exposed_tools": list(non_agent_exposed_slugs),
        "non_agent_exposed_count": len(non_agent_exposed_slugs),
    }


# ---------------------------------------------------------------------------
# 能力目录查询（GET /campaigns/{c}/capabilities）
# ---------------------------------------------------------------------------


def _parse_non_negative_int(value: str | int, *, message: str) -> int:
    """把非负整数输入安全解析为 int；非法/超长数字统一抛 422 语义的校验异常。

    字符串输入先按**原始**（strip 前）长度限制 ≤32 位：合法语义允许首尾空白与
    前导零，但只要原始长度超限（例如 ``" " * 32 + "7"``）即视为非法 422。
    """
    if isinstance(value, bool):
        raise ValidationException(message)
    if isinstance(value, int):
        number = value
    else:
        raw = str(value)
        # 在 strip / 去前导零 / int 转换之前限制原始长度，避免空白或前导零掩盖超长输入。
        if len(raw) > _MAX_NUMERIC_RAW_LENGTH:
            raise ValidationException(message)
        text = raw.strip()
        if not _OFFSET_PATTERN.match(text):
            raise ValidationException(message)
        digits = text.lstrip("0") or "0"
        if len(digits) > _MAX_NUMERIC_DIGITS:
            raise ValidationException(message)
        try:
            number = int(digits)
        except ValueError:
            raise ValidationException(message) from None
    if number < 0 or number >= _MAX_NUMERIC_VALUE:
        raise ValidationException(message)
    return number


def parse_capability_cursor(cursor: str | int | None) -> int:
    """解析 offset 游标；缺失为 0，非法值抛可映射 422 的校验异常。"""
    if cursor is None:
        return 0
    return _parse_non_negative_int(cursor, message="cursor 必须是非负整数字符串")


def parse_capability_limit(limit: str | int | None) -> int:
    """解析单页条数：默认 50、正整数、上限 100（超过按 100 截断）。"""
    if limit is None:
        return DEFAULT_CAPABILITY_PAGE_SIZE
    size = _parse_non_negative_int(limit, message="limit 必须是正整数")
    if size < 1:
        raise ValidationException("limit 必须是正整数")
    return min(size, MAX_CAPABILITY_PAGE_SIZE)


def filter_capability_entries(
    entries: list[CapabilityEntry], q: str | None
) -> list[CapabilityEntry]:
    """按 ``q`` 对 id / version / name / capability 做不区分大小写子串过滤。"""
    if not q:
        return list(entries)
    needle = str(q).strip().lower()
    if not needle:
        return list(entries)
    return [
        entry
        for entry in entries
        if needle in entry.id.lower()
        or needle in entry.version.lower()
        or needle in entry.name.lower()
        or needle in entry.capability.lower()
    ]


async def list_capabilities(
    db: AsyncSession,
    *,
    q: str | None = None,
    cursor: str | int | None = None,
    limit: str | int | None = None,
) -> dict[str, Any]:
    """返回契约形态的 ``{"items": [{"id", "version"}]}``（确定性分页）。"""
    entries = filter_capability_entries(await discover_capabilities(db), q)
    offset = parse_capability_cursor(cursor)
    size = parse_capability_limit(limit)
    page = entries[offset : offset + size]
    return {"items": [entry.to_api_item() for entry in page]}


async def minimal_capability_context(db: AsyncSession) -> list[dict[str, Any]]:
    """供主智能体 / 提案校验使用的最小能力上下文。

    与 :func:`discover_capabilities` 同一投影与排序，仅保留紧凑字段；停用工具
    与未授权（不可用）工具不会出现，虚拟能力带 ``virtual`` 与 ``execution_type`` 标识。
    """
    return [entry.to_context_dict() for entry in await discover_capabilities(db)]


def _registry_projection(
    capability: ToolCapability,
    *,
    capability_id: str,
    version: str,
    virtual: bool,
    execution_type: str,
) -> dict[str, Any]:
    """注册表侧能力属性投影（含输入输出细节、版本、执行类型与签名）。"""
    summary_inputs, summary_outputs = _slot_summaries(capability)
    detailed_inputs, detailed_outputs = _slot_details(capability)
    capability_name = str(capability.capability or capability_id)
    signature = _capability_signature(
        capability_id=capability_id,
        version=version,
        virtual=virtual,
        execution_type=execution_type,
        capability=capability_name,
        inputs=summary_inputs,
        outputs=summary_outputs,
    )
    return {
        "capability": capability_name,
        "stage": str(capability.stage or ""),
        "version": version,
        "virtual": virtual,
        "execution_type": execution_type,
        "signature": signature,
        "inputs": [dict(item) for item in detailed_inputs],
        "outputs": [dict(item) for item in detailed_outputs],
    }


def _entry_projection(entry: CapabilityEntry) -> dict[str, Any]:
    """统一投影条目侧的完整属性投影，与注册表侧字段一一对应。"""
    inputs = entry.detailed_inputs or entry.inputs
    outputs = entry.detailed_outputs or entry.outputs
    return {
        "capability": entry.capability,
        "stage": entry.stage,
        "version": entry.version,
        "virtual": entry.virtual,
        "execution_type": entry.execution_type,
        "signature": entry.signature,
        "inputs": [dict(item) for item in inputs],
        "outputs": [dict(item) for item in outputs],
    }


def _grouped_projections(
    pairs: list[tuple[str, dict[str, Any]]],
) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for item_id, projection in pairs:
        grouped.setdefault(item_id, []).append(canonical_json(projection))
    return {item_id: sorted(values) for item_id, values in grouped.items()}


def _tool_version_meta(tool: Tool | None) -> tuple[str, str]:
    """返回 (契约版本, 执行类型)；工具缺失时给出确定兜底值。"""
    if tool is None or tool.current_version is None:
        return "", EXECUTION_TYPE_TOOL
    return (
        _contract_real_version(tool.current_version.version),
        _execution_type(tool.current_version.config),
    )


async def compare_catalog_views(db: AsyncSession) -> dict[str, Any]:
    """对照两套既有目录与统一投影的差异（仅诊断 slug/id，不泄露敏感配置）。

    对照维度覆盖 slug 集合、方向差异、完整能力属性（inputs / outputs 细节、version、
    execution_type、virtual 与 signature）以及工作台目录是否包含全部可执行工具。

    返回字段：
        tool_catalog: ``build_tool_catalog`` 可见 slug；
        registry_real: ``load_available_tool_capabilities`` 真实工具 slug；
        registry_virtual: 同上虚拟能力 id；
        unified_real / unified_virtual: :func:`discover_capabilities` 投影；
        only_in_tool_catalog: 仅在上下文目录（例如已发布但无能力配置，不可执行）；
        missing_from_tool_catalog: 可执行真实工具但工作台目录缺失的 slug（应为空）；
        only_in_registry / only_in_unified: 两套真实工具集方向差异（正常为空）；
        only_in_registry_virtual / only_in_unified_virtual: 虚拟能力方向差异（正常为空）；
        real_attribute_mismatches / virtual_attribute_mismatches / attribute_mismatches:
            slug 集合相同但能力/阶段/输入输出细节/版本/执行属性/签名不一致的 id；
        version_mismatches: 统一投影版本与工具 current_version 不一致的 slug；
        invariant_violations: 虚拟/真实标识与约定不符的 id；
        ineligible_slugs: 不满足可执行判定的全部工具 slug；
        ineligible_leaked: 上述不可用工具意外出现在任一目录中的 slug（应为空）；
        invalid_tools: 因畸形 config/manifest 被统一投影跳过的工具 slug（诊断）；
        non_agent_exposed_tools: 合法声明 ``exposure.agent=false`` 被排除且未回退的
            工具 slug（诊断）；
        availability_consistent: 是否无不可用工具泄漏；
        catalog_consistent: 工作台目录是否覆盖全部可执行真实工具；
        consistent: 统一投影与能力注册表在集合、属性、版本、工作台覆盖与停用过滤上均一致。
    """
    from app.agent.context import build_tool_catalog
    from app.tools.capability_registry import load_available_tool_capabilities

    catalog_loaded = True
    try:
        catalog = await build_tool_catalog(db)
    except Exception as exc:  # noqa: BLE001 - 诊断函数不因畸形工具配置崩溃
        _log_isolated_failure("build_tool_catalog", "catalog", exc)
        catalog_loaded = False
        catalog = []
    catalog_slugs = sorted(str(item.get("slug") or "") for item in catalog)

    registry_loaded = True
    try:
        registry_caps = await load_available_tool_capabilities(db)
    except Exception as exc:  # noqa: BLE001 - 注册表畸形配置时以诊断报告失败
        _log_isolated_failure("load_available_tool_capabilities", "registry", exc)
        registry_loaded = False
        registry_caps = []
    registry_real_caps = [cap for cap in registry_caps if not cap.virtual]
    registry_virtual_caps = [cap for cap in registry_caps if cap.virtual]
    registry_real = sorted(str(cap.tool_slug) for cap in registry_real_caps)
    registry_virtual = sorted(str(cap.tool_slug) for cap in registry_virtual_caps)

    # 走公开投影入口，便于诊断与被测代码注入一致的统一视图；诊断 invalid 单独取。
    unified = await discover_capabilities(db)
    _, invalid_tools, non_agent_exposed_tools = (
        await _discover_capabilities_with_invalid(db)
    )
    unified_real_entries = [entry for entry in unified if not entry.virtual]
    unified_virtual_entries = [entry for entry in unified if entry.virtual]
    unified_real = sorted(entry.id for entry in unified_real_entries)
    unified_virtual = sorted(entry.id for entry in unified_virtual_entries)

    rows = await db.execute(
        select(Tool).options(selectinload(Tool.current_version))
    )
    all_tools = list(rows.scalars().all())
    tool_by_slug = {str(tool.slug): tool for tool in all_tools}
    ineligible = sorted(
        str(tool.slug) for tool in all_tools if not _tool_is_available(tool)
    )
    available_versions = {
        str(tool.slug): _contract_real_version(
            tool.current_version.version if tool.current_version is not None else ""
        )
        for tool in all_tools
        if _tool_is_available(tool) and tool.current_version is not None
    }

    visible_anywhere = set(catalog_slugs) | set(registry_real) | set(unified_real)
    ineligible_leaked = sorted(set(ineligible) & visible_anywhere)

    def _registry_real_projection(cap: ToolCapability) -> dict[str, Any]:
        slug = str(cap.tool_slug)
        version, execution_type = _tool_version_meta(tool_by_slug.get(slug))
        return _registry_projection(
            cap,
            capability_id=slug,
            version=version,
            virtual=False,
            execution_type=execution_type,
        )

    def _registry_virtual_projection(cap: ToolCapability) -> dict[str, Any]:
        return _registry_projection(
            cap,
            capability_id=str(cap.tool_slug),
            version=VIRTUAL_CAPABILITY_VERSION,
            virtual=True,
            execution_type=EXECUTION_TYPE_VIRTUAL,
        )

    registry_real_projections = _grouped_projections(
        [(str(cap.tool_slug), _registry_real_projection(cap)) for cap in registry_real_caps]
    )
    unified_real_projections = _grouped_projections(
        [(entry.id, _entry_projection(entry)) for entry in unified_real_entries]
    )
    registry_virtual_projections = _grouped_projections(
        [
            (str(cap.tool_slug), _registry_virtual_projection(cap))
            for cap in registry_virtual_caps
        ]
    )
    unified_virtual_projections = _grouped_projections(
        [(entry.id, _entry_projection(entry)) for entry in unified_virtual_entries]
    )

    common_real = set(registry_real_projections) & set(unified_real_projections)
    common_virtual = set(registry_virtual_projections) & set(
        unified_virtual_projections
    )
    attribute_mismatches = sorted(
        slug
        for slug in common_real
        if registry_real_projections[slug] != unified_real_projections[slug]
    )
    virtual_attribute_mismatches = sorted(
        capability_id
        for capability_id in common_virtual
        if registry_virtual_projections[capability_id]
        != unified_virtual_projections[capability_id]
    )
    all_attribute_mismatches = sorted(
        set(attribute_mismatches) | set(virtual_attribute_mismatches)
    )

    version_mismatches = sorted(
        entry.id
        for entry in unified_real_entries
        if available_versions.get(entry.id) != entry.version
    )
    invariant_violations = sorted(
        [entry.id for entry in unified_real_entries if entry.version == VIRTUAL_CAPABILITY_VERSION]
        + [
            entry.id
            for entry in unified_real_entries
            if entry.execution_type == EXECUTION_TYPE_VIRTUAL
        ]
        + [
            entry.id
            for entry in unified_virtual_entries
            if entry.version != VIRTUAL_CAPABILITY_VERSION
            or entry.execution_type != EXECUTION_TYPE_VIRTUAL
        ]
    )

    availability_consistent = not ineligible_leaked
    attributes_consistent = not all_attribute_mismatches and not version_mismatches
    only_in_tool_catalog = sorted(set(catalog_slugs) - set(registry_real))
    missing_from_tool_catalog = sorted(set(registry_real) - set(catalog_slugs))
    catalog_consistent = not missing_from_tool_catalog
    only_in_registry = sorted(set(registry_real) - set(unified_real))
    only_in_unified = sorted(set(unified_real) - set(registry_real))
    only_in_registry_virtual = sorted(set(registry_virtual) - set(unified_virtual))
    only_in_unified_virtual = sorted(set(unified_virtual) - set(registry_virtual))
    consistent = (
        availability_consistent
        and registry_loaded
        and catalog_loaded
        and catalog_consistent
        and attributes_consistent
        and not invariant_violations
        and not only_in_registry
        and not only_in_unified
        and not only_in_registry_virtual
        and not only_in_unified_virtual
    )
    return {
        "tool_catalog": catalog_slugs,
        "registry_real": registry_real,
        "registry_virtual": registry_virtual,
        "unified_real": unified_real,
        "unified_virtual": unified_virtual,
        "real_attribute_mismatches": attribute_mismatches,
        "virtual_attribute_mismatches": virtual_attribute_mismatches,
        "attribute_mismatches": all_attribute_mismatches,
        "version_mismatches": version_mismatches,
        "invariant_violations": invariant_violations,
        "attributes_consistent": attributes_consistent,
        "only_in_tool_catalog": only_in_tool_catalog,
        "missing_from_tool_catalog": missing_from_tool_catalog,
        "catalog_consistent": catalog_consistent,
        "only_in_registry": only_in_registry,
        "only_in_unified": only_in_unified,
        "only_in_registry_virtual": only_in_registry_virtual,
        "only_in_unified_virtual": only_in_unified_virtual,
        "ineligible_slugs": ineligible,
        "ineligible_leaked": ineligible_leaked,
        "invalid_tools": list(invalid_tools),
        "invalid_count": len(invalid_tools),
        "non_agent_exposed_tools": list(non_agent_exposed_tools),
        "non_agent_exposed_count": len(non_agent_exposed_tools),
        "availability_consistent": availability_consistent,
        "registry_loaded": registry_loaded,
        "catalog_loaded": catalog_loaded,
        "consistent": consistent,
    }


# ---------------------------------------------------------------------------
# 只读预演（POST /campaigns/{c}/preview）
# ---------------------------------------------------------------------------


async def load_campaign(db: AsyncSession, campaign_id: str) -> Campaign | None:
    """按 id 读取 Campaign；不存在返回 ``None``。"""
    if not campaign_id:
        return None
    result = await db.execute(select(Campaign).where(Campaign.id == campaign_id))
    return result.scalar_one_or_none()


async def load_campaign_revision(
    db: AsyncSession, campaign_id: str, revision: int
) -> CampaignRevision | None:
    """读取 Campaign 指定版本号的 Revision；不存在返回 ``None``。"""
    result = await db.execute(
        select(CampaignRevision).where(
            CampaignRevision.campaign_id == campaign_id,
            CampaignRevision.revision == revision,
        )
    )
    return result.scalar_one_or_none()


async def compile_preview(
    db: AsyncSession,
    *,
    campaign: Campaign,
    revision: CampaignRevision,
) -> PreviewResult:
    """只读编译当前 Campaign 修订的预演回执（不写入、不派发、不触达执行后端）。

    复用 :func:`discover_capabilities` 生成统一可执行集：没有任何可执行能力时
    在 ``blockers`` 列出 ``MISSING_CAPABILITY``，但不阻断预演本身。
    """
    capabilities = await discover_capabilities(db)
    blockers: tuple[str, ...] = () if capabilities else (BLOCKER_MISSING_CAPABILITY,)

    campaign_id = str(campaign.id)
    revision_no = int(campaign.current_revision)
    inputs = (str(revision.snapshot_ref),) if revision.snapshot_ref else ()
    plan_payload = {
        "campaign_id": campaign_id,
        "revision": revision_no,
        "cycle": 1,
        "branch_id": "lead",
        "goal": revision.goal,
        "input_refs": list(inputs),
        "hard": dict(revision.hard or {}),
        "preference": dict(revision.preferences or {}),
        "steps": [],
        "stop_if": [],
    }
    plan_digest = compute_plan_digest(plan_payload)
    return PreviewResult(
        plan_ref=f"plan:{campaign_id}:{revision_no}:{plan_digest[:16]}",
        plan_digest=plan_digest,
        scope_ref=f"scope:{campaign_id}:{revision_no}",
        cost_bound=0,
        blockers=blockers,
        inputs=inputs,
    )


__all__ = [
    "CapabilityEntry",
    "DEFAULT_CAPABILITY_PAGE_SIZE",
    "EXECUTION_TYPE_TOOL",
    "EXECUTION_TYPE_VIRTUAL",
    "MAX_CAPABILITY_PAGE_SIZE",
    "PreviewResult",
    "REAL_TOOL_VERSION_PREFIX",
    "VIRTUAL_CAPABILITY_VERSION",
    "compare_catalog_views",
    "compile_preview",
    "discover_capabilities",
    "discover_capabilities_with_diagnostics",
    "filter_capability_entries",
    "list_capabilities",
    "load_campaign",
    "load_campaign_revision",
    "minimal_capability_context",
    "parse_capability_cursor",
    "parse_capability_limit",
]
