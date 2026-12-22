"""项目推理策略发布与路由预览（DEV12 / 设计 v2.0 推理专篇 DD02）。

职责边界：

* ``publish_model_policy``：按项目版本乐观并发（``If-Match``）追加不可变策略
  版本；只接受 ``internal_only`` / ``external=false`` / 空外发类别；发布前复核
  部署目录（存在、active、内网驻留与内网端点、项目可见）与授权引用
  （本项目 Campaign 的 CampaignGrant 存在、未撤销、未过期）。旧版本只读保留。
* ``route_preview``：只读路由预览；不写业务记录、不调用外部/供应商、不预留
  费用。任何撤权（grant 撤销/过期）、策略非内网、偏好不在允许范围或候选部署
  不可用时显式返回 ``block``；撤权后零外发。候选排空或无并发槽时返回 ``queue``。

HTTP 权限校验由路由层在幂等装饰器前完成（见 ``api/v1/research_inference.py``）；
本模块不发起任何网络请求，也不导入 HTTP 客户端。
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.time import utcnow
from app.models.campaigns import Campaign, CampaignGrant
from app.models.inference_policy import InferenceAttempt, ModelPolicyVersion
from app.models.platform import ModelDeployment
from app.services.campaigns.policy import canonical_json
from app.services.inference.internal import validate_internal_residency

# ---------------------------------------------------------------------------
# 常量与原因码
# ---------------------------------------------------------------------------

POLICY_MODE_INTERNAL_ONLY = "internal_only"
POLICY_STATE_PUBLISHED = "published"
ALLOWED_CURRENCIES: tuple[str, ...] = ("CNY", "USD")
DEFAULT_CURRENCY = "CNY"
ALLOWED_ID_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")

DECISION_ALLOW = "allow"
DECISION_BLOCK = "block"
DECISION_QUEUE = "queue"
ROUTE_ALLOW_REASON = "policy_match"

REASON_STALE_POLICY_VERSION = "STALE_POLICY_VERSION"
REASON_POLICY_NOT_FOUND = "POLICY_NOT_FOUND"
REASON_INVALID_POLICY = "INVALID_POLICY"
REASON_INVALID_PREVIEW = "INVALID_PREVIEW_REQUEST"
REASON_EXTERNAL_NOT_ALLOWED = "EXTERNAL_NOT_ALLOWED"
REASON_PREFERENCE_NOT_ALLOWED = "PREFERENCE_NOT_ALLOWED"
REASON_NO_COMPATIBLE_DEPLOYMENT = "NO_COMPATIBLE_DEPLOYMENT"
REASON_DEPLOYMENT_NOT_FOUND = "DEPLOYMENT_NOT_FOUND"
REASON_DEPLOYMENT_UNAVAILABLE = "DEPLOYMENT_UNAVAILABLE"
REASON_DEPLOYMENT_NOT_ALLOWED = "DEPLOYMENT_NOT_ALLOWED"
REASON_DEPLOYMENT_DRAINING = "DEPLOYMENT_DRAINING"
REASON_NO_AVAILABLE_CONCURRENCY = "NO_AVAILABLE_CONCURRENCY"
REASON_GRANT_INVALID = "GRANT_INVALID"
REASON_GRANT_REVOKED = "GRANT_REVOKED"
REASON_GRANT_EXPIRED = "GRANT_EXPIRED"

_AUTO_PREFERENCES = frozenset({"auto", "default"})

_INTERNAL_HOST_SUFFIXES: tuple[str, ...] = (
    ".internal",
    ".local",
    ".svc",
    ".svc.cluster.local",
    ".cluster.local",
)
_IPV4_INTERNAL_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_INTERNAL_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("fc00::/7"),
)
_NUMERIC_ALIAS_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_FORBIDDEN_PROVIDER_TOKENS: tuple[str, ...] = (
    "external",
    "hybrid",
    "public",
    "cloud",
    "remote",
    "internet",
    "third",
)
_POLICY_FIELDS: tuple[str, ...] = (
    "mode",
    "external",
    "allowed",
    "preferred",
    "outbound_classes",
    "currency",
    "limit_minor",
    "grant_ref",
)
_PREVIEW_FIELDS: tuple[str, ...] = (
    "context_ref",
    "role_ref",
    "policy_version",
    "preference",
)


# ---------------------------------------------------------------------------
# 异常与结果对象
# ---------------------------------------------------------------------------


class PolicyServiceError(ValueError):
    """策略/预览服务层拒绝（路由层按 ``status_code`` 映射为 HTTP 错误）。"""

    def __init__(
        self,
        reason: str,
        message: str | None = None,
        *,
        fields: tuple[str, ...] | list[str] = (),
        status_code: int = 422,
    ) -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or reason
        self.fields = tuple(fields)
        self.status_code = status_code


class PolicyValidationError(PolicyServiceError):
    """字段/目标校验失败（HTTP 422）。"""

    def __init__(
        self,
        reason: str,
        message: str | None = None,
        *,
        fields: tuple[str, ...] | list[str] = (),
    ) -> None:
        super().__init__(reason, message, fields=fields, status_code=422)


class PolicyConflictError(PolicyServiceError):
    """版本并发冲突（HTTP 409）。"""

    def __init__(
        self,
        reason: str,
        message: str | None = None,
        *,
        fields: tuple[str, ...] | list[str] = (),
    ) -> None:
        super().__init__(reason, message, fields=fields, status_code=409)


class _ResultMixin:
    """同时支持属性访问与 ``result["field"]`` 读取。"""

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:  # pragma: no cover - 防御性
            raise KeyError(key) from exc

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(frozen=True)
class PublishedPolicy(_ResultMixin):
    """策略发布回执。"""

    policy_version: int
    state: str
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {"policy_version": self.policy_version, "state": self.state}


@dataclass(frozen=True)
class RoutePreviewDecision(_ResultMixin):
    """路由预览决策（字段与契约 ``routePreview`` data 一致）。"""

    decision: str
    deployment: str | None
    reason: str
    estimated_minor: int
    currency: str
    policy_version: int

    def to_dict(self) -> dict[str, Any]:
        return {item.name: getattr(self, item.name) for item in fields(self)}


# ---------------------------------------------------------------------------
# 纯函数校验辅助
# ---------------------------------------------------------------------------


def _payload_to_mapping(payload: Any, reason: str) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        dumped = payload.model_dump()
        if isinstance(dumped, dict):
            return dumped
    if isinstance(payload, Mapping):
        return dict(payload)
    raise PolicyValidationError(reason, "请求体格式非法")


def validate_policy_payload(payload: Any) -> dict[str, Any]:
    """严格校验策略请求内容并返回规范化字典。"""
    data = _payload_to_mapping(payload, REASON_INVALID_POLICY)
    errors: list[str] = []
    for key in _POLICY_FIELDS:
        if key not in data:
            errors.append(key)
    for key in sorted(set(data) - set(_POLICY_FIELDS)):
        errors.append(key)

    mode = data.get("mode")
    if mode != POLICY_MODE_INTERNAL_ONLY:
        errors.append("mode")

    external = data.get("external")
    if external is not False:
        errors.append("external")

    outbound = data.get("outbound_classes")
    if not isinstance(outbound, list) or len(outbound) != 0:
        errors.append("outbound_classes")

    allowed = data.get("allowed")
    allowed_valid = False
    if not isinstance(allowed, list) or len(allowed) == 0:
        errors.append("allowed")
    else:
        allowed_valid = True
        seen: set[str] = set()
        for item in allowed:
            if (
                not isinstance(item, str)
                or not ALLOWED_ID_PATTERN.match(item)
                or item in seen
            ):
                allowed_valid = False
                errors.append("allowed")
                break
            seen.add(item)

    preferred = data.get("preferred")
    if not isinstance(preferred, str) or not ALLOWED_ID_PATTERN.match(preferred):
        errors.append("preferred")
    elif allowed_valid and preferred not in allowed:
        errors.append("preferred")

    currency = data.get("currency")
    if currency not in ALLOWED_CURRENCIES:
        errors.append("currency")

    limit_minor = data.get("limit_minor")
    if (
        isinstance(limit_minor, bool)
        or not isinstance(limit_minor, int)
        or limit_minor < 0
    ):
        errors.append("limit_minor")

    grant_ref = data.get("grant_ref")
    if not isinstance(grant_ref, str) or not grant_ref.strip():
        errors.append("grant_ref")

    if errors:
        unique_fields = list(dict.fromkeys(errors))
        raise PolicyValidationError(
            REASON_INVALID_POLICY,
            "策略字段非法: " + ", ".join(unique_fields),
            fields=unique_fields,
        )

    return {
        "mode": POLICY_MODE_INTERNAL_ONLY,
        "external": False,
        "allowed": list(allowed),
        "preferred": preferred,
        "outbound_classes": [],
        "currency": currency,
        "limit_minor": int(limit_minor),
        "grant_ref": grant_ref,
    }


def _validate_preview_payload(payload: Any) -> dict[str, Any]:
    data = _payload_to_mapping(payload, REASON_INVALID_PREVIEW)
    errors: list[str] = []
    for key in _PREVIEW_FIELDS:
        if key not in data:
            errors.append(key)
    for key in sorted(set(data) - set(_PREVIEW_FIELDS)):
        errors.append(key)
    for key in ("context_ref", "role_ref", "preference"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(key)
    policy_version = data.get("policy_version")
    if (
        isinstance(policy_version, bool)
        or not isinstance(policy_version, int)
        or policy_version < 0
    ):
        errors.append("policy_version")
    if errors:
        unique_fields = list(dict.fromkeys(errors))
        raise PolicyValidationError(
            REASON_INVALID_PREVIEW,
            "预览字段非法: " + ", ".join(unique_fields),
            fields=unique_fields,
        )
    return data


def parse_if_match(header: Any) -> int:
    """解析 ``If-Match``（纯数字或双引号包裹的数字）；失配抛 409 冲突。"""
    if header is None:
        raise PolicyConflictError(
            REASON_STALE_POLICY_VERSION,
            "缺少 If-Match 版本",
            fields=("If-Match",),
        )
    raw = str(header).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1].strip()
    if not re.fullmatch(r"[0-9]+", raw):
        raise PolicyConflictError(
            REASON_STALE_POLICY_VERSION,
            "If-Match 版本非法",
            fields=("If-Match",),
        )
    return int(raw)


def compute_policy_digest(data: Mapping[str, Any]) -> str:
    """规范化策略内容摘要（sha256，键排序、保留允许列表顺序）。"""
    payload = {
        "mode": data["mode"],
        "external": data["external"],
        "allowed": list(data["allowed"]),
        "preferred": data["preferred"],
        "outbound_classes": list(data["outbound_classes"]),
        "currency": data["currency"],
        "limit_minor": int(data["limit_minor"]),
        "grant_ref": data["grant_ref"],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _ip_is_internal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _IPV4_INTERNAL_NETWORKS)
    if ip.ipv4_mapped is not None:
        return False
    return ip.is_loopback or any(ip in network for network in _IPV6_INTERNAL_NETWORKS)


def endpoint_is_internal(url: Any) -> bool:
    """纯语法判断端点是否为内网地址（不做 DNS 解析，不发起网络请求）。"""
    if not isinstance(url, str) or not url.strip():
        return False
    raw = url.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in raw) or "\\" in raw:
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    if parsed.query or parsed.fragment or "?" in raw or "#" in raw:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    host = parsed.hostname
    if not host:
        return False
    host = host.lower().rstrip(".")
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        return _ip_is_internal(ip)
    labels = host.split(".")
    if all(_NUMERIC_ALIAS_LABEL_RE.match(label) for label in labels):
        return False
    if len(labels) == 1 and (
        labels[0][:1].isdigit() or labels[0].lower().startswith("0x")
    ):
        return False
    if host == "localhost":
        return True
    if len(labels) == 1:
        return True
    return any(host.endswith(suffix) for suffix in _INTERNAL_HOST_SUFFIXES)


def deployment_internal_violation(deployment: ModelDeployment) -> str | None:
    """返回部署越过内网边界的原因码；合法内部部署返回 ``None``。"""
    try:
        validate_internal_residency(str(deployment.residency))
    except Exception:  # noqa: BLE001 - 任意非法驻留均按外发拒绝
        return REASON_EXTERNAL_NOT_ALLOWED
    provider = str(deployment.provider_ref or "").lower()
    if any(token in provider for token in _FORBIDDEN_PROVIDER_TOKENS):
        return REASON_EXTERNAL_NOT_ALLOWED
    if not endpoint_is_internal(deployment.endpoint_ref):
        return REASON_EXTERNAL_NOT_ALLOWED
    return None


def policy_is_internal_only(policy: ModelPolicyVersion) -> bool:
    return (
        policy.mode == POLICY_MODE_INTERNAL_ONLY
        and policy.external is False
        and isinstance(policy.outbound_classes, list)
        and len(policy.outbound_classes) == 0
    )


def grant_invalid_reason(
    grant: CampaignGrant | None,
    *,
    expired_reason: str = REASON_GRANT_INVALID,
    now: Any = None,
) -> str | None:
    """复核授权引用：不存在/跨项目、已撤销或已过期均拒绝。"""
    if grant is None:
        return REASON_GRANT_INVALID
    if grant.revoked_at is not None:
        return REASON_GRANT_REVOKED
    if grant.expires_at is not None:
        current = now or utcnow()
        if grant.expires_at <= current:
            return expired_reason
    return None


# ---------------------------------------------------------------------------
# 数据读取辅助（供本模块与 ledger 复用）
# ---------------------------------------------------------------------------


async def load_latest_policy(
    db: AsyncSession,
    project_id: str,
    *,
    currency: str | None = None,
    for_update: bool = False,
) -> ModelPolicyVersion | None:
    stmt = select(ModelPolicyVersion).where(
        ModelPolicyVersion.project_id == str(project_id)
    )
    if currency is not None:
        stmt = stmt.where(ModelPolicyVersion.currency == currency)
    stmt = stmt.order_by(ModelPolicyVersion.version.desc()).limit(1)
    if for_update:
        stmt = stmt.with_for_update()
    result = await db.execute(stmt.execution_options(populate_existing=True))
    return result.scalar_one_or_none()


async def load_policy_version(
    db: AsyncSession,
    project_id: str,
    version: int,
) -> ModelPolicyVersion | None:
    result = await db.execute(
        select(ModelPolicyVersion)
        .where(
            ModelPolicyVersion.project_id == str(project_id),
            ModelPolicyVersion.version == int(version),
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def load_project_grant(
    db: AsyncSession,
    project_id: str,
    grant_ref: str,
) -> CampaignGrant | None:
    result = await db.execute(
        select(CampaignGrant)
        .join(Campaign, Campaign.id == CampaignGrant.campaign_id)
        .where(
            CampaignGrant.id == str(grant_ref),
            Campaign.project_id == str(project_id),
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def load_deployment(
    db: AsyncSession,
    deployment_id: str,
) -> ModelDeployment | None:
    result = await db.execute(
        select(ModelDeployment)
        .where(ModelDeployment.deployment_id == str(deployment_id))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _active_reserved_count(db: AsyncSession, deployment_id: str) -> int:
    result = await db.execute(
        select(func.count())
        .select_from(InferenceAttempt)
        .where(
            InferenceAttempt.deployment_id == str(deployment_id),
            InferenceAttempt.status == "reserved",
        )
    )
    return int(result.scalar_one())


# ---------------------------------------------------------------------------
# 策略发布
# ---------------------------------------------------------------------------


async def publish_model_policy(
    db: AsyncSession,
    *,
    project_id: str,
    actor_id: str,
    payload: Any,
    if_match_header: Any,
) -> PublishedPolicy:
    """追加发布项目策略版本并返回 ``{policy_version, state}``。

    校验失败不产生任何写入；旧版本保留只读。成功时提交当前事务。
    """
    data = validate_policy_payload(payload)
    expected_version = parse_if_match(if_match_header)

    latest = await load_latest_policy(db, project_id, for_update=True)
    current_version = int(latest.version) if latest is not None else 0
    if expected_version != current_version:
        raise PolicyConflictError(
            REASON_STALE_POLICY_VERSION,
            f"If-Match 版本已过期（当前 {current_version}）",
            fields=("If-Match",),
        )

    for deployment_id in data["allowed"]:
        deployment = await load_deployment(db, deployment_id)
        if deployment is None:
            raise PolicyValidationError(
                REASON_DEPLOYMENT_NOT_FOUND,
                f"部署未登记: {deployment_id}",
                fields=("allowed",),
            )
        if (
            deployment.project_id is not None
            and str(deployment.project_id) != str(project_id)
        ):
            raise PolicyValidationError(
                REASON_DEPLOYMENT_NOT_ALLOWED,
                f"部署不属于本项目: {deployment_id}",
                fields=("allowed",),
            )
        if str(deployment.status) != "active":
            raise PolicyValidationError(
                REASON_DEPLOYMENT_UNAVAILABLE,
                f"部署当前不可用于新策略: {deployment_id}",
                fields=("allowed",),
            )
        violation = deployment_internal_violation(deployment)
        if violation is not None:
            raise PolicyValidationError(
                violation,
                f"部署越过内网边界: {deployment_id}",
                fields=("allowed",),
            )

    grant = await load_project_grant(db, project_id, data["grant_ref"])
    grant_reason = grant_invalid_reason(grant, expired_reason=REASON_GRANT_EXPIRED)
    if grant_reason is not None:
        raise PolicyValidationError(
            grant_reason,
            f"授权引用无效: {data['grant_ref']}",
            fields=("grant_ref",),
        )

    new_version = current_version + 1
    digest = compute_policy_digest(data)
    row = ModelPolicyVersion(
        project_id=str(project_id),
        version=new_version,
        mode=data["mode"],
        external=False,
        allowed=list(data["allowed"]),
        preferred=data["preferred"],
        outbound_classes=[],
        currency=data["currency"],
        limit_minor=data["limit_minor"],
        grant_ref=data["grant_ref"],
        state=POLICY_STATE_PUBLISHED,
        actor_id=str(actor_id),
        digest=digest,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise PolicyConflictError(
            REASON_STALE_POLICY_VERSION,
            "策略版本并发冲突",
            fields=("If-Match",),
        ) from exc
    return PublishedPolicy(
        policy_version=new_version,
        state=POLICY_STATE_PUBLISHED,
        digest=digest,
    )


# ---------------------------------------------------------------------------
# 路由预览（只读）
# ---------------------------------------------------------------------------


def _block(
    reason: str,
    *,
    currency: str,
    policy_version: int,
) -> RoutePreviewDecision:
    return RoutePreviewDecision(
        decision=DECISION_BLOCK,
        deployment=None,
        reason=reason,
        estimated_minor=0,
        currency=currency or DEFAULT_CURRENCY,
        policy_version=int(policy_version),
    )


async def route_preview(
    db: AsyncSession,
    *,
    project_id: str,
    payload: Any,
) -> RoutePreviewDecision:
    """只读路由预览：不写策略/账本、不发请求、不预留费用。"""
    data = _validate_preview_payload(payload)
    requested_version = int(data["policy_version"])
    preference = str(data["preference"])

    latest = await load_latest_policy(db, project_id)
    if latest is None:
        return _block(
            REASON_POLICY_NOT_FOUND,
            currency=DEFAULT_CURRENCY,
            policy_version=requested_version,
        )
    policy = await load_policy_version(db, project_id, requested_version)
    if policy is None:
        return _block(
            REASON_POLICY_NOT_FOUND,
            currency=str(latest.currency or DEFAULT_CURRENCY),
            policy_version=requested_version,
        )
    if int(policy.version) != int(latest.version):
        return _block(
            REASON_STALE_POLICY_VERSION,
            currency=str(policy.currency or DEFAULT_CURRENCY),
            policy_version=requested_version,
        )
    policy_version = int(policy.version)
    currency = str(policy.currency or DEFAULT_CURRENCY)
    if not policy_is_internal_only(policy):
        return _block(
            REASON_EXTERNAL_NOT_ALLOWED,
            currency=currency,
            policy_version=policy_version,
        )

    grant = await load_project_grant(db, project_id, str(policy.grant_ref))
    grant_reason = grant_invalid_reason(grant, expired_reason=REASON_GRANT_INVALID)
    if grant_reason is not None:
        return _block(
            grant_reason,
            currency=currency,
            policy_version=policy_version,
        )

    # 重新校验当前策略内容（不能只依赖发布接口）：历史/预置/直接持久化的行
    # 也可能出现 preferred 不在 allowed、allowed 含非法项等情况。校验不通过时
    # 显式 block，绝不把未在当前允许集合内的部署纳入候选。
    raw_allowed = policy.allowed
    allowed: list[str] = []
    policy_valid = isinstance(raw_allowed, list) and len(raw_allowed) > 0
    if policy_valid:
        for item in raw_allowed:
            if (
                not isinstance(item, str)
                or not ALLOWED_ID_PATTERN.match(item)
                or item in allowed
            ):
                policy_valid = False
                break
            allowed.append(item)
    preferred = policy.preferred
    if not isinstance(preferred, str) or preferred not in allowed:
        policy_valid = False
    if not policy_valid:
        return _block(
            REASON_INVALID_POLICY,
            currency=currency,
            policy_version=policy_version,
        )

    strict = preference not in _AUTO_PREFERENCES
    if strict:
        if preference not in allowed:
            return _block(
                REASON_PREFERENCE_NOT_ALLOWED,
                currency=currency,
                policy_version=policy_version,
            )
        ordered_candidates = [preference]
    else:
        # 自动模式只在当前 allowed 集合内排序：preferred 优先，其余按策略顺序。
        ordered_candidates = [preferred, *(item for item in allowed if item != preferred)]

    queue_candidate: str | None = None
    queue_reason: str | None = None
    for deployment_id in ordered_candidates:
        deployment = await load_deployment(db, deployment_id)
        if deployment is None:
            continue
        if (
            deployment.project_id is not None
            and str(deployment.project_id) != str(project_id)
        ):
            continue
        if deployment_internal_violation(deployment) is not None:
            continue
        status = str(deployment.status or "")
        if status == "active":
            capacity = int(deployment.concurrency or 0)
            has_slot = False
            if capacity > 0:
                active_count = await _active_reserved_count(
                    db, str(deployment.deployment_id)
                )
                has_slot = active_count < capacity
            if has_slot:
                return RoutePreviewDecision(
                    decision=DECISION_ALLOW,
                    deployment=str(deployment.deployment_id),
                    reason=ROUTE_ALLOW_REASON,
                    estimated_minor=0,
                    currency=currency,
                    policy_version=policy_version,
                )
            if queue_candidate is None:
                queue_candidate = str(deployment.deployment_id)
                queue_reason = REASON_NO_AVAILABLE_CONCURRENCY
            if strict:
                break
            continue
        if status == "draining":
            if queue_candidate is None:
                queue_candidate = str(deployment.deployment_id)
                queue_reason = REASON_DEPLOYMENT_DRAINING
            if strict:
                break
            continue
        # disabled / drained 等其它状态：不参与路由，继续看下一个候选。

    if queue_candidate is not None:
        return RoutePreviewDecision(
            decision=DECISION_QUEUE,
            deployment=queue_candidate,
            reason=queue_reason or REASON_NO_AVAILABLE_CONCURRENCY,
            estimated_minor=0,
            currency=currency,
            policy_version=policy_version,
        )
    return _block(
        REASON_NO_COMPATIBLE_DEPLOYMENT,
        currency=currency,
        policy_version=policy_version,
    )


__all__ = [
    "ALLOWED_CURRENCIES",
    "ALLOWED_ID_PATTERN",
    "DECISION_ALLOW",
    "DECISION_BLOCK",
    "DECISION_QUEUE",
    "DEFAULT_CURRENCY",
    "POLICY_MODE_INTERNAL_ONLY",
    "POLICY_STATE_PUBLISHED",
    "PolicyConflictError",
    "PolicyServiceError",
    "PolicyValidationError",
    "PublishedPolicy",
    "REASON_DEPLOYMENT_DRAINING",
    "REASON_DEPLOYMENT_NOT_ALLOWED",
    "REASON_DEPLOYMENT_NOT_FOUND",
    "REASON_DEPLOYMENT_UNAVAILABLE",
    "REASON_EXTERNAL_NOT_ALLOWED",
    "REASON_GRANT_EXPIRED",
    "REASON_GRANT_INVALID",
    "REASON_GRANT_REVOKED",
    "REASON_INVALID_POLICY",
    "REASON_INVALID_PREVIEW",
    "REASON_NO_AVAILABLE_CONCURRENCY",
    "REASON_NO_COMPATIBLE_DEPLOYMENT",
    "REASON_POLICY_NOT_FOUND",
    "REASON_PREFERENCE_NOT_ALLOWED",
    "REASON_STALE_POLICY_VERSION",
    "ROUTE_ALLOW_REASON",
    "RoutePreviewDecision",
    "compute_policy_digest",
    "deployment_internal_violation",
    "endpoint_is_internal",
    "grant_invalid_reason",
    "load_deployment",
    "load_latest_policy",
    "load_policy_version",
    "load_project_grant",
    "parse_if_match",
    "policy_is_internal_only",
    "publish_model_policy",
    "route_preview",
    "validate_policy_payload",
]
