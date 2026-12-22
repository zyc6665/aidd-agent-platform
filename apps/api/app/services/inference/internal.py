"""内网推理适配与部署登记（DEV11 / 设计 v2.0 推理专篇 DD02）。

只服务离线内网交付线（03_contracts）：

- 端点只接受 loopback、RFC1918 私网或内网后缀，拒绝公网 IP / 公网域名、
  userinfo、查询串与片段；
- 凭据只接受 ``secretref:<name>`` 逻辑引用，拒绝明文密钥与令牌，任何视图
  都不返回密钥值；
- 复用 ``app.agent.llm`` 的 OpenAI 兼容客户端（``chat`` /
  ``chat_stream_events``），不自行发起外部连接；
- 外部供应商登记与探测属于独立研发试点材料，不在内网交付线模块中实现。

数据驻留只允许内部处理（``internal*`` 词根或内部白名单），明确拒绝
external / hybrid 等外部驻留。
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import llm
from app.database.errors import is_unique_violation_error
from app.models.platform import ModelDeployment
from app.services.inference.deployments import DEPLOYMENT_ACTIVE

#: 内网推理端点允许的能力集合。
INTERNAL_CAPABILITIES: tuple[str, ...] = ("json", "tools", "stream")

#: 内部处理驻留白名单；其余仅接受 ``internal*`` 词根（且不得含外部词）。
INTERNAL_RESIDENCIES: tuple[str, ...] = (
    "internal",
    "internal_only",
    "intranet",
    "on_prem",
    "on_premise",
    "private",
    "local",
)

#: 允许的内网主机后缀（多标签主机名必须命中其一）。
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

_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
#: 数字地址别名标签：十六进制（``0x...``）或纯十进制/八进制数字。
_NUMERIC_ALIAS_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_RESIDENCY_INTERNAL_ROOT_RE = re.compile(r"^internal(?:[._-][a-z0-9]+)*$")
_CREDENTIAL_REF_RE = re.compile(r"^secretref:[A-Za-z0-9_-]{1,64}$")
_DEPLOYMENT_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@+-]*$")

_FORBIDDEN_RESIDENCY_TOKENS: tuple[str, ...] = (
    "external",
    "hybrid",
    "public",
    "cloud",
    "remote",
    "internet",
    "third",
)

_FORBIDDEN_SPEC_CREDENTIAL_FIELDS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "password",
    "token",
    "secret",
    "authorization",
)


class InferenceBoundaryError(ValueError):
    """推理边界校验失败基类。"""


class InvalidEndpointError(InferenceBoundaryError):
    """端点格式非法（空值、协议、端口、userinfo、查询串等）。"""


class ExternalEndpointRejected(InvalidEndpointError):
    """端点指向公网/外部地址，内网交付线拒绝。"""


class InvalidCredentialRefError(InferenceBoundaryError):
    """凭据引用不是合法的 ``secretref:`` 逻辑引用。"""


class InvalidDeploymentSpecError(InferenceBoundaryError):
    """内网部署规格校验失败（驻留、能力、并发等）。"""


class InvalidInferenceConfigError(InferenceBoundaryError):
    """推理适配器配置缺失或非法。"""


class ConfigurationMismatch(InferenceBoundaryError):
    """适配器配置与底层兼容客户端实际生效配置不一致，拒绝发起调用。"""


def _credential_digest(value: str) -> str:
    """凭据摘要：只用于与全局生效凭据比对，不保留可逆明文。"""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class DeploymentConflictError(RuntimeError):
    """同一 deployment_id 已登记且内容不一致。"""


def _is_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _ip_is_internal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _IPV4_INTERNAL_NETWORKS)
    # IPv4-mapped IPv6（``::ffff:x.x.x.x``）等映射形式不是规范内网地址，
    # 避免绕过 IPv4 白名单或把公网 IPv4 嵌入 IPv6 后混入。
    if ip.ipv4_mapped is not None:
        return False
    return ip.is_loopback or any(ip in network for network in _IPV6_INTERNAL_NETWORKS)


def _is_numeric_host_alias(host: str) -> bool:
    """判断主机名是否为 IP 字面量或各类数字地址别名编码。

    覆盖规范 IPv4/IPv6、十六进制（``0x08080808``、``0x7f.0.0.1``）、
    十进制整数（``134744072``）、八进制（``0177.0.0.1``）、简写
    （``127.1``）及混合进制；单标签数字/``0x`` 开头的服务名同样视为
    数字别名形态，不允许作为内网服务名。
    """
    if _is_ip_literal(host) is not None:
        return True
    labels = host.split(".")
    if all(_NUMERIC_ALIAS_LABEL_RE.match(label) for label in labels):
        return True
    if len(labels) == 1:
        label = labels[0]
        if label[:1].isdigit() or label.lower().startswith("0x"):
            return True
    return False


@dataclass(frozen=True, slots=True)
class ResolvedInternalEndpoint:
    """已校验内网端点的固定连接目标。

    ``url`` 是规范化后的端点（保留原主机名用于 Host 头），``host`` 是去掉
    方括号/尾点的原主机名，``addresses`` 是校验阶段解析并固定的 IP 集合。
    实际传输层只能连接这些 IP，不得在连接阶段重新解析主机名。
    """

    url: str
    host: str
    addresses: tuple[str, ...]


def _resolve_internal_host(host: str) -> tuple[str, ...]:
    """解析内网主机名并返回全部已校验的 IP 字符串。

    全部解析结果必须命中内网白名单，任一外部地址即拒绝；解析失败或没有
    任何地址时同样拒绝，绝不允许把无法校验的主机名交给连接阶段再解析，
    避免 DNS TOCTOU / rebinding 绕过白名单。
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ExternalEndpointRejected(
            f"拒绝无法解析的内网端点主机: {host}"
        ) from exc
    addresses: list[str] = []
    for info in infos or ():
        sockaddr = info[4] if len(info) > 4 else None
        if not sockaddr:
            continue
        address = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise ExternalEndpointRejected(
                f"拒绝无法解析为 IP 的端点主机: {host}"
            ) from exc
        if not _ip_is_internal(ip):
            raise ExternalEndpointRejected(
                f"拒绝解析到公网/外部地址的端点: {host}"
            )
        normalized = str(ip)
        if normalized not in addresses:
            addresses.append(normalized)
    if not addresses:
        raise ExternalEndpointRejected(f"拒绝无解析地址的内网端点主机: {host}")
    return tuple(addresses)


def _hostname_has_valid_labels(host: str) -> bool:
    labels = host.split(".")
    if not labels or any(not label for label in labels):
        return False
    if any(not _HOST_LABEL_RE.match(label) for label in labels):
        return False
    # 全数字标签（例如十进制 IP 混淆形式）不是合法服务名。
    return not all(label.isdigit() for label in labels)


def _hostname_is_internal(host: str) -> bool:
    if host == "localhost":
        return True
    if len(host.split(".")) == 1:
        # 单标签集群内服务名，例如 llm-gateway。
        return True
    return any(host.endswith(suffix) for suffix in _INTERNAL_HOST_SUFFIXES)


def resolve_internal_endpoint(url: str) -> ResolvedInternalEndpoint:
    """校验并解析内网推理端点，返回固定连接目标。

    仅接受 ``http``/``https``、无 userinfo/查询串/片段、合法端口，且主机为
    loopback、RFC1918 私网、内网后缀或单标签服务名。公网 IP / 公网域名抛
    :class:`ExternalEndpointRejected`；格式错误抛 :class:`InvalidEndpointError`。

    数字地址别名（十六进制、十进制整数、八进制、简写、混合进制及
    IPv4-mapped IPv6）一律拒绝；单标签主机名不得以数字或 ``0x`` 开头。
    非 IP 主机名会在此处解析：解析失败或任一地址不在内网白名单内均拒绝，
    成功时把解析出的全部 IP 固定在返回值中，供实际连接阶段固定拨号，连接
    时不得再解析主机名（消除 DNS TOCTOU / rebinding 窗口）。
    """
    if not isinstance(url, str):
        raise InvalidEndpointError("endpoint 必须为字符串")
    raw = url.strip()
    if not raw:
        raise InvalidEndpointError("endpoint 不能为空")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in raw):
        raise InvalidEndpointError("endpoint 不能包含空白或控制字符")
    if "\\" in raw:
        raise InvalidEndpointError("endpoint 不能包含反斜杠")

    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise InvalidEndpointError("endpoint 无法解析") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise InvalidEndpointError(f"不支持的协议: {parsed.scheme!r}")

    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        raise InvalidEndpointError("endpoint 不得包含 userinfo 或内嵌凭据")
    if parsed.query or parsed.fragment or "?" in raw or "#" in raw:
        raise InvalidEndpointError("endpoint 不得包含查询串或片段")

    netloc = parsed.netloc
    if not netloc:
        raise InvalidEndpointError("endpoint 缺少主机名")
    if netloc.endswith(":"):
        raise InvalidEndpointError("endpoint 端口为空")

    host = parsed.hostname
    if not host:
        raise InvalidEndpointError("endpoint 缺少主机名")
    host = host.lower().rstrip(".")
    if not host:
        raise InvalidEndpointError("endpoint 主机名为空")

    try:
        port = parsed.port
    except ValueError as exc:
        raise InvalidEndpointError("endpoint 端口非法") from exc
    if port is not None and not (1 <= port <= 65535):
        raise InvalidEndpointError("endpoint 端口超出范围")

    if ":" in host:
        ip = _is_ip_literal(host)
        if not isinstance(ip, ipaddress.IPv6Address):
            raise InvalidEndpointError(f"endpoint 主机名非法: {host}")
        if not _ip_is_internal(ip):
            raise ExternalEndpointRejected(f"拒绝公网/外部 IP 端点: {host}")
        addresses: tuple[str, ...] = (str(ip),)
    elif _is_numeric_host_alias(host):
        ip = _is_ip_literal(host)
        if not isinstance(ip, ipaddress.IPv4Address):
            raise ExternalEndpointRejected(f"拒绝数字地址别名端点: {host}")
        if not _ip_is_internal(ip):
            raise ExternalEndpointRejected(f"拒绝公网/外部 IP 端点: {host}")
        addresses = (str(ip),)
    else:
        if not _hostname_has_valid_labels(host):
            raise InvalidEndpointError(f"endpoint 主机名非法: {host}")
        if not _hostname_is_internal(host):
            raise ExternalEndpointRejected(f"拒绝公网/外部域名端点: {host}")
        addresses = _resolve_internal_host(host)

    path = parsed.path or ""
    if path:
        if not path.startswith("/"):
            path = "/" + path
        segments = path.split("/")
        if ".." in segments or "." in segments:
            raise InvalidEndpointError("endpoint 路径不得包含相对路径段")
        path = path.rstrip("/")

    host_part = f"[{host}]" if ":" in host else host
    is_default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc_out = host_part if port is None or is_default_port else f"{host_part}:{port}"
    return ResolvedInternalEndpoint(
        url=f"{scheme}://{netloc_out}{path}",
        host=host,
        addresses=addresses,
    )


def validate_internal_endpoint(url: str) -> str:
    """校验并返回规范化的内网推理端点 URL（连接目标以固定 IP 见解析接口）。"""
    return resolve_internal_endpoint(url).url

def validate_credentials_ref(ref: str | None) -> str | None:
    """校验逻辑凭据引用；仅接受 ``None`` 或 ``secretref:<name>``。"""
    if ref is None:
        return None
    if not isinstance(ref, str):
        raise InvalidCredentialRefError("credential_ref 必须为字符串或 None")
    if not _CREDENTIAL_REF_RE.match(ref):
        raise InvalidCredentialRefError(
            "credential_ref 只接受 secretref: 逻辑引用，禁止明文密钥或令牌"
        )
    return ref


def validate_internal_residency(value: str) -> str:
    """校验处理驻留仅表示内部处理（internal 词根或内部白名单）。"""
    if not isinstance(value, str):
        raise InvalidDeploymentSpecError("residency 必须为字符串")
    normalized = value.strip().lower()
    if not normalized:
        raise InvalidDeploymentSpecError("residency 不能为空")
    if any(token in normalized for token in _FORBIDDEN_RESIDENCY_TOKENS):
        raise InvalidDeploymentSpecError(f"拒绝外部/混合处理驻留: {value}")
    if normalized in INTERNAL_RESIDENCIES or _RESIDENCY_INTERNAL_ROOT_RE.match(normalized):
        return normalized
    raise InvalidDeploymentSpecError(f"residency 必须为内部处理驻留: {value}")


def _normalize_capabilities(capabilities: Iterable[str]) -> tuple[str, ...]:
    if isinstance(capabilities, (str, bytes)) or capabilities is None:
        raise InvalidDeploymentSpecError("capabilities 必须为非空能力集合")
    try:
        items = list(capabilities)
    except TypeError as exc:
        raise InvalidDeploymentSpecError("capabilities 必须为可迭代能力集合") from exc
    if not items:
        raise InvalidDeploymentSpecError("capabilities 不能为空")
    if any(not isinstance(item, str) for item in items):
        raise InvalidDeploymentSpecError("capabilities 元素必须为字符串")
    if len(set(items)) != len(items):
        raise InvalidDeploymentSpecError("capabilities 不得重复")
    unsupported = [item for item in items if item not in INTERNAL_CAPABILITIES]
    if unsupported:
        raise InvalidDeploymentSpecError(f"不支持的内网能力: {unsupported}")
    return tuple(sorted(items))


def _require_token(
    name: str, value: Any, *, max_length: int, pattern: re.Pattern[str] | None = None
) -> str:
    if not isinstance(value, str):
        raise InvalidDeploymentSpecError(f"{name} 必须为字符串")
    text = value.strip()
    if not text:
        raise InvalidDeploymentSpecError(f"{name} 不能为空")
    if len(text) > max_length:
        raise InvalidDeploymentSpecError(f"{name} 超过最大长度 {max_length}")
    if not (pattern or _TOKEN_RE).match(text):
        raise InvalidDeploymentSpecError(f"{name} 含非法字符")
    return text


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidDeploymentSpecError(f"{name} 必须为整数")
    if value < 1:
        raise InvalidDeploymentSpecError(f"{name} 必须大于等于 1")
    return value


@dataclass(frozen=True, slots=True)
class InternalDeploymentSpec:
    """内网部署登记规格；只携带逻辑凭据引用，不含任何明文凭据字段。"""

    deployment_id: str
    provider_ref: str
    model_id: str
    model_version: str
    base_url: str
    residency: str = "internal_only"
    capabilities: tuple[str, ...] = INTERNAL_CAPABILITIES
    quantization: str | None = None
    max_parallel: int = 1
    context_limit: int | None = None
    credential_ref: str | None = None

    @property
    def processing_zone(self) -> str:
        """处理区域别名（与 residency 同义，仅表示内部处理）。"""
        return self.residency


@dataclass(frozen=True, slots=True)
class InternalDeploymentView:
    """可安全展示的内网部署视图：仅逻辑引用，不含密钥值。"""

    deployment_id: str
    provider_ref: str
    model_id: str
    model_version: str
    base_url: str
    residency: str
    capabilities: tuple[str, ...]
    max_parallel: int = 1
    quantization: str | None = None
    context_limit: int | None = None
    credentials_ref: str | None = None
    credential_present: bool = False
    status: str = DEPLOYMENT_ACTIVE
    policy_version: int = 1
    project_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "deployment_id": self.deployment_id,
            "provider_ref": self.provider_ref,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "base_url": self.base_url,
            "residency": self.residency,
            "capabilities": list(self.capabilities),
            "max_parallel": self.max_parallel,
            "quantization": self.quantization,
            "context_limit": self.context_limit,
            "credentials_ref": self.credentials_ref,
            "credential_present": self.credential_present,
            "status": self.status,
            "policy_version": self.policy_version,
            "project_id": self.project_id,
        }


def _validate_spec(spec: InternalDeploymentSpec) -> dict[str, Any]:
    if not isinstance(spec, InternalDeploymentSpec):
        raise InvalidDeploymentSpecError("spec 必须为 InternalDeploymentSpec")
    for field_name in _FORBIDDEN_SPEC_CREDENTIAL_FIELDS:
        if hasattr(spec, field_name):
            raise InvalidDeploymentSpecError(f"规格禁止包含明文凭据字段: {field_name}")

    deployment_id = _require_token(
        "deployment_id", spec.deployment_id, max_length=128, pattern=_DEPLOYMENT_ID_RE
    )
    provider_ref = _require_token(
        "provider_ref", spec.provider_ref, max_length=128, pattern=_DEPLOYMENT_ID_RE
    )
    model_id = _require_token("model_id", spec.model_id, max_length=128)
    model_version = _require_token("model_version", spec.model_version, max_length=64)

    quantization: str | None = None
    if spec.quantization is not None:
        quantization = _require_token("quantization", spec.quantization, max_length=32)

    base_url = validate_internal_endpoint(spec.base_url)
    residency = validate_internal_residency(spec.residency)
    capabilities = _normalize_capabilities(spec.capabilities)
    max_parallel = _require_positive_int("max_parallel", spec.max_parallel)

    context_limit: int | None = None
    if spec.context_limit is not None:
        context_limit = _require_positive_int("context_limit", spec.context_limit)

    credential_ref = validate_credentials_ref(spec.credential_ref)

    return {
        "deployment_id": deployment_id,
        "provider_ref": provider_ref,
        "model_id": model_id,
        "model_version": model_version,
        "quantization": quantization,
        "base_url": base_url,
        "residency": residency,
        "capabilities": capabilities,
        "max_parallel": max_parallel,
        "context_limit": context_limit,
        "credential_ref": credential_ref,
    }


_INTERFACES_META_KEY = "interfaces_meta"
_INTERFACES_META_VERSION = 1


def _encode_interfaces(
    capabilities: tuple[str, ...], context_limit: int | None
) -> dict[str, Any]:
    """把能力集合与 ``context_limit`` 编成 ``interfaces`` 列的可持久化结构。

    ``ModelDeployment.interfaces`` 是 ``PortableJSON``。为在不改表结构的前提下
    持久化并校验 ``context_limit``，本模块写入带版本标记的对象：

    ``{"interfaces_meta": 1, "capabilities": [...], "context_limit": int|null}``

    旧行可能直接是能力字符串列表，读取时由 :func:`_decode_interfaces` 兼容。
    """
    return {
        _INTERFACES_META_KEY: _INTERFACES_META_VERSION,
        "capabilities": list(capabilities),
        "context_limit": context_limit,
    }


def _decode_interfaces(raw: Any) -> tuple[tuple[str, ...], int | None, bool]:
    """解码 ``interfaces`` 列。

    返回 ``(capabilities, context_limit, has_context_limit)``：
    - 新格式对象：``has_context_limit`` 为 True（``context_limit`` 可为 None）；
    - 旧格式字符串列表：``context_limit`` 为 None 且 ``has_context_limit=False``，
      即旧行无法证明其 context_limit。
    """
    if isinstance(raw, Mapping) and raw.get(_INTERFACES_META_KEY) == _INTERFACES_META_VERSION:
        capabilities_raw = raw.get("capabilities")
        capabilities = tuple(sorted(capabilities_raw or ()))
        context_limit = raw.get("context_limit")
        return capabilities, context_limit, True
    if isinstance(raw, (list, tuple)):
        return tuple(sorted(str(item) for item in raw)), None, False
    return (), None, False


def _view_from_row(
    row: ModelDeployment,
    *,
    context_limit: int | None = None,
) -> InternalDeploymentView:
    interfaces, stored_context_limit, _has_context_limit = _decode_interfaces(
        row.interfaces
    )
    if context_limit is None and _has_context_limit:
        context_limit = stored_context_limit
    return InternalDeploymentView(
        deployment_id=row.deployment_id,
        provider_ref=row.provider_ref,
        model_id=row.model_id,
        model_version=row.model_version,
        base_url=row.endpoint_ref,
        residency=row.residency,
        capabilities=interfaces,
        max_parallel=int(row.concurrency or 1),
        quantization=row.quantization,
        context_limit=context_limit,
        credentials_ref=row.credentials_ref,
        credential_present=bool(row.credentials_ref),
        status=row.status,
        policy_version=int(row.policy_version or 1),
        project_id=row.project_id,
    )


def _row_matches(
    row: ModelDeployment,
    normalized: dict[str, Any],
    *,
    project_id: str | None,
) -> bool:
    capabilities, stored_context_limit, has_context_limit = _decode_interfaces(
        row.interfaces
    )
    requested_context_limit = normalized["context_limit"]
    if has_context_limit:
        # 新格式行：直接比较已持久化的 context_limit。
        context_limit_matches = stored_context_limit == requested_context_limit
    else:
        # 旧格式行（纯能力列表）无法证明 context_limit；仅当本次请求也未指定
        # context_limit 时视为兼容匹配，否则判为冲突，避免把未持久化的值当成功。
        context_limit_matches = requested_context_limit is None
    return (
        row.provider_ref == normalized["provider_ref"]
        and row.model_id == normalized["model_id"]
        and row.model_version == normalized["model_version"]
        and row.quantization == normalized["quantization"]
        and row.endpoint_ref == normalized["base_url"]
        and row.residency == normalized["residency"]
        and capabilities == normalized["capabilities"]
        and int(row.concurrency or 1) == normalized["max_parallel"]
        and row.credentials_ref == normalized["credential_ref"]
        and row.status == DEPLOYMENT_ACTIVE
        and row.project_id == project_id
        and context_limit_matches
    )


async def _ensure_outer_transaction(db: AsyncSession) -> None:
    """确保 SQLite 底层存在真实外层事务后再开启 SAVEPOINT。

    pysqlite 在默认 legacy 事务模式下只对 DML 隐式 ``BEGIN``；仅执行过
    ``SELECT`` 时底层并没有活动事务，此时首个 ``RELEASE SAVEPOINT`` 会把
    登记直接提交，调用方之后的 ``rollback()`` 也撤不回。PostgreSQL 等方言
    的语句始终在事务内执行，无需额外处理；这里仅在 SQLite 且底层尚未进入
    事务时显式执行 ``BEGIN``，把后续 SAVEPOINT 嵌入调用方外层事务。
    """
    bind = db.get_bind()
    dialect = getattr(bind, "dialect", None)
    if getattr(dialect, "name", "") != "sqlite":
        return
    connection = await db.connection()
    raw = await connection.get_raw_connection()
    driver = getattr(raw, "driver_connection", None)
    in_transaction = getattr(driver, "in_transaction", None)
    if in_transaction is None:
        underlying = getattr(driver, "_connection", None)
        in_transaction = getattr(underlying, "in_transaction", None)
    if in_transaction:
        return
    await connection.exec_driver_sql("BEGIN")


async def register_internal_deployment(
    db: AsyncSession,
    spec: InternalDeploymentSpec,
    *,
    project_id: str | None = None,
) -> InternalDeploymentView:
    """登记内网模型部署到既有 ``model_deployments`` 表。

    按 ``deployment_id`` 幂等：相同规格返回既有视图，不同规格抛
    :class:`DeploymentConflictError`。``endpoint_ref`` 存规范化内网地址，
    ``interfaces`` 存能力集合与 ``context_limit`` 的兼容对象（见
    :func:`_encode_interfaces`），``concurrency`` 存 ``max_parallel``，
    ``credentials_ref`` 仅存逻辑引用，状态置为 ``active``。

    事务边界归调用方：本函数只 ``flush``，不 ``commit`` 也不 ``rollback``。
    插入放在 SAVEPOINT 中，只有唯一约束竞争才按并发重复复核既有行；其他
    数据库错误原样上抛。
    """
    normalized = _validate_spec(spec)
    deployment_id = normalized["deployment_id"]

    # 先把调用方待写数据刷进外层事务：其约束错误属于调用方，原样上抛，
    # 不能被当作本次插入的唯一约束竞争而回查或覆盖，也不 rollback 调用方事务。
    await db.flush()

    result = await db.execute(
        select(ModelDeployment).where(ModelDeployment.deployment_id == deployment_id)
    )
    existing = result.scalar_one_or_none()
    if existing is not None:
        if not _row_matches(existing, normalized, project_id=project_id):
            raise DeploymentConflictError(
                f"deployment_id 已登记且规格不一致: {deployment_id}"
            )
        return _view_from_row(existing)

    row = ModelDeployment(
        deployment_id=deployment_id,
        project_id=project_id,
        provider_ref=normalized["provider_ref"],
        model_id=normalized["model_id"],
        model_version=normalized["model_version"],
        quantization=normalized["quantization"],
        endpoint_ref=normalized["base_url"],
        residency=normalized["residency"],
        interfaces=_encode_interfaces(
            normalized["capabilities"], normalized["context_limit"]
        ),
        concurrency=normalized["max_parallel"],
        queue_limit=0,
        status=DEPLOYMENT_ACTIVE,
        credentials_ref=normalized["credential_ref"],
        policy_version=1,
    )
    await _ensure_outer_transaction(db)
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError as exc:
        if row in db:
            db.expunge(row)
        if not is_unique_violation_error(exc):
            raise
        result = await db.execute(
            select(ModelDeployment).where(ModelDeployment.deployment_id == deployment_id)
        )
        existing = result.scalar_one_or_none()
        if existing is not None and _row_matches(
            existing, normalized, project_id=project_id
        ):
            return _view_from_row(existing)
        raise DeploymentConflictError(
            f"deployment_id 已登记且规格不一致: {deployment_id}"
        ) from exc
    return _view_from_row(row)


@dataclass(frozen=True, slots=True)
class InternalAdapterView:
    """推理适配器可展示视图：不含 api_key 或任何密钥值。"""

    endpoint: str
    model: str
    capabilities: tuple[str, ...]
    credential_present: bool

    @property
    def base_url(self) -> str:
        return self.endpoint

    def to_dict(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "model": self.model,
            "capabilities": list(self.capabilities),
            "credential_present": self.credential_present,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def keys(self) -> tuple[str, ...]:
        return ("endpoint", "model", "capabilities", "credential_present")


class InternalInferenceAdapter:
    """内网推理适配器：校验配置边界并复用 OpenAI 兼容客户端。

    适配器在构造时确定声明配置（注入映射或全局 ``llm_settings()`` 快照），
    每次校验/调用时只读取一次全局配置：

    - 注入映射的 ``base_url`` / ``api_key`` 等必须与全局解析值一致，缺失
      字段沿用全局值；任一不一致立即抛 :class:`ConfigurationMismatch`，
      绝不向与校验不同的目标发起调用；
    - 校验通过后把同一份配置快照显式传给 :func:`app.agent.llm.chat` /
      :func:`app.agent.llm.chat_stream_events`，底层客户端不再二次读取全局
      配置，避免校验后环境变量变化造成端点/凭据漂移；
    - 校验阶段解析出的内网 IP 随快照固定并传给底层客户端，连接阶段只拨号
      这些已校验 IP，不再重新解析主机名（DNS TOCTOU / rebinding 防护）；
    - 适配器调用底层客户端时显式关闭环境代理（``trust_env=False``），
      避免 ``HTTP_PROXY``/``HTTPS_PROXY`` 把内网请求导向未校验目标；
    - ``validate_config`` / ``view`` / ``chat`` / ``stream`` 都会重新核对
      当前全局配置与声明配置，配置漂移同样以 :class:`ConfigurationMismatch`
      拒绝。

    适配器只保存凭据是否存在的布尔值与声明凭据的不可逆摘要，不保存、不暴露、
    不记录明文 ``api_key``；传给底层客户端的配置快照只作为单次调用的临时
    参数。任何公网端点配置都会在 :meth:`validate_config` 以及调用前被拒绝，
    不发起请求。
    """

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        capabilities: Sequence[str] | None = None,
        transport: Any | None = None,
    ) -> None:
        effective = llm.llm_settings()
        raw: dict[str, Any] = dict(config) if config is not None else {}
        declared_base_url = raw.get("base_url")
        if declared_base_url is None:
            declared_base_url = effective.get("base_url")
        self._endpoint_input = str(declared_base_url or "").strip()
        declared_model = str(raw.get("model") or "").strip()
        self._model = (
            declared_model
            or str(effective.get("model") or "").strip()
            or llm.DEFAULT_MODEL
        )
        if "api_key" in raw:
            declared_api_key = raw.get("api_key")
        else:
            declared_api_key = effective.get("api_key")
        normalized_api_key = (
            str(declared_api_key).strip() if declared_api_key is not None else ""
        )
        self._declared_api_key_digest = _credential_digest(normalized_api_key)
        self._credential_present = bool(normalized_api_key)

        raw_capabilities = capabilities if capabilities is not None else raw.get("capabilities")
        if raw_capabilities is None:
            self._capabilities: tuple[str, ...] = INTERNAL_CAPABILITIES
        else:
            self._capabilities = _normalize_capabilities(raw_capabilities)
        self._transport = transport

    def _verified_settings_snapshot(self) -> dict[str, Any]:
        """读取一次全局配置并核对声明配置，返回已校验的调用配置快照。

        声明端点或凭据与全局不一致时抛 :class:`ConfigurationMismatch`，
        公网端点或无法解析/非内网地址抛 :class:`ExternalEndpointRejected`；
        返回的快照包含本次校验通过的目标地址、凭据、模型、超时，以及校验
        阶段解析并固定的 IP 集合，供底层客户端直接使用且不再重读环境变量、
        也不再重新解析主机名。快照仅作为局部变量传递给客户端，不挂在适配器
        实例上。
        """
        effective = llm.llm_settings()
        effective_target = resolve_internal_endpoint(
            str(effective.get("base_url") or "")
        )
        declared_target = resolve_internal_endpoint(self._endpoint_input)
        if declared_target.url != effective_target.url:
            raise ConfigurationMismatch(
                "适配器端点配置与底层客户端生效配置不一致，拒绝调用"
            )
        effective_api_key = str(effective.get("api_key") or "").strip()
        if self._declared_api_key_digest != _credential_digest(effective_api_key):
            raise ConfigurationMismatch(
                "适配器凭据配置与底层客户端生效配置不一致，拒绝调用"
            )
        try:
            timeout = float(effective.get("timeout", 180.0))
        except (TypeError, ValueError):
            timeout = 180.0
        return {
            "base_url": effective_target.url,
            "api_key": str(effective.get("api_key") or ""),
            "model": str(effective.get("model") or self._model or llm.DEFAULT_MODEL),
            "timeout": timeout,
            "pinned_addresses": effective_target.addresses,
        }

    def _validated_settings_snapshot(self) -> dict[str, Any]:
        """执行完整配置校验并返回与校验同源的配置快照。"""
        if not self._model:
            raise InvalidInferenceConfigError("model 不能为空")
        _normalize_capabilities(self._capabilities)
        return self._verified_settings_snapshot()

    def _resolve_effective_endpoint(self) -> str:
        """核对配置一致后返回生效端点（兼容内部调用）。"""
        return self._validated_settings_snapshot()["base_url"]

    def validate_config(self) -> str:
        """校验配置与底层客户端生效配置一致且为内网地址，返回规范化 endpoint。"""
        return self._validated_settings_snapshot()["base_url"]

    def _validate_effective_endpoint(self) -> None:
        """防御性校验底层兼容客户端当前生效的网关地址也必须是内网且与声明一致。"""
        self._validated_settings_snapshot()

    def view(self) -> InternalAdapterView:
        endpoint = self.validate_config()
        return InternalAdapterView(
            endpoint=endpoint,
            model=self._model,
            capabilities=tuple(self._capabilities),
            credential_present=self._credential_present,
        )

    def describe(self) -> dict[str, Any]:
        return self.view().to_dict()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> str:
        """复用 :func:`app.agent.llm.chat` 发起内网对话补全。"""
        snapshot = self._validated_settings_snapshot()
        kwargs: dict[str, Any] = {
            "model": model or self._model,
            "temperature": temperature,
            "config": snapshot,
            "trust_env": False,
            "pinned_addresses": snapshot["pinned_addresses"],
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return await llm.chat(messages, **kwargs)

    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        cancel_event: Any | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """复用 :func:`app.agent.llm.chat_stream_events` 发起内网流式补全。"""
        snapshot = self._validated_settings_snapshot()
        kwargs: dict[str, Any] = {
            "model": model or self._model,
            "temperature": temperature,
            "config": snapshot,
            "trust_env": False,
            "pinned_addresses": snapshot["pinned_addresses"],
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if tools is not None:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        if self._transport is not None:
            kwargs["transport"] = self._transport
        async for event in llm.chat_stream_events(messages, **kwargs):
            yield event


__all__ = [
    "INTERNAL_CAPABILITIES",
    "INTERNAL_RESIDENCIES",
    "ConfigurationMismatch",
    "DeploymentConflictError",
    "ExternalEndpointRejected",
    "InferenceBoundaryError",
    "InternalAdapterView",
    "InternalDeploymentSpec",
    "InternalDeploymentView",
    "InternalInferenceAdapter",
    "InvalidCredentialRefError",
    "InvalidDeploymentSpecError",
    "InvalidEndpointError",
    "InvalidInferenceConfigError",
    "ResolvedInternalEndpoint",
    "register_internal_deployment",
    "resolve_internal_endpoint",
    "validate_credentials_ref",
    "validate_internal_endpoint",
    "validate_internal_residency",
]
