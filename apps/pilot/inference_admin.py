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
import json
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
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
class _StrictRequestModel(BaseModel):
    """请求模型基类。

    - ``extra="forbid"``：拒绝未知字段；
    - ``validate_assignment=True``：构造后赋值篡改（例如把 ``credential_ref``
      改成明文密钥）立即校验失败；
    - ``revalidate_instances="always"``：即使调用方传入已构造实例，注册入口
      也会重新执行全部字段校验，绕过不了边界。
    """

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        revalidate_instances="always",
        hide_input_in_errors=True,
    )


class ProviderRegisterRequest(_StrictRequestModel):
    """POST /api/v1/admin/model-providers 请求体。"""

    provider_id: StrictStr = Field(pattern=IDENTIFIER_PATTERN)
    adapter: ProviderAdapterKind
    base_url: StrictStr = Field(pattern=HTTPS_BASE_URL_PATTERN)
    credential_ref: StrictStr = Field(pattern=CREDENTIAL_REF_PATTERN)
    region_ref: StrictStr = Field(pattern=IDENTIFIER_PATTERN)
    terms_ref: StrictStr = Field(pattern=IDENTIFIER_PATTERN)


class ProviderRegisterData(BaseModel):
    """providerRegister 响应 data。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    provider_id: StrictStr = Field(min_length=1)
    provider_version: StrictInt = Field(ge=0)
    status: StrictStr = Field(min_length=1)


class ProviderRegisterResponse(BaseModel):
    """providerRegister 201 响应信封。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    code: StrictInt = Field(ge=0)
    message: StrictStr = Field(min_length=1)
    data: ProviderRegisterData
    requestId: StrictStr = Field(min_length=1)
    timestamp: StrictStr = Field(min_length=1)


class DeploymentCreateRequest(_StrictRequestModel):
    """POST /api/v1/admin/model-providers/{provider}/deployments 请求体。"""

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

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    deployment_id: StrictStr = Field(min_length=1)
    version: StrictInt = Field(ge=0)
    state: StrictStr = Field(min_length=1)


class DeploymentCreateResponse(BaseModel):
    """deploymentCreate 201 响应信封。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    code: StrictInt = Field(ge=0)
    message: StrictStr = Field(min_length=1)
    data: DeploymentCreateData
    requestId: StrictStr = Field(min_length=1)
    timestamp: StrictStr = Field(min_length=1)


class DeploymentProbeRequest(_StrictRequestModel):
    """POST /api/v1/admin/model-deployments/{d}/probes 请求体。"""

    version: StrictInt = Field(ge=1)
    fixture: ProbeFixture


class DeploymentProbeData(BaseModel):
    """deploymentProbe 响应 data。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    probe_id: StrictStr = Field(min_length=1)
    state: StrictStr = Field(min_length=1)
    verified: list[StrictStr]


class DeploymentProbeResponse(BaseModel):
    """deploymentProbe 200 响应信封。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    code: StrictInt = Field(ge=0)
    message: StrictStr = Field(min_length=1)
    data: DeploymentProbeData
    requestId: StrictStr = Field(min_length=1)
    timestamp: StrictStr = Field(min_length=1)


class ErrorData(BaseModel):
    """错误响应 data（对齐 openapi Error）。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    reason: StrictStr = Field(min_length=1)
    fields: list[StrictStr] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    """错误响应信封。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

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


class PilotIdempotencyConflictError(PilotConflictError):
    """同一 ``X-Idempotency-Key`` 被复用于不同请求内容。"""

    reason = "IDEMPOTENCY_KEY_CONFLICT"


#: 三写操作必填的幂等请求头（08_pilot 契约）。
IDEMPOTENCY_HEADER = "X-Idempotency-Key"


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


@dataclass(frozen=True, slots=True)
class _IdempotencyEntry:
    """幂等键记录：请求摘要 + 首次成功响应快照。"""

    digest: str
    response: BaseModel


@dataclass(slots=True)
class _IdempotencyGate:
    """同键并发闸门：保证同键只有一个请求执行 ``produce``。"""

    lock: threading.Lock
    users: int = 0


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


_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _parse_request(model: type[_ModelT], request: Any) -> _ModelT:
    """无条件重验请求并转成安全错误。

    - 原始 mapping 直接校验；已构造实例先 ``model_dump()`` 回原始 mapping 再
      无条件重验（模型配置亦开启 ``revalidate_instances="always"`` 与
      ``validate_assignment=True``），实例字段赋值篡改（例如明文
      ``credential_ref``）同样会被拒绝；
    - 校验失败抛 :class:`PilotValidationError`，只带字段名，不回显输入值或
      Pydantic 原始错误文本，避免明文凭据进入错误信封或日志。
    """
    try:
        if isinstance(request, BaseModel):
            # 已构造实例一律转回原始 mapping 后重验，绕过不了字段名校验。
            payload = request.model_dump()
        elif isinstance(request, Mapping):
            payload = request
        else:
            raise PilotValidationError("请求体必须为对象", field="body")
        return model.model_validate(payload)
    except ValidationError as exc:
        allowed_fields = set(model.model_fields)
        field = "body"
        for error in exc.errors():
            loc = error.get("loc") or ()
            if loc and isinstance(loc[0], str) and loc[0] in allowed_fields:
                field = loc[0]
                break
    # 在 except 块之外抛出：避免原始 ValidationError（含 input 值）留在
    # __context__ 链上被日志或诊断代码读出。错误信封只回显已知字段名，
    # 用户自造的 extra 字段名与任何输入值都不拼接。
    raise PilotValidationError("请求参数校验失败", field=field)


def _require_idempotency_key(idempotency_key: Any) -> str:
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise PilotValidationError(
            f"{IDEMPOTENCY_HEADER} 必填且不能为空", field="idempotency_key"
        )
    # 08_pilot 契约只要求 minLength=1：不限制长度，原样作为内部键保存。
    return idempotency_key


def _request_digest(operation: str, target: str, request: BaseModel) -> str:
    material = json.dumps(
        {
            "operation": operation,
            "target": target,
            "request": request.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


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
        self._idempotency: dict[tuple[str, str], _IdempotencyEntry] = {}
        self._idempotency_guard = threading.Lock()
        self._idempotency_gates: dict[tuple[str, str], _IdempotencyGate] = {}
        self._transport = transport

    @staticmethod
    def _replay_or_conflict(entry: _IdempotencyEntry, digest: str) -> BaseModel:
        if entry.digest != digest:
            raise PilotIdempotencyConflictError(
                f"{IDEMPOTENCY_HEADER} 已用于不同请求内容",
                reason="IDEMPOTENCY_KEY_CONFLICT",
                field="idempotency_key",
            )
        return entry.response.model_copy(deep=True)

    def _idempotent(
        self,
        operation: str,
        idempotency_key: Any,
        target: str,
        request: BaseModel,
        produce: Callable[[], _ModelT],
    ) -> _ModelT:
        """执行写操作并按 ``X-Idempotency-Key`` 保存请求摘要与首响快照。

        - 缺键/空键：校验失败（不执行写操作）；长度不设上限；
        - 同键同文：返回首次成功响应快照（含原 ``requestId``/``timestamp``）；
          并发同键请求按 key 串行化：首个执行 ``produce``，其余等待并重放首响；
        - 同键异文：抛 :class:`PilotIdempotencyConflictError`；
        - 不同键：正常独立执行。
        """
        key = _require_idempotency_key(idempotency_key)
        digest = _request_digest(operation, target, request)
        slot = (operation, key)
        with self._idempotency_guard:
            existing = self._idempotency.get(slot)
            if existing is not None:
                entry = existing
            else:
                entry = None
                gate = self._idempotency_gates.get(slot)
                if gate is None:
                    gate = _IdempotencyGate(lock=threading.Lock())
                    self._idempotency_gates[slot] = gate
                gate.users += 1
        if entry is not None:
            return self._replay_or_conflict(entry, digest)  # type: ignore[return-value]
        try:
            with gate.lock:
                with self._idempotency_guard:
                    existing = self._idempotency.get(slot)
                    if existing is not None:
                        entry = existing
                    else:
                        entry = None
                if entry is not None:
                    return self._replay_or_conflict(entry, digest)  # type: ignore[return-value]
                response = produce()
                stored = response.model_copy(deep=True)
                with self._idempotency_guard:
                    self._idempotency[slot] = _IdempotencyEntry(
                        digest=digest, response=stored
                    )
                return response
        finally:
            with self._idempotency_guard:
                gate.users -= 1
                if gate.users <= 0 and self._idempotency_gates.get(slot) is gate:
                    del self._idempotency_gates[slot]

    # -- providerRegister --------------------------------------------------
    def provider_register(
        self,
        request: ProviderRegisterRequest | Mapping[str, Any],
        *,
        idempotency_key: str,
        request_id: str | None = None,
        timestamp: str | None = None,
    ) -> ProviderRegisterResponse:
        _require_idempotency_key(idempotency_key)
        req = _parse_request(ProviderRegisterRequest, request)

        def _produce() -> ProviderRegisterResponse:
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

        return self._idempotent(
            PROVIDER_REGISTER_OPERATION,
            idempotency_key,
            req.provider_id,
            req,
            _produce,
        )

    register_provider = provider_register

    # -- deploymentCreate --------------------------------------------------
    def deployment_create(
        self,
        provider_id: str,
        request: DeploymentCreateRequest | Mapping[str, Any],
        *,
        idempotency_key: str,
        request_id: str | None = None,
        timestamp: str | None = None,
    ) -> DeploymentCreateResponse:
        _require_idempotency_key(idempotency_key)
        if not isinstance(provider_id, str) or not provider_id:
            raise PilotValidationError("provider 路径参数不能为空", field="provider")
        req = _parse_request(DeploymentCreateRequest, request)

        def _produce() -> DeploymentCreateResponse:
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

        return self._idempotent(
            DEPLOYMENT_CREATE_OPERATION,
            idempotency_key,
            f"{provider_id}:{req.deployment_id}",
            req,
            _produce,
        )

    create_deployment = deployment_create

    # -- deploymentProbe ---------------------------------------------------
    def deployment_probe(
        self,
        deployment_id: str,
        request: DeploymentProbeRequest | Mapping[str, Any],
        *,
        idempotency_key: str,
        request_id: str | None = None,
        timestamp: str | None = None,
    ) -> DeploymentProbeResponse:
        _require_idempotency_key(idempotency_key)
        if not isinstance(deployment_id, str) or not deployment_id:
            raise PilotValidationError("部署路径参数不能为空", field="d")
        req = _parse_request(DeploymentProbeRequest, request)

        def _produce() -> DeploymentProbeResponse:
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

        return self._idempotent(
            DEPLOYMENT_PROBE_OPERATION,
            idempotency_key,
            deployment_id,
            req,
            _produce,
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
    idempotency_key: str,
    request_id: str | None = None,
    timestamp: str | None = None,
) -> ProviderRegisterResponse:
    return admin.provider_register(
        request,
        idempotency_key=idempotency_key,
        request_id=request_id,
        timestamp=timestamp,
    )


def deployment_create(
    admin: PilotInferenceAdmin,
    provider: str,
    request: DeploymentCreateRequest | Mapping[str, Any],
    *,
    idempotency_key: str,
    request_id: str | None = None,
    timestamp: str | None = None,
) -> DeploymentCreateResponse:
    return admin.deployment_create(
        provider,
        request,
        idempotency_key=idempotency_key,
        request_id=request_id,
        timestamp=timestamp,
    )


def deployment_probe(
    admin: PilotInferenceAdmin,
    deployment_id: str,
    request: DeploymentProbeRequest | Mapping[str, Any],
    *,
    idempotency_key: str,
    request_id: str | None = None,
    timestamp: str | None = None,
) -> DeploymentProbeResponse:
    return admin.deployment_probe(
        deployment_id,
        request,
        idempotency_key=idempotency_key,
        request_id=request_id,
        timestamp=timestamp,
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
    "IDEMPOTENCY_HEADER",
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
    "PilotIdempotencyConflictError",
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
