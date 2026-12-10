"""Secret-isolated Kubernetes Job execution adapter.

The adapter deliberately depends on a transport protocol instead of importing
the Kubernetes SDK. The infrastructure layer can provide a real client while
tests and local development use a deterministic fake transport.
"""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.execution.contracts import (
    ExecutionArtifactCollection,
    ExecutionHandle,
    ExecutionRequest,
    ExecutionState,
    LogChunk,
    ProducedArtifact,
)


class KubernetesCredentials(BaseModel):
    """Resolved credentials kept at the transport boundary only."""

    api_server: str | None = None
    token: str | None = None
    certificate_authority: str | None = None
    # 仅集群外运行时（kubeconfig）会用到。集群内走 ServiceAccount token，这两项为空。
    # 用 PEM 文本而不是文件路径：凭证生命周期由本对象持有，避免调用方约定临时文件位置。
    client_certificate: str | None = None
    client_key: str | None = None

    model_config = ConfigDict(extra="forbid")


class KubernetesJobExecutionConfig(BaseModel):
    """Approved cluster and runtime references for one managed Job."""

    cluster_alias: str = Field(min_length=1, max_length=100)
    namespace: str = Field(min_length=1, max_length=255)
    credential_ref: str = Field(min_length=1, max_length=255)
    service_account: str = Field(min_length=1, max_length=255)
    job_name_prefix: str = Field(default="aidd", min_length=1, max_length=63)
    image_pull_secret_ref: str | None = Field(default=None, max_length=255)
    job_ttl_seconds: int = Field(default=86400, ge=0, le=604800)
    object_storage_endpoint: str | None = Field(default=None, max_length=2048)
    object_storage_bucket: str | None = Field(default=None, max_length=255)
    object_storage_secret_ref: str | None = Field(default=None, max_length=255)
    object_storage_output_prefix: str = Field(
        default="executions",
        min_length=1,
        max_length=512,
    )
    # 部署侧受控的调度定位（docs/24 §10）：资源池定向与污点容忍。
    # 平台统一从 K8S_ADAPTER_* 环境注入，工具与租户不可指定节点拓扑。
    node_selector: dict[str, str] = Field(default_factory=dict)
    tolerations: list[dict[str, Any]] = Field(default_factory=list)
    # GPU 扩展资源名：NVIDIA 集群为 nvidia.com/gpu；海光 DCU 集群切换为
    # device plugin 暴露的资源名（如 hygon.com/dcu）。
    gpu_resource_name: str = Field(default="nvidia.com/gpu", min_length=1, max_length=63)
    # 最小权限基线（附件 3 #3 / Issue #384）：automountServiceAccountToken=false、
    # seccompProfile=RuntimeDefault、禁止提权、丢弃全部 capabilities 由 manifest 无条件
    # 注入，不提供配置开关；以下仅为按镜像改造进度开启的强化项，经 K8S_ADAPTER_* 覆盖。
    # 现有科学计算镜像多数未声明非 root USER，默认不强制，避免 Pod 因
    # CreateContainerConfigError 起不来；镜像完成非 root 改造后由部署侧开启。
    run_as_non_root: bool = False
    run_as_user: int | None = Field(default=None, ge=0, le=2147483647)
    run_as_group: int | None = Field(default=None, ge=0, le=2147483647)
    fs_group: int | None = Field(default=None, ge=0, le=2147483647)
    # 模型常向 /tmp、工作目录写临时文件，默认不启用只读根文件系统。
    read_only_root_filesystem: bool = False

    # extra="forbid"：传入 automount_service_account_token / seccomp_profile_type 等
    # 试图关闭基线的字段会直接校验失败。
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _validate_non_root_identity(self) -> "KubernetesJobExecutionConfig":
        if self.run_as_non_root and self.run_as_user == 0:
            raise ValueError("run_as_user must not be 0 when run_as_non_root is enabled")
        return self

    @field_validator("node_selector")
    @classmethod
    def _validate_node_selector(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not isinstance(key, str) or not key or not isinstance(item, str):
                raise ValueError("node_selector must map non-empty keys to string values")
        return value

    @field_validator("tolerations")
    @classmethod
    def _validate_tolerations(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for item in value:
            if not isinstance(item, dict) or not item:
                raise ValueError("tolerations entries must be non-empty objects")
        return value


class KubernetesSecretProvider(Protocol):
    async def resolve(self, reference: str) -> KubernetesCredentials: ...


class KubernetesJobTransport(Protocol):
    async def submit(
        self,
        request: ExecutionRequest,
        config: KubernetesJobExecutionConfig,
        credentials: KubernetesCredentials,
    ) -> str: ...

    async def status(
        self,
        external_id: str,
        config: KubernetesJobExecutionConfig,
        credentials: KubernetesCredentials,
    ) -> ExecutionState: ...

    async def reconcile(
        self,
        external_id: str,
        config: KubernetesJobExecutionConfig,
        credentials: KubernetesCredentials,
    ) -> ExecutionState: ...

    async def logs(
        self,
        external_id: str,
        cursor: str | None,
        config: KubernetesJobExecutionConfig,
        credentials: KubernetesCredentials,
    ) -> tuple[str, str | None]: ...

    async def cancel(
        self,
        external_id: str,
        config: KubernetesJobExecutionConfig,
        credentials: KubernetesCredentials,
    ) -> None: ...

    async def collect_artifacts(
        self,
        external_id: str,
        config: KubernetesJobExecutionConfig,
        credentials: KubernetesCredentials,
    ) -> list[ProducedArtifact]: ...

    async def collect_result(
        self,
        external_id: str,
        config: KubernetesJobExecutionConfig,
        credentials: KubernetesCredentials,
    ) -> ExecutionArtifactCollection: ...


class KubernetesJobExecutionAdapter:
    """Adapter for one Kubernetes Job lifecycle."""

    def __init__(
        self,
        *,
        config: KubernetesJobExecutionConfig,
        secret_provider: KubernetesSecretProvider,
        transport: KubernetesJobTransport,
    ):
        self._config = config
        self._secret_provider = secret_provider
        self._transport = transport

    async def _credentials(self) -> KubernetesCredentials:
        return await self._secret_provider.resolve(self._config.credential_ref)

    @staticmethod
    def _redact(value: str, credentials: KubernetesCredentials) -> str:
        redacted = value
        for secret in (credentials.token, credentials.certificate_authority):
            if secret:
                redacted = redacted.replace(secret, "[REDACTED]")
        return redacted

    async def submit(self, request: ExecutionRequest) -> ExecutionHandle:
        credentials = await self._credentials()
        external_id = await self._transport.submit(request, self._config, credentials)
        return ExecutionHandle(
            execution_id=external_id,
            external_id=external_id,
            state=ExecutionState.QUEUED,
        )

    async def status(self, execution_id: str) -> ExecutionState:
        return await self._transport.status(
            execution_id,
            self._config,
            await self._credentials(),
        )

    async def reconcile(self, execution_id: str) -> ExecutionState:
        return await self._transport.reconcile(
            execution_id,
            self._config,
            await self._credentials(),
        )

    async def exists(self, execution_id: str) -> bool:
        """Report whether the underlying Job is still present.

        Returns ``True`` when the transport cannot answer (older transports and
        test doubles do not implement ``job_exists``) so that an unknown answer
        keeps the existing behaviour instead of silently inventing a terminal
        state.
        """
        job_exists = getattr(self._transport, "job_exists", None)
        if job_exists is None:
            return True
        return await job_exists(
            execution_id,
            self._config,
            await self._credentials(),
        )

    async def logs(self, execution_id: str, cursor: str | None = None) -> LogChunk:
        credentials = await self._credentials()
        content, next_cursor = await self._transport.logs(
            execution_id,
            cursor,
            self._config,
            credentials,
        )
        return LogChunk(
            content=self._redact(content, credentials),
            next_cursor=next_cursor,
        )

    async def cancel(self, execution_id: str) -> None:
        await self._transport.cancel(
            execution_id,
            self._config,
            await self._credentials(),
        )

    async def collect_artifacts(self, execution_id: str) -> list[ProducedArtifact]:
        return await self._transport.collect_artifacts(
            execution_id,
            self._config,
            await self._credentials(),
        )

    async def collect_result(self, execution_id: str) -> ExecutionArtifactCollection:
        collect_result = getattr(self._transport, "collect_result", None)
        if collect_result is None:
            return ExecutionArtifactCollection(
                artifacts=tuple(await self.collect_artifacts(execution_id))
            )
        return await collect_result(
            execution_id,
            self._config,
            await self._credentials(),
        )
