"""研究任务模式静态签名技能清单（A16）。

本模块提供只读、可验证的技能目录，服务于 ``GET /api/v1/campaigns/{c}/skills``
与执行前守卫，边界严格限定为：

* **静态签名清单**：清单来自仓库内 YAML（可用 ``RESEARCH_SKILLS_MANIFEST_PATH``
  覆盖路径）。每条技能除 ``signature`` 外的规范化内容（键排序 canonical JSON）
  计算 sha256，``signature`` 必须等于 ``sha256:<hex>``。验签失败、缺签名、结构
  非法、依赖未固定版本的条目一律 **fail closed**：不进入有效清单、不可执行，并
  通过诊断暴露，不做静默降级。
* **权限过滤**：按项目角色（viewer/runner/editor/owner）过滤 ``allowed_roles``；
  平台管理员（admin）可见全部；不可见技能不进入结果、不占分页偏移与计数。
* **依赖固定**：``requirements`` 每条必须形如 ``capability:<id>@<version>`` 或
  ``tool:<slug>@<version>``，精确匹配 ``capabilities.discover_capabilities``
  投影出的可用能力 ``(id, version)``；缺失或不匹配时技能状态为 ``unavailable``
  且拒绝执行。
* **撤销**：``state == "revoked"`` 的技能在列表中可标识（``revoked``），并在执行
  解析器中明确阻止新执行——即使此前已加载/可见。

本模块不发起任何网络请求；清单路径缺失或损坏时安全降级为空清单与诊断，不影响
服务启动。
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from app.common.exceptions import ValidationException
from app.services.campaigns.policy import canonical_json

#: 默认清单路径（仓库内静态文件）。
DEFAULT_SKILLS_MANIFEST_PATH = (
    Path(__file__).resolve().parents[2] / "data" / "research_skills_manifest.yaml"
)
#: 覆盖清单路径的环境变量（测试临时清单 / 撤销场景）。
SKILLS_MANIFEST_ENV_VAR = "RESEARCH_SKILLS_MANIFEST_PATH"

#: 允许的项目角色白名单（与 API 层 READ_ROLES 一致）。
PROJECT_ROLES: tuple[str, ...] = ("viewer", "runner", "editor", "owner")
#: ``allowed_roles`` 中表示「所有项目成员」的特殊标记。
ALL_ROLES_MARKER = "*"

#: 清单中技能声明状态。
SKILL_STATE_ACTIVE = "active"
SKILL_STATE_REVOKED = "revoked"
_SKILL_STATES = {SKILL_STATE_ACTIVE, SKILL_STATE_REVOKED}

#: API 投影状态。
SKILL_PROJECTION_AVAILABLE = "available"
SKILL_PROJECTION_UNAVAILABLE = "unavailable"
SKILL_PROJECTION_REVOKED = "revoked"

#: 执行解析原因码。
EXECUTION_OK = "ok"
REASON_SKILL_NOT_FOUND = "skill_not_found"
REASON_ROLE_NOT_ALLOWED = "role_not_allowed"
REASON_REVOKED = "revoked"
REASON_REQUIREMENTS_NOT_SATISFIED = "requirements_not_satisfied"

#: 加载诊断原因码。
DIAGNOSTIC_MANIFEST_UNREADABLE = "manifest_unreadable"
DIAGNOSTIC_MANIFEST_INVALID = "manifest_invalid"
DIAGNOSTIC_INVALID_ENTRY = "invalid_entry"
DIAGNOSTIC_INVALID_SKILL_REF = "invalid_skill_ref"
DIAGNOSTIC_DUPLICATE_SKILL_REF = "duplicate_skill_ref"
DIAGNOSTIC_INVALID_FIELDS = "invalid_fields"
DIAGNOSTIC_INVALID_ROLES = "invalid_allowed_roles"
DIAGNOSTIC_UNPINNED_REQUIREMENT = "unpinned_requirement"
DIAGNOSTIC_INVALID_STATE = "invalid_state"
DIAGNOSTIC_MISSING_SIGNATURE = "missing_signature"
DIAGNOSTIC_SIGNATURE_MISMATCH = "signature_mismatch"

#: 分页默认条数与上限（契约 query ``limit`` 为可选字符串）。
DEFAULT_SKILL_LIMIT = 50
MAX_SKILL_LIMIT = 100
#: cursor offset 上界（PostgreSQL INTEGER 有符号 32 位上界）。
MAX_SKILL_CURSOR = 2**31 - 1
#: 分页原始字符串长度上限（先于 strip 检查，防止超长空白绕过）。
MAX_SKILL_PAGINATION_RAW_LENGTH = 32

_SKILL_REF_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9._+-]*$"
)
_REQUIREMENT_RE = re.compile(
    r"^(capability|tool):([A-Za-z0-9][A-Za-z0-9._-]*)@([A-Za-z0-9][A-Za-z0-9._+-]*)$"
)
_SIGNATURE_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
#: 非精确版本占位词，拒绝视为未固定依赖。
_NON_PINNED_VERSIONS = {"latest", "current", "stable", "any", "head", "x"}


class SkillDiagnostic(NamedTuple):
    """单条清单诊断（fail closed 的可观测出口）。"""

    skill_ref: str
    reason: str


class SignedSkillLoadResult(NamedTuple):
    """清单加载结果：有效技能（按 ``skill_ref`` 排序）与诊断列表。"""

    skills: tuple["SkillDefinition", ...]
    diagnostics: tuple[SkillDiagnostic, ...]


@dataclass(frozen=True)
class SkillDefinition:
    """一条通过验签与依赖固定校验的技能定义。"""

    skill_ref: str
    name: str
    summary: str
    allowed_roles: tuple[str, ...]
    requirements: tuple[str, ...]
    state: str
    signature: str

    def to_api_item(self, *, state: str) -> dict[str, Any]:
        """契约条目：仅含四个字段，``requirements`` 保持清单顺序。"""
        return {
            "skill_ref": self.skill_ref,
            "summary": self.summary,
            "requirements": list(self.requirements),
            "state": state,
        }


@dataclass(frozen=True)
class SkillExecutionDecision:
    """执行解析结果。"""

    skill_ref: str
    executable: bool
    reason: str
    state: str
    missing_requirements: tuple[str, ...] = ()
    skill: SkillDefinition | None = None


class SkillExecutionBlocked(Exception):
    """技能被撤销/不可见/依赖不满足/未通过验签时抛出的可识别异常。"""

    def __init__(self, skill_ref: str, reason: str) -> None:
        self.skill_ref = skill_ref
        self.reason = reason
        super().__init__(f"skill {skill_ref} blocked: {reason}")


# ---------------------------------------------------------------------------
# 清单路径与签名
# ---------------------------------------------------------------------------


def skills_manifest_path(path: str | os.PathLike[str] | None = None) -> Path:
    """返回生效清单路径：显式参数 > 环境变量 > 仓库内默认路径。"""
    if path is not None:
        return Path(path)
    raw = os.getenv(SKILLS_MANIFEST_ENV_VAR, "").strip()
    if raw:
        return Path(raw)
    return DEFAULT_SKILLS_MANIFEST_PATH


def compute_skill_signature(skill: Mapping[str, Any]) -> str:
    """对技能除 ``signature`` 外的规范化内容（键排序 canonical JSON）算 sha256。"""
    payload = {key: value for key, value in skill.items() if key != "signature"}
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def parse_requirement(requirement: Any) -> tuple[str, str, str] | None:
    """解析固定版本依赖 ``kind:id@version``；非法/未固定返回 ``None``。"""
    if not isinstance(requirement, str):
        return None
    text = requirement.strip()
    if not text or text != requirement:
        return None
    match = _REQUIREMENT_RE.match(text)
    if match is None:
        return None
    kind, identifier, version = match.group(1), match.group(2), match.group(3)
    if version.lower() in _NON_PINNED_VERSIONS:
        return None
    return kind, identifier, version


def is_pinned_requirement(requirement: Any) -> bool:
    return parse_requirement(requirement) is not None


# ---------------------------------------------------------------------------
# 清单加载与验签
# ---------------------------------------------------------------------------


def _validate_allowed_roles(raw: Any) -> tuple[str, ...] | None:
    if raw == ALL_ROLES_MARKER:
        return (ALL_ROLES_MARKER,)
    if isinstance(raw, list) and raw == [ALL_ROLES_MARKER]:
        return (ALL_ROLES_MARKER,)
    if not isinstance(raw, list) or not raw:
        return None
    roles: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return None
        role = item.strip().lower()
        if role not in PROJECT_ROLES:
            return None
        if role not in roles:
            roles.append(role)
    return tuple(roles)


def _validate_requirements(raw: Any) -> tuple[tuple[str, ...] | None, str]:
    if not isinstance(raw, list):
        return None, DIAGNOSTIC_INVALID_FIELDS
    requirements: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None, DIAGNOSTIC_UNPINNED_REQUIREMENT
        if parse_requirement(item) is None:
            return None, DIAGNOSTIC_UNPINNED_REQUIREMENT
        requirements.append(item)
    return tuple(requirements), ""


def _entry_ref(raw: Any) -> str:
    if isinstance(raw, Mapping):
        value = raw.get("skill_ref")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _load_entry(raw: Any) -> tuple[SkillDefinition | None, SkillDiagnostic | None]:
    ref = _entry_ref(raw)
    if not isinstance(raw, Mapping):
        return None, SkillDiagnostic("", DIAGNOSTIC_INVALID_ENTRY)
    # 键必须全部为字符串，保证 canonical JSON 稳定可算。
    if any(not isinstance(key, str) for key in raw):
        return None, SkillDiagnostic(ref, DIAGNOSTIC_INVALID_ENTRY)
    if not isinstance(raw.get("skill_ref"), str) or not _SKILL_REF_RE.match(
        raw["skill_ref"].strip()
    ):
        return None, SkillDiagnostic(ref, DIAGNOSTIC_INVALID_SKILL_REF)
    skill_ref = raw["skill_ref"].strip()
    if skill_ref != raw["skill_ref"]:
        return None, SkillDiagnostic(ref, DIAGNOSTIC_INVALID_SKILL_REF)

    name = raw.get("name")
    summary = raw.get("summary")
    if not isinstance(name, str) or not name.strip():
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_INVALID_FIELDS)
    if not isinstance(summary, str) or not summary.strip():
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_INVALID_FIELDS)

    allowed_roles = _validate_allowed_roles(raw.get("allowed_roles"))
    if allowed_roles is None:
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_INVALID_ROLES)

    requirements, requirement_error = _validate_requirements(raw.get("requirements"))
    if requirements is None:
        return (
            None,
            SkillDiagnostic(
                skill_ref, requirement_error or DIAGNOSTIC_UNPINNED_REQUIREMENT
            ),
        )

    state = raw.get("state")
    if not isinstance(state, str) or state not in _SKILL_STATES:
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_INVALID_STATE)

    signature = raw.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_MISSING_SIGNATURE)
    if not _SIGNATURE_RE.match(signature.strip()):
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_SIGNATURE_MISMATCH)
    try:
        expected = compute_skill_signature(raw)
    except (TypeError, ValueError):
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_INVALID_ENTRY)
    if signature.strip() != expected:
        return None, SkillDiagnostic(skill_ref, DIAGNOSTIC_SIGNATURE_MISMATCH)

    return (
        SkillDefinition(
            skill_ref=skill_ref,
            name=name.strip(),
            summary=summary.strip(),
            allowed_roles=allowed_roles,
            requirements=requirements,
            state=state,
            signature=signature.strip(),
        ),
        None,
    )


def load_signed_skills(
    path: str | os.PathLike[str] | None = None,
) -> SignedSkillLoadResult:
    """读取清单、逐条验签与校验固定版本依赖，返回有效技能与诊断。

    任何读取/解析/结构错误都 fail closed：不返回可疑条目，并给出诊断原因；
    路径缺失或 YAML 损坏不会抛异常，直接返回空清单。
    """
    manifest_path = skills_manifest_path(path)
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return SignedSkillLoadResult(
            (), (SkillDiagnostic(str(manifest_path), DIAGNOSTIC_MANIFEST_UNREADABLE),)
        )
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return SignedSkillLoadResult(
            (), (SkillDiagnostic(str(manifest_path), DIAGNOSTIC_MANIFEST_INVALID),)
        )
    if not isinstance(document, Mapping):
        return SignedSkillLoadResult(
            (), (SkillDiagnostic(str(manifest_path), DIAGNOSTIC_MANIFEST_INVALID),)
        )
    raw_version = document.get("version")
    if isinstance(raw_version, bool) or not isinstance(raw_version, (str, int)):
        return SignedSkillLoadResult(
            (), (SkillDiagnostic(str(manifest_path), DIAGNOSTIC_MANIFEST_INVALID),)
        )
    if not str(raw_version).strip():
        return SignedSkillLoadResult(
            (), (SkillDiagnostic(str(manifest_path), DIAGNOSTIC_MANIFEST_INVALID),)
        )
    raw_skills = document.get("skills")
    if not isinstance(raw_skills, list):
        return SignedSkillLoadResult(
            (), (SkillDiagnostic(str(manifest_path), DIAGNOSTIC_MANIFEST_INVALID),)
        )

    # 重复 skill_ref 视为清单完整性问题：所有重复项一律拒绝。
    ref_counts: dict[str, int] = {}
    for item in raw_skills:
        ref = _entry_ref(item)
        if ref:
            ref_counts[ref] = ref_counts.get(ref, 0) + 1

    skills: list[SkillDefinition] = []
    diagnostics: list[SkillDiagnostic] = []
    for item in raw_skills:
        ref = _entry_ref(item)
        if ref and ref_counts.get(ref, 0) > 1:
            diagnostics.append(SkillDiagnostic(ref, DIAGNOSTIC_DUPLICATE_SKILL_REF))
            continue
        skill, diagnostic = _load_entry(item)
        if diagnostic is not None:
            diagnostics.append(diagnostic)
            continue
        assert skill is not None
        skills.append(skill)

    skills.sort(key=lambda skill: skill.skill_ref)
    return SignedSkillLoadResult(tuple(skills), tuple(diagnostics))


# ---------------------------------------------------------------------------
# 权限过滤与状态投影
# ---------------------------------------------------------------------------


def filter_visible_skills(
    skills: Iterable[SkillDefinition], *, project_role: str | None
) -> list[SkillDefinition]:
    """按项目角色过滤可见技能；admin 可见全部，不可见项不进入结果。"""
    role = str(project_role or "").strip().lower()
    all_skills = list(skills)
    if role == "admin":
        return all_skills
    return [
        skill
        for skill in all_skills
        if ALL_ROLES_MARKER in skill.allowed_roles or role in skill.allowed_roles
    ]


def is_skill_visible(skill: SkillDefinition, *, project_role: str | None) -> bool:
    return bool(filter_visible_skills((skill,), project_role=project_role))


def filter_skill_query(
    skills: Iterable[SkillDefinition], q: str | None
) -> list[SkillDefinition]:
    """按 ``q`` 对 ``skill_ref`` / ``summary`` 做不区分大小写子串过滤。"""
    items = list(skills)
    if q is None:
        return items
    needle = str(q).strip().lower()
    if not needle:
        return items
    return [
        skill
        for skill in items
        if needle in skill.skill_ref.lower() or needle in skill.summary.lower()
    ]


def _static_virtual_capabilities() -> list[dict[str, Any]]:
    """内置虚拟能力（始终可发现，与 capabilities.discover_capabilities 一致）。"""
    from app.tools.capabilities import AIDD_TOOL_CAPABILITIES

    entries: list[dict[str, Any]] = []
    for key_name, capability in AIDD_TOOL_CAPABILITIES.items():
        if not capability.virtual:
            continue
        capability_id = str(capability.tool_slug or key_name).strip()
        if not capability_id:
            continue
        entries.append(
            {"id": capability_id, "version": "virtual", "virtual": True}
        )
    return entries


class _AvailableIndex(NamedTuple):
    all_pairs: frozenset[tuple[str, str]]
    real_tool_pairs: frozenset[tuple[str, str]]


def _availability_items(available_capabilities: Any) -> Iterable[Any]:
    if available_capabilities is None:
        return ()
    if isinstance(available_capabilities, Mapping):
        # 支持 {id: version} 映射；若像单条能力条目则按单条处理。
        if "id" in available_capabilities and "version" in available_capabilities:
            return (available_capabilities,)
        return available_capabilities.items()
    return available_capabilities


def _build_available_index(available_capabilities: Any) -> _AvailableIndex:
    all_pairs: set[tuple[str, str]] = set()
    real_tool_pairs: set[tuple[str, str]] = set()
    for item in _availability_items(available_capabilities):
        if isinstance(item, str):
            raw = item.strip()
            if "@" not in raw:
                continue
            identifier, version = raw.rsplit("@", 1)
            identifier, version = identifier.strip(), version.strip()
            virtual: Any = None
        elif isinstance(item, Mapping):
            identifier = str(
                item.get("id") or item.get("tool_slug") or item.get("name") or ""
            ).strip()
            version = str(item.get("version") or "").strip()
            virtual = item.get("virtual")
        elif isinstance(item, tuple) and len(item) == 2:
            identifier = str(item[0] or "").strip()
            version = str(item[1] or "").strip()
            virtual = None
        else:
            identifier = str(
                getattr(item, "id", None) or getattr(item, "tool_slug", None) or ""
            ).strip()
            version = str(getattr(item, "version", None) or "").strip()
            virtual = getattr(item, "virtual", None)
        if not identifier or not version:
            continue
        pair = (identifier, version)
        all_pairs.add(pair)
        if virtual is None or virtual is False:
            real_tool_pairs.add(pair)
    return _AvailableIndex(frozenset(all_pairs), frozenset(real_tool_pairs))


def _requirement_satisfied(requirement: str, index: _AvailableIndex) -> bool:
    parsed = parse_requirement(requirement)
    if parsed is None:
        return False
    kind, identifier, version = parsed
    pair = (identifier, version)
    if kind == "tool":
        return pair in index.real_tool_pairs
    return pair in index.all_pairs


def _missing_requirements(
    skill: SkillDefinition, index: _AvailableIndex
) -> tuple[str, ...]:
    return tuple(
        requirement
        for requirement in skill.requirements
        if not _requirement_satisfied(requirement, index)
    )


def _projection_state(skill: SkillDefinition, index: _AvailableIndex) -> str:
    if skill.state == SKILL_STATE_REVOKED:
        return SKILL_PROJECTION_REVOKED
    if _missing_requirements(skill, index):
        return SKILL_PROJECTION_UNAVAILABLE
    return SKILL_PROJECTION_AVAILABLE


def project_skill_state(
    skill: SkillDefinition, *, available_capabilities: Any = None
) -> str:
    """投影单个技能状态：available / unavailable / revoked。"""
    capabilities = (
        _static_virtual_capabilities()
        if available_capabilities is None
        else available_capabilities
    )
    return _projection_state(skill, _build_available_index(capabilities))


# ---------------------------------------------------------------------------
# 分页解析（校验先于 strip 的原始长度上限）
# ---------------------------------------------------------------------------


def _parse_pagination_uint(raw: str, *, message: str) -> int:
    raw_text = str(raw)
    if len(raw_text) > MAX_SKILL_PAGINATION_RAW_LENGTH:
        raise ValidationException(message)
    text = raw_text.strip()
    if not text or not (text.isascii() and text.isdigit()):
        raise ValidationException(message)
    try:
        return int(text)
    except (TypeError, ValueError, OverflowError):
        raise ValidationException(message) from None


def parse_skill_cursor(cursor: str | None) -> int:
    """解析 offset 游标；缺失为 0，非法/越界统一抛 422 语义异常。"""
    if cursor is None:
        return 0
    message = "cursor 必须是非负整数字符串"
    offset = _parse_pagination_uint(cursor, message=message)
    if offset > MAX_SKILL_CURSOR:
        raise ValidationException(message)
    return offset


def parse_skill_limit(limit: str | None) -> int:
    """解析单页条数：默认 50、范围 1..100；非法统一抛 422 语义异常。"""
    if limit is None:
        return DEFAULT_SKILL_LIMIT
    message = "limit 必须是 1 到 100 的整数"
    size = _parse_pagination_uint(limit, message=message)
    if size < 1 or size > MAX_SKILL_LIMIT:
        raise ValidationException(message)
    return size


def parse_skill_pagination(
    cursor: str | None, limit: str | None
) -> tuple[int, int]:
    """纯解析分页 query 参数为 ``(offset, page_size)``。"""
    return parse_skill_cursor(cursor), parse_skill_limit(limit)


# ---------------------------------------------------------------------------
# 列表查询（权限过滤 -> q -> 确定性排序 -> 分页）
# ---------------------------------------------------------------------------


async def list_campaign_skills(
    db: Any = None,
    campaign_id: str | None = None,
    *,
    project_role: str | None,
    q: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    manifest_path: str | os.PathLike[str] | None = None,
    skills: Sequence[SkillDefinition] | None = None,
    available_capabilities: Any = None,
) -> dict[str, Any]:
    """列出当前项目角色可见的技能（契约 data 形态 ``{"items": [...]}``）。

    先按权限过滤，再按 ``q`` 过滤并按 ``skill_ref`` 排序后分页：不可见技能既不
    出现在结果中，也不占分页偏移或条数。``campaign_id`` 为调用方上下文
    （Campaign 存在性由路由层校验为 404），此处仅作预留。
    """
    offset, page_size = parse_skill_pagination(cursor, limit)
    loaded = load_signed_skills(manifest_path)
    source_skills = tuple(skills) if skills is not None else loaded.skills
    visible = filter_visible_skills(source_skills, project_role=project_role)
    filtered = filter_skill_query(visible, q)
    ordered = sorted(filtered, key=lambda skill: skill.skill_ref)
    capabilities = available_capabilities
    if capabilities is None:
        if db is not None:
            from app.services.campaigns.capabilities import discover_capabilities

            capabilities = await discover_capabilities(db)
        else:
            capabilities = _static_virtual_capabilities()
    index = _build_available_index(capabilities)
    page = ordered[offset : offset + page_size]
    return {
        "items": [
            skill.to_api_item(state=_projection_state(skill, index)) for skill in page
        ]
    }


# ---------------------------------------------------------------------------
# 执行解析与守卫（撤销阻止新执行）
# ---------------------------------------------------------------------------


def _load_skills_for_resolution(
    *,
    skills: Sequence[SkillDefinition] | None,
    manifest_path: str | os.PathLike[str] | None,
) -> tuple[SkillDefinition, ...]:
    """执行解析始终重新加载并验签当前清单。

    ``skills`` 只是调用方可能持有的旧快照，**不具权威性**：即使传入也不能跳过
    当前清单的读取、验签与状态检查。当前清单不可读、损坏或条目验签失败时返回
    空集合，由调用方 fail closed 拒绝执行。
    """
    return load_signed_skills(manifest_path).skills


def _snapshot_matches_current(
    skills: Sequence[SkillDefinition] | None, current: SkillDefinition
) -> bool:
    """核对调用方快照中对应条目是否与当前验签清单一致。

    未提供快照（``None``）或快照未包含该条目时视为无冲突；一旦包含该条目，
    其签名、状态、依赖与角色等字段必须与当前清单完全一致，否则不得信任。
    """
    if skills is None:
        return True
    hint = next(
        (item for item in skills if item.skill_ref == current.skill_ref), None
    )
    if hint is None:
        return True
    return hint == current


def resolve_skill_for_execution(
    skill_ref: str,
    *,
    available_capabilities: Any = None,
    project_role: str | None = None,
    skills: Sequence[SkillDefinition] | None = None,
    manifest_path: str | os.PathLike[str] | None = None,
) -> SkillExecutionDecision:
    """解析技能能否执行。

    仅当条目通过验签且存在于有效清单、``state == "active"``、对当前项目角色可见、
    且所有固定版本依赖精确匹配可用能力时返回可执行；``revoked`` 技能明确阻止新
    执行。验签失败/缺失条目不在有效清单中，按 ``skill_not_found`` fail closed。
    ``project_role=None`` 表示调用方不施加角色过滤（其余条件仍严格校验）。
    解析始终重新加载并验签当前清单；``skills`` 仅作旧快照提示，与当前清单
    不一致或当前清单不可用/条目缺失时一律拒绝执行。
    """
    wanted = str(skill_ref or "").strip()
    loaded = _load_skills_for_resolution(skills=skills, manifest_path=manifest_path)
    skill = next((item for item in loaded if item.skill_ref == wanted), None)
    if skill is None:
        return SkillExecutionDecision(
            skill_ref=wanted,
            executable=False,
            reason=REASON_SKILL_NOT_FOUND,
            state="unknown",
        )
    if project_role is not None and not is_skill_visible(
        skill, project_role=project_role
    ):
        return SkillExecutionDecision(
            skill_ref=wanted,
            executable=False,
            reason=REASON_ROLE_NOT_ALLOWED,
            state=SKILL_PROJECTION_UNAVAILABLE,
            skill=skill,
        )
    if skill.state == SKILL_STATE_REVOKED:
        return SkillExecutionDecision(
            skill_ref=wanted,
            executable=False,
            reason=REASON_REVOKED,
            state=SKILL_PROJECTION_REVOKED,
            skill=skill,
        )
    if skill.state != SKILL_STATE_ACTIVE:
        return SkillExecutionDecision(
            skill_ref=wanted,
            executable=False,
            reason=REASON_REQUIREMENTS_NOT_SATISFIED,
            state=SKILL_PROJECTION_UNAVAILABLE,
            skill=skill,
        )
    # 调用方快照仅作提示：与当前清单不一致时 fail closed 拒绝执行。
    if not _snapshot_matches_current(skills, skill):
        return SkillExecutionDecision(
            skill_ref=wanted,
            executable=False,
            reason=REASON_SKILL_NOT_FOUND,
            state="unknown",
        )
    capabilities = (
        _static_virtual_capabilities()
        if available_capabilities is None
        else available_capabilities
    )
    index = _build_available_index(capabilities)
    missing = _missing_requirements(skill, index)
    if missing:
        return SkillExecutionDecision(
            skill_ref=wanted,
            executable=False,
            reason=REASON_REQUIREMENTS_NOT_SATISFIED,
            state=SKILL_PROJECTION_UNAVAILABLE,
            missing_requirements=missing,
            skill=skill,
        )
    return SkillExecutionDecision(
        skill_ref=wanted,
        executable=True,
        reason=EXECUTION_OK,
        state=SKILL_PROJECTION_AVAILABLE,
        skill=skill,
    )


def is_skill_executable(
    skill_ref: str,
    *,
    available_capabilities: Any = None,
    project_role: str | None = None,
    skills: Sequence[SkillDefinition] | None = None,
    manifest_path: str | os.PathLike[str] | None = None,
) -> bool:
    """布尔守卫：技能当前是否允许新执行。"""
    return resolve_skill_for_execution(
        skill_ref,
        available_capabilities=available_capabilities,
        project_role=project_role,
        skills=skills,
        manifest_path=manifest_path,
    ).executable


def assert_skill_executable(
    skill_ref: str,
    *,
    available_capabilities: Any = None,
    project_role: str | None = None,
    skills: Sequence[SkillDefinition] | None = None,
    manifest_path: str | os.PathLike[str] | None = None,
) -> SkillDefinition:
    """执行前守卫：允许时返回技能定义，否则抛 :class:`SkillExecutionBlocked`。"""
    decision = resolve_skill_for_execution(
        skill_ref,
        available_capabilities=available_capabilities,
        project_role=project_role,
        skills=skills,
        manifest_path=manifest_path,
    )
    if not decision.executable or decision.skill is None:
        raise SkillExecutionBlocked(decision.skill_ref, decision.reason)
    return decision.skill


async def resolve_skill_for_execution_async(
    db: Any,
    skill_ref: str,
    *,
    project_role: str | None = None,
    manifest_path: str | os.PathLike[str] | None = None,
    skills: Sequence[SkillDefinition] | None = None,
) -> SkillExecutionDecision:
    """带 DB 的统一能力发现版本执行解析（等价于注入 discover_capabilities）。"""
    if db is not None:
        from app.services.campaigns.capabilities import discover_capabilities

        capabilities = await discover_capabilities(db)
    else:
        capabilities = _static_virtual_capabilities()
    return resolve_skill_for_execution(
        skill_ref,
        available_capabilities=capabilities,
        project_role=project_role,
        skills=skills,
        manifest_path=manifest_path,
    )


__all__ = [
    "ALL_ROLES_MARKER",
    "DEFAULT_SKILLS_MANIFEST_PATH",
    "DEFAULT_SKILL_LIMIT",
    "DIAGNOSTIC_DUPLICATE_SKILL_REF",
    "DIAGNOSTIC_INVALID_ENTRY",
    "DIAGNOSTIC_INVALID_FIELDS",
    "DIAGNOSTIC_INVALID_ROLES",
    "DIAGNOSTIC_INVALID_SKILL_REF",
    "DIAGNOSTIC_INVALID_STATE",
    "DIAGNOSTIC_MANIFEST_INVALID",
    "DIAGNOSTIC_MANIFEST_UNREADABLE",
    "DIAGNOSTIC_MISSING_SIGNATURE",
    "DIAGNOSTIC_SIGNATURE_MISMATCH",
    "DIAGNOSTIC_UNPINNED_REQUIREMENT",
    "EXECUTION_OK",
    "MAX_SKILL_CURSOR",
    "MAX_SKILL_LIMIT",
    "MAX_SKILL_PAGINATION_RAW_LENGTH",
    "PROJECT_ROLES",
    "REASON_REQUIREMENTS_NOT_SATISFIED",
    "REASON_REVOKED",
    "REASON_ROLE_NOT_ALLOWED",
    "REASON_SKILL_NOT_FOUND",
    "SKILLS_MANIFEST_ENV_VAR",
    "SKILL_PROJECTION_AVAILABLE",
    "SKILL_PROJECTION_REVOKED",
    "SKILL_PROJECTION_UNAVAILABLE",
    "SKILL_STATE_ACTIVE",
    "SKILL_STATE_REVOKED",
    "SignedSkillLoadResult",
    "SkillDefinition",
    "SkillDiagnostic",
    "SkillExecutionBlocked",
    "SkillExecutionDecision",
    "assert_skill_executable",
    "compute_skill_signature",
    "filter_skill_query",
    "filter_visible_skills",
    "is_pinned_requirement",
    "is_skill_executable",
    "is_skill_visible",
    "list_campaign_skills",
    "load_signed_skills",
    "parse_requirement",
    "parse_skill_cursor",
    "parse_skill_limit",
    "parse_skill_pagination",
    "project_skill_state",
    "resolve_skill_for_execution",
    "resolve_skill_for_execution_async",
    "skills_manifest_path",
]
