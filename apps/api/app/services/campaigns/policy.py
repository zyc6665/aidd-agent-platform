"""Campaign 策略与预算校验（DD01，纯函数，不依赖数据库）。

这里只放可在单测中直接调用的确定性逻辑：范围摘要规范化、授权范围覆盖判断、
预算限额的基本合法性检查。涉及数据库行锁与账户余额的检查由命令服务在同一事务内完成。

口径约定：除 :data:`NON_SEMANTIC_SCOPE_FIELDS` 中显式声明的展示/追踪元数据外，
scope 的所有字段都视为授权语义字段，参与摘要与覆盖判断，因此新增语义字段会自动
被摘要捕获，不会出现「摘要未变但范围已漂移」的漏检。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

#: 授权范围中已知的语义字段（供上层对齐；摘要对全部非元数据字段敏感）。
SCOPE_DIGEST_FIELDS: tuple[str, ...] = (
    "project_id",
    "campaign_id",
    "revision",
    "input_refs",
    "tool_versions",
    "allowed_actions",
    "derivation_limits",
)

#: 明确不参与授权语义的元数据字段：展示文案、时间戳与请求/追踪标识等。
#: 这些字段不进入摘要，也不参与覆盖判断，且允许出现在 scope 中。
NON_SEMANTIC_SCOPE_FIELDS: tuple[str, ...] = (
    "display_name",
    "description",
    "created_at",
    "updated_at",
    "request_id",
    "trace_id",
    "idempotency_key",
)

#: 授权范围必须提供的字段。
REQUIRED_SCOPE_FIELDS: tuple[str, ...] = ("project_id", "input_refs", "tool_versions")


class PolicyViolationError(ValueError):
    """策略校验失败（上层按语义映射 422/409）。"""

    def __init__(self, reason: str, fields: Sequence[str] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fields = tuple(fields or ())


def canonical_json(value: Any) -> str:
    """稳定序列化：键排序、无多余空白，保证跨请求可复现。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _semantic_fields(scope: Mapping[str, Any]) -> dict[str, Any]:
    """提取授权语义字段：排除 :data:`NON_SEMANTIC_SCOPE_FIELDS` 中的元数据。"""
    return {
        key: value
        for key, value in scope.items()
        if key not in NON_SEMANTIC_SCOPE_FIELDS
    }


def unknown_scope_fields(scope: Mapping[str, Any]) -> list[str]:
    """返回未知字段名（既不在已知语义字段中，也不在非语义字段清单中）。"""
    allowed = set(SCOPE_DIGEST_FIELDS) | set(NON_SEMANTIC_SCOPE_FIELDS)
    return [key for key in scope if key not in allowed]


def _ensure_known_scope_fields(scope: Mapping[str, Any]) -> None:
    """未知字段直接拒绝：不在语义字段表也不在非语义字段清单中的一律报错。"""
    unknown = unknown_scope_fields(scope)
    if unknown:
        raise PolicyViolationError("UNKNOWN_SCOPE_FIELDS", unknown)


def scope_digest(scope: Mapping[str, Any]) -> str:
    """计算授权范围摘要（sha256 十六进制）。

    对全部授权语义字段做规范序列化（键排序、无多余空白），不纳入展示文案、
    请求时间与临时链接等非语义字段；任何语义字段变化都会改变摘要。入口先校验
    未知字段，存在未知字段时抛出 :class:`PolicyViolationError`。
    """
    _ensure_known_scope_fields(scope)
    payload = _semantic_fields(scope)
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _is_blank(value: Any) -> bool:
    """判断必填字段值是否为空：``None``、空串/纯空白串、空列表、空字典。"""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _missing_required_fields(scope: Mapping[str, Any]) -> list[str]:
    """返回缺失或为空的必需字段名列表（空列表表示满足完整性要求）。"""
    return [
        key
        for key in REQUIRED_SCOPE_FIELDS
        if key not in scope or _is_blank(scope.get(key))
    ]


def _ensure_complete_scopes(
    grant_scope: Mapping[str, Any],
    requested_scope: Mapping[str, Any],
) -> None:
    """要求授权侧与请求侧都必须提供完整的必需字段，否则拒绝比较。"""
    missing: list[str] = []
    for scope in (grant_scope, requested_scope):
        for key in _missing_required_fields(scope):
            if key not in missing:
                missing.append(key)
    if missing:
        raise PolicyViolationError("INCOMPLETE_SCOPE", missing)


def validate_scope(scope: Mapping[str, Any]) -> list[str]:
    """校验授权范围。

    未知字段（不在 ``SCOPE_DIGEST_FIELDS`` 且不在 ``NON_SEMANTIC_SCOPE_FIELDS``）
    直接拒绝并抛出 :class:`PolicyViolationError`；其余情况返回缺失或为空的必需
    字段名列表（空列表表示通过）。非语义字段允许存在但被忽略。
    """
    _ensure_known_scope_fields(scope)
    return _missing_required_fields(scope)


def validate_budget_limit(budget_limit: float) -> None:
    """预算上限必须为非负有限数；无费用上界的计划不能自动执行。"""
    if not math.isfinite(budget_limit) or budget_limit < 0:
        raise PolicyViolationError("INVALID_BUDGET_LIMIT", ("budget_limit",))


def scope_covers(grant_scope: Mapping[str, Any], requested_scope: Mapping[str, Any]) -> bool:
    """判断已有授权范围是否覆盖新请求范围（逐字段比较）。

    **缺失即不放行（不能证明覆盖）**：无法证明被已有授权覆盖的字段一律视为未覆盖。
    校验与比较顺序如下：

    1. 任一入参含未知字段（不在 ``SCOPE_DIGEST_FIELDS`` 且不在
       ``NON_SEMANTIC_SCOPE_FIELDS``）时抛出 :class:`PolicyViolationError`
       （``UNKNOWN_SCOPE_FIELDS``）；
    2. grant_scope 与 requested_scope 双方都必须提供完整的
       ``REQUIRED_SCOPE_FIELDS``（``project_id`` / ``input_refs`` /
       ``tool_versions``）且非空（``None``、``""``、``[]``、``{}`` 视为缺失），
       任一缺失即抛出 :class:`PolicyViolationError`（``INCOMPLETE_SCOPE``），
       不允许放行不完整或空范围；
    3. 非语义元数据字段在两侧都忽略；
    4. 对所有语义字段逐项判断：两侧都未提供则跳过；requested 省略但 grant 带有该
       限制时返回 False（不能默默放宽准入）；requested 提供而 grant 未授予时返回
       False；两侧都为列表/元组/集合时按子集判断（``requested ⊆ grant``），
       其余按相等判断。
    """
    _ensure_known_scope_fields(grant_scope)
    _ensure_known_scope_fields(requested_scope)
    _ensure_complete_scopes(grant_scope, requested_scope)

    semantic_keys: list[str] = list(SCOPE_DIGEST_FIELDS)
    for scope in (grant_scope, requested_scope):
        for key in scope:
            if key not in NON_SEMANTIC_SCOPE_FIELDS and key not in semantic_keys:
                semantic_keys.append(key)

    for key in semantic_keys:
        granted_present = key in grant_scope
        requested_present = key in requested_scope
        if not granted_present and not requested_present:
            continue
        if not requested_present:
            # grant 带有该限制而 requested 省略：缺失即不放行，不能默默放宽。
            return False
        if not granted_present:
            # requested 新增而 grant 未授予。
            return False
        granted = grant_scope[key]
        requested = requested_scope[key]
        if isinstance(granted, (list, tuple, set)) and isinstance(requested, (list, tuple, set)):
            if not set(requested).issubset(set(granted)):
                return False
        elif granted != requested:
            return False
    return True


def required_authorization(
    previous_revision: Mapping[str, Any],
    next_revision: Mapping[str, Any],
) -> bool:
    """判断新修订是否需要研究员明确确认。

    仅调整偏好、收紧已有筛选阈值且不引入新计算时无需重新授权；
    放宽硬约束、修改目标或增加数据范围需要明确确认。
    """
    if previous_revision.get("goal") != next_revision.get("goal"):
        return True
    if next_revision.get("hard") != previous_revision.get("hard"):
        return True
    old_inputs = set(previous_revision.get("input_refs") or ())
    new_inputs = set(next_revision.get("input_refs") or ())
    if not new_inputs.issubset(old_inputs):
        return True
    return bool(next_revision.get("requires_new_compute"))


__all__ = [
    "NON_SEMANTIC_SCOPE_FIELDS",
    "PolicyViolationError",
    "REQUIRED_SCOPE_FIELDS",
    "SCOPE_DIGEST_FIELDS",
    "canonical_json",
    "required_authorization",
    "scope_covers",
    "scope_digest",
    "unknown_scope_fields",
    "validate_budget_limit",
    "validate_scope",
]
