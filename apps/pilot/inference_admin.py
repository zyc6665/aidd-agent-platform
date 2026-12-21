"""独立研发试点（08_pilot）推理管理服务：供应商登记、部署登记与合成探测。

仅限获准的研发试点环境使用，对应 08_pilot 契约中的三个操作：

- ``providerRegister``   POST /api/v1/admin/model-providers
- ``deploymentCreate``   POST /api/v1/admin/model-providers/{provider}/deployments
- ``deploymentProbe``    POST /api/v1/admin/model-deployments/{d}/probes

隔离约束（必须保持）：

- 本模块属于独立试点目录 ``apps/pilot``，**禁止**被 ``apps/api`` 导入、
  挂载或打包进内网离线交付物；
- 仅使用内存状态，不连接数据库，不发起真实外网请求；
- 探测默认使用固定合成样例逻辑，也可注入 transport，但默认不提供任何
  网络传输；
- 凭据只接受 ``secretref:`` 逻辑引用，任何响应均不返回凭据或密钥。
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
)

# ---------------------------------------------------------------------------
# 契约常量（对齐 08_pilot/openapi.json 与 08_pilot/API.csv）
# ---------------------------------------------------------------------------
PROVIDER_REGISTER_OPERATION = "providerRegister"
PROVIDER_REGISTER_METHOD = "POST"
PROVIDER_REGISTER_PATH = "/api/v1/admin/model-providers"

DEPLOYMENT_CREATE_OPERATION = "deploymentCreate"
DEPLOYMENT_CREATE_METHOD = "POST"
DEPLOYMENT_CREATE_PATH = "/api/v1/admin/model-providers/{provider}/deployments"

DEPLOYMENT_PROBE_OPERATION = "deploymentProbe"
DEPLOYMENT_PROBE_METHOD = "POST"
DEPLOYMENT_PROBE_PATH = "/api/v1/admin/model-deployments/{d}/probes"

PILOT_OPERATIONS: tuple[dict[str, Any], ...] = (
    {
        "operationId": PROVIDER_REGISTER_OPERATION,
        "method": PROVIDER_REGISTER_METHOD,
        "path": PROVIDER_REGISTER_PATH,
        "x-tasks": "DEV11",
    },
    {
        "operationId": DEPLOYMENT_CREATE_OPERATION,
        "method": DEPLOYMENT_CREATE_METHOD,
        "path": DEPLOYMENT_CREATE_PATH,
        "x-tasks": "DEV11",
    },
    {
        "operationId": DEPLOYMENT_PROBE_OPERATION,
        "method": DEPLOYMENT_PROBE_METHOD,
        "path": DEPLOYMENT_PROBE_PATH,
        "x-tasks": "DEV11",
    },
)

IDENTIFIER_PATTERN = r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$"
HTTPS_BASE_URL_PATTERN = (
    r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._/-]*)?$"
)
CREDENTIAL_REF_PATTERN = r"^secretref:[a-zA-Z0-9_-]{1,64}$"

ADAPTER_KINDS: tuple[str, ...] = ("remote", "private", "local")
PILOT_CAPABILITIES: tuple[str, ...] = ("json", "tools", "stream", "vision", "code")
PROBE_FIXTURES: tuple[str, ...] = ("synthetic-v1",)

ProviderAdapterKind = Literal["remote", "private", "local"]
PilotCapability = Literal["json", "tools", "stream", "vision", "code"]
ProbeFixture = Literal["synthetic-v1"]

#: 合成探测固定支持的能力集合（synthetic-v1）；其余能力视为未验证。
SYNTHETIC_SUPPORTED_CAPABILITIES: tuple[str, ...] = ("json", "tools", "stream")

PROVIDER_STATUS_PENDING_PROBE = "pending_probe"
DEPLOYMENT_STATE_REGISTERED = "registered"
PROBE_STATE_VERIFIED = "verified"
PROBE_STATE_FAILED = "failed"


# ---------------------------------------------------------------------------
# 请求/响应契约模型（严格对齐 08_pilot/openapi.json，additionalProperties=false）
# ---------------------------------------------------------------------------
class ProviderRegisterRequest(BaseModel):
    """POST /api/v1/admin/model-providers 请求体。"""

    model_config = ConfigDict(extra="forbid")

    provider_id: StrictStr = Field(pattern=IDENTIFIER_PATTERN)
    adapter: ProviderAdapterKind
    base_url: StrictStr = Field(pattern=HTTPS_BASE_URL_PATTERN)
    credential_ref: StrictStr = Field(pattern=CREDENTIAL_REF_PATTERN)
    region_ref: StrictStr = Field(pattern=IDENTIFIER_PATTERN)
    terms_ref: StrictStr = Field(pattern=IDENTIFIER_PATTERN)


class ProviderRegisterData(BaseModel):
    """providerRegister 响应 data。"""

    model_config = ConfigDict(extra="forbid")

    provider_id: StrictStr = Field(min_length=1)
    provider_version: StrictInt = Field(ge=0)
    status: StrictStr = Field(min_length=1)


class ProviderRegisterResponse(BaseModel):
    """providerRegister 201 响应信封。"""

    model_config = ConfigDict(extra="forbid")

    code: StrictInt = Field(ge=0)
    message: StrictStr = Field(min_length=1)
    data: ProviderRegisterData
    requestId: StrictStr = Field(min_length=1)
    timestamp: StrictStr = Field(min_length=1)


class DeploymentCreateRequest(BaseModel):
    """POST /api/v1/admin/model-providers/{provider}/deployments 请求体。"""

    model_config = ConfigDict(extra="forbid")

    deployment_id: StrictStr = Field(pattern=IDENTIFIER_PATTERN)
    provider_version: StrictInt = Field(ge=1)
    model_ref: StrictStr = Field(min_length=1)
    capabilities: list[PilotCapability] = Field(min_length=1)
    price_ref: StrictStr = Field(min_length=1)
    max_parallel: StrictInt = Field(ge=1)
    context_limit: StrictInt = Field(ge=1)

    @field_validator("capabilities")
    @classmethod
    def _capabilities_unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("capabilities 不得重复")
        return value


class DeploymentCreateData(BaseModel):
    """deploymentCreate 响应 data。"""

    model_config = ConfigDict(extra="forbid")

    deployment_id: StrictStr = Field(min_length=1)
    version: StrictInt = Field(ge=0)
    state: StrictStr = Field(min_length=1)


class DeploymentCreateResponse(BaseModel):
    """deploymentCreate 201 响应信封。"""

    model_config = ConfigDict(extra="forbid")

    code: StrictInt = Field(ge=0)
    message: StrictStr = Field(min_length=1)
    data: DeploymentCreateData
    requestId: StrictStr = Field(min_length=1)
    timestamp: StrictStr = Field(min_length=1)


class DeploymentProbeRequest(BaseModel):
    """POST /api/v1/admin/model-deployments/{d}/probes 请求体。"""

    model_config = ConfigDict(extra="forbid")

    version: StrictInt = Field(ge=1)
    fixture: ProbeFixture


class DeploymentProbeData(BaseModel):
    """deploymentProbe 响应 data。"""

    model_config = ConfigDict(extra="forbid")

    probe_id: StrictStr = Field(min_length=1)
    state: StrictStr = Field(min_length=1)
    verified: list[StrictStr]


class DeploymentProbeResponse(BaseModel):
    """deploymentProbe 200 响应信封。"""

    model_config = ConfigDict(extra="forbid")

    code: StrictInt = Field(ge=0)
    message: StrictStr = Field(min_length=1)
    data: DeploymentProbeData
    requestId: StrictStr = Field(min_length=1)
    timestamp: StrictStr = Field(min_length=1)


class ErrorData(BaseModel):
    """错误响应 data（对齐 openapi Error）。"""

    model_config = ConfigDict(extra="forbid")

    reason: StrictStr = Field(min_length=1)
    fields: list[StrictStr] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    """错误响应信封。"""

    model_config = ConfigDict(extra="forbid")

    code: StrictInt = Field(ge=0)
    message: StrictStr = Field(min_length=1)
    data: ErrorData
    requestId: StrictStr = Field(min_length=1)
    timestamp: StrictStr = Field(min_length=1)


# ---------------------------------------------------------------------------
# 业务错误
# ---------------------------------------------------------------------------
class PilotAdminError(Exception):
    """试点管理业务错误基类（携带契约错误码与原因）。"""

    status_code = 400
    reason = "PILOT_ADMIN_ERROR"

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if reason is not None:
            self.reason = reason
        self.fields: list[str] = [field] if field else []


class PilotValidationError(PilotAdminError):
    status_code = 422
    reason = "VALIDATION_ERROR"


class PilotNotFoundError(PilotAdminError):
    status_code = 404
    reason = "NOT_FOUND"


class PilotConflictError(PilotAdminError):
    status_code = 409
    reason = "STALE_REVISION"


# ---------------------------------------------------------------------------
# 内存记录（不回显凭据）
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ProviderVersionRecord:
    """不可变供应商版本记录；credential_ref 仅逻辑引用，不进入响应。"""

    provider_id: str
    version: int
    adapter: str
    base_url: str
    credential_ref: str
    region_ref: str
    terms_ref: str
    status: str = PROVIDER_STATUS_PENDING_PROBE

    def matches(self, request: ProviderRegisterRequest) -> bool:
        return (
            self.adapter == request.adapter
            and self.base_url == request.base_url
            and self.credential_ref == request.credential_ref
            and self.region_ref == request.region_ref
            and self.terms_ref == request.terms_ref
        )

    def to_data(self) -> ProviderRegisterData:
        return ProviderRegisterData(
            provider_id=self.provider_id,
            provider_version=self.version,
            status=self.status,
        )


@dataclass(slots=True)
class DeploymentVersionRecord:
    """不可变部署版本记录（登记后仅能力探测结果单独记录）。"""

    deployment_id: str
    provider_id: str
    provider_version: int
    version: int
    model_ref: str
    capabilities: tuple[str, ...]
    price_ref: str
    max_parallel: int
    context_limit: int
    state: str = DEPLOYMENT_STATE_REGISTERED

    def matches(self, provider_id: str, request: DeploymentCreateRequest) -> bool:
        return (
            self.provider_id == provider_id
            and self.provider_version == request.provider_version
            and self.model_ref == request.model_ref
            and self.capabilities == tuple(request.capabilities)
            and self.price_ref == request.price_ref
            and self.max_parallel == request.max_parallel
            and self.context_limit == request.context_limit
        )

    def to_data(self) -> DeploymentCreateData:
        return DeploymentCreateData(
            deployment_id=self.deployment_id,
            version=self.version,
            state=self.state,
        )


@dataclass(frozen=True, slots=True)
class ProbeCall:
    """传给可注入 transport 的合成探测载荷（不含凭据引用）。"""

    deployment_id: str
    version: int
    fixture: str
    provider_id: str
    provider_version: int
    model_ref: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProbeRecord:
    """一次能力探测结果记录。"""

    probe_id: str
    deployment_id: str
    version: int
    fixture: str
    state: str
    verified: tuple[str, ...]


ProbeTransport = Callable[[ProbeCall], Iterable[str] | Mapping[str, Any] | None]


# ---------------------------------------------------------------------------
# 响应辅助
# ---------------------------------------------------------------------------
def _new_request_id() -> str:
    return f"req-{uuid.uuid4().hex[:12]}"


def _utc_timestamp(timestamp: str | None = None) -> str:
    if timestamp:
        return timestamp
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _probe_id(
    record: DeploymentVersionRecord,
    fixture: str,
    verified: Iterable[str],
) -> str:
    material = "|".join(
        (
            record.deployment_id,
            str(record.version),
            fixture,
            record.provider_id,
            str(record.provider_version),
            record.model_ref,
            ",".join(record.capabilities),
            ",".join(verified),
        )
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return f"probe-{digest}"


def error_envelope(
    error: PilotAdminError,
    *,
    request_id: str | None = None,
    timestamp: str | None = None,
) -> ErrorResponse:
    """把业务错误转成 08_pilot Error 信封。"""
    return ErrorResponse(
        code=error.status_code,
        message=error.message,
        data=ErrorData(reason=error.reason, fields=list(error.fields)),
        requestId=request_id or _new_request_id(),
        timestamp=_utc_timestamp(timestamp),
    )


# ---------------------------------------------------------------------------
# 管理服务（纯内存，无 DB/网络）
# ---------------------------------------------------------------------------
class PilotInferenceAdmin:
    """独立试点推理管理服务（内存实现）。

    默认探测基于固定合成样例能力集，不发起任何真实网络请求；可注入
    ``transport`` 便于后续研发接线，但本模块默认不提供网络传输。
    """

    def __init__(self, *, transport: ProbeTransport | None = None) -> None:
        self._providers: dict[str, list[ProviderVersionRecord]] = {}
        self._deployments: dict[str, DeploymentVersionRecord] = {}
        self._probes: dict[str, ProbeRecord] = {}
        self._transport = transport

    # -- providerRegister --------------------------------------------------
    def provider_register(
        self,
        request: ProviderRegisterRequest | Mapping[str, Any],
        *,
        request_id: str | None = None,
        timestamp: str | None = None,
    ) -> ProviderRegisterResponse:
        req = ProviderRegisterRequest.model_validate(request)
        versions = self._providers.setdefault(req.provider_id, [])
        if versions:
            latest = versions[-1]
            if latest.matches(req):
                record = latest
            else:
                record = ProviderVersionRecord(
                    provider_id=req.provider_id,
                    version=latest.version + 1,
                    adapter=req.adapter,
                    base_url=req.base_url,
                    credential_ref=req.credential_ref,
                    region_ref=req.region_ref,
                    terms_ref=req.terms_ref,
                    status=PROVIDER_STATUS_PENDING_PROBE,
                )
                versions.append(record)
        else:
            record = ProviderVersionRecord(
                provider_id=req.provider_id,
                version=1,
                adapter=req.adapter,
                base_url=req.base_url,
                credential_ref=req.credential_ref,
                region_ref=req.region_ref,
                terms_ref=req.terms_ref,
                status=PROVIDER_STATUS_PENDING_PROBE,
            )
            versions.append(record)
        return ProviderRegisterResponse(
            code=201,
            message="success",
            data=record.to_data(),
            requestId=request_id or _new_request_id(),
            timestamp=_utc_timestamp(timestamp),
        )

    register_provider = provider_register

    # -- deploymentCreate --------------------------------------------------
    def deployment_create(
        self,
        provider_id: str,
        request: DeploymentCreateRequest | Mapping[str, Any],
        *,
        request_id: str | None = None,
        timestamp: str | None = None,
    ) -> DeploymentCreateResponse:
        if not isinstance(provider_id, str) or not provider_id:
            raise PilotValidationError("provider 路径参数不能为空", field="provider")
        req = DeploymentCreateRequest.model_validate(request)

        versions = self._providers.get(provider_id)
        if not versions:
            raise PilotNotFoundError(
                f"供应商未登记: {provider_id}", field="provider"
            )
        if not any(item.version == req.provider_version for item in versions):
            raise PilotConflictError(
                f"供应商版本不可用: {req.provider_version}",
                reason="PROVIDER_VERSION_UNAVAILABLE",
                field="provider_version",
            )

        existing = self._deployments.get(req.deployment_id)
        if existing is not None:
            if not existing.matches(provider_id, req):
                raise PilotConflictError(
                    f"部署已登记且内容不一致: {req.deployment_id}",
                    reason="VERSION_CONFLICT",
                    field="deployment_id",
                )
            record = existing
        else:
            record = DeploymentVersionRecord(
                deployment_id=req.deployment_id,
                provider_id=provider_id,
                provider_version=req.provider_version,
                version=1,
                model_ref=req.model_ref,
                capabilities=tuple(req.capabilities),
                price_ref=req.price_ref,
                max_parallel=req.max_parallel,
                context_limit=req.context_limit,
                state=DEPLOYMENT_STATE_REGISTERED,
            )
            self._deployments[req.deployment_id] = record
        return DeploymentCreateResponse(
            code=201,
            message="success",
            data=record.to_data(),
            requestId=request_id or _new_request_id(),
            timestamp=_utc_timestamp(timestamp),
        )

    create_deployment = deployment_create

    # -- deploymentProbe ---------------------------------------------------
    def deployment_probe(
        self,
        deployment_id: str,
        request: DeploymentProbeRequest | Mapping[str, Any],
        *,
        request_id: str | None = None,
        timestamp: str | None = None,
    ) -> DeploymentProbeResponse:
        if not isinstance(deployment_id, str) or not deployment_id:
            raise PilotValidationError("部署路径参数不能为空", field="d")
        req = DeploymentProbeRequest.model_validate(request)

        record = self._deployments.get(deployment_id)
        if record is None:
            raise PilotNotFoundError(f"部署未登记: {deployment_id}", field="d")
        if req.version != record.version:
            raise PilotConflictError(
                f"部署版本不一致: 期望 {record.version}，收到 {req.version}",
                reason="STALE_REVISION",
                field="version",
            )

        verified = self._probe_capabilities(record, req.fixture)
        state = PROBE_STATE_VERIFIED if verified else PROBE_STATE_FAILED
        probe_id = _probe_id(record, req.fixture, verified)
        self._probes[probe_id] = ProbeRecord(
            probe_id=probe_id,
            deployment_id=record.deployment_id,
            version=record.version,
            fixture=req.fixture,
            state=state,
            verified=verified,
        )
        return DeploymentProbeResponse(
            code=200,
            message="success",
            data=DeploymentProbeData(
                probe_id=probe_id,
                state=state,
                verified=list(verified),
            ),
            requestId=request_id or _new_request_id(),
            timestamp=_utc_timestamp(timestamp),
        )

    probe_deployment = deployment_probe

    # -- 内部探测逻辑 ------------------------------------------------------
    def _probe_capabilities(
        self,
        record: DeploymentVersionRecord,
        fixture: str,
    ) -> tuple[str, ...]:
        """基于固定合成样例或注入 transport 计算已验证能力子集。

        默认合成样例只验证 ``json``/``tools``/``stream``，其余声明能力
        记为未验证；transport 失败时视为探测失败（verified 为空）。
        """
        if self._transport is None:
            supported: set[str] = set(SYNTHETIC_SUPPORTED_CAPABILITIES)
        else:
            call = ProbeCall(
                deployment_id=record.deployment_id,
                version=record.version,
                fixture=fixture,
                provider_id=record.provider_id,
                provider_version=record.provider_version,
                model_ref=record.model_ref,
                capabilities=record.capabilities,
            )
            try:
                raw = self._transport(call)
            except Exception:
                return ()
            if isinstance(raw, Mapping):
                raw = raw.get("verified", ())
            try:
                supported = {str(item) for item in (raw or ())}
            except TypeError:
                return ()
        return tuple(
            capability
            for capability in record.capabilities
            if capability in supported
        )


# ---------------------------------------------------------------------------
# SDK / 路由形态薄封装（不挂载到内网 FastAPI）
# ---------------------------------------------------------------------------
def provider_register(
    admin: PilotInferenceAdmin,
    request: ProviderRegisterRequest | Mapping[str, Any],
    *,
    request_id: str | None = None,
    timestamp: str | None = None,
) -> ProviderRegisterResponse:
    return admin.provider_register(
        request, request_id=request_id, timestamp=timestamp
    )


def deployment_create(
    admin: PilotInferenceAdmin,
    provider: str,
    request: DeploymentCreateRequest | Mapping[str, Any],
    *,
    request_id: str | None = None,
    timestamp: str | None = None,
) -> DeploymentCreateResponse:
    return admin.deployment_create(
        provider, request, request_id=request_id, timestamp=timestamp
    )


def deployment_probe(
    admin: PilotInferenceAdmin,
    deployment_id: str,
    request: DeploymentProbeRequest | Mapping[str, Any],
    *,
    request_id: str | None = None,
    timestamp: str | None = None,
) -> DeploymentProbeResponse:
    return admin.deployment_probe(
        deployment_id, request, request_id=request_id, timestamp=timestamp
    )


__all__ = [
    "ADAPTER_KINDS",
    "CREDENTIAL_REF_PATTERN",
    "DEPLOYMENT_CREATE_METHOD",
    "DEPLOYMENT_CREATE_OPERATION",
    "DEPLOYMENT_CREATE_PATH",
    "DEPLOYMENT_PROBE_METHOD",
    "DEPLOYMENT_PROBE_OPERATION",
    "DEPLOYMENT_PROBE_PATH",
    "DEPLOYMENT_STATE_REGISTERED",
    "HTTPS_BASE_URL_PATTERN",
    "IDENTIFIER_PATTERN",
    "PILOT_CAPABILITIES",
    "PILOT_OPERATIONS",
    "PROBE_FIXTURES",
    "PROBE_STATE_FAILED",
    "PROBE_STATE_VERIFIED",
    "PROVIDER_REGISTER_METHOD",
    "PROVIDER_REGISTER_OPERATION",
    "PROVIDER_REGISTER_PATH",
    "PROVIDER_STATUS_PENDING_PROBE",
    "SYNTHETIC_SUPPORTED_CAPABILITIES",
    "DeploymentCreateData",
    "DeploymentCreateRequest",
    "DeploymentCreateResponse",
    "DeploymentProbeData",
    "DeploymentProbeRequest",
    "DeploymentProbeResponse",
    "DeploymentVersionRecord",
    "ErrorData",
    "ErrorResponse",
    "PilotAdminError",
    "PilotConflictError",
    "PilotInferenceAdmin",
    "PilotNotFoundError",
    "PilotValidationError",
    "ProbeCall",
    "ProbeRecord",
    "ProviderRegisterData",
    "ProviderRegisterRequest",
    "ProviderRegisterResponse",
    "ProviderVersionRecord",
    "deployment_create",
    "deployment_probe",
    "error_envelope",
    "provider_register",
]
