"""Worker-side Kubernetes client bootstrap.

支持两种凭证来源，适配器与业务代码对二者完全无感：

* **集群内**（生产形态）：从 Pod 的 ServiceAccount 目录读 token / CA。
* **集群外**（开发与交付验证）：从运维提供的 kubeconfig 读 token 或客户端证书。
  平台进程跑在 Windows 工作站、算力跑在远程 k3s 时只能走这条路。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.execution.adapters.kubernetes import (
    KubernetesCredentials,
    KubernetesJobExecutionAdapter,
    KubernetesJobExecutionConfig,
    KubernetesSecretProvider,
)
from app.execution.service import ExecutionService
from app.execution.transports.kubernetes_artifacts import (
    KubernetesArtifactCollector,
    KubernetesObjectStorageConfig,
)
from app.execution.transports.kubernetes_http import KubernetesHttpTransport
from app.execution.transports.kubernetes_kubeconfig import (
    KubeconfigSecretProvider,
    build_ssl_context,
    load_kubeconfig_credentials,
    release_temp_files,
)


class KubernetesCredentialConfigurationError(RuntimeError):
    """Raised when the worker cannot safely load its cluster credentials."""


class InClusterSecretProvider(KubernetesSecretProvider):
    """Resolve one approved credential reference from a Pod ServiceAccount."""

    def __init__(
        self,
        *,
        credential_ref: str,
        api_server: str,
        token_file: Path,
        ca_file: Path,
    ):
        self._credential_ref = credential_ref
        self._api_server = api_server
        self._token_file = Path(token_file)
        self._ca_file = Path(ca_file)

    async def resolve(self, reference: str) -> KubernetesCredentials:
        if reference != self._credential_ref:
            raise KubernetesCredentialConfigurationError(
                f"unexpected Kubernetes credential reference: {reference}"
            )
        try:
            token = self._token_file.read_text(encoding="utf-8").strip()
            ca = self._ca_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise KubernetesCredentialConfigurationError(
                "Kubernetes ServiceAccount token/CA files are unavailable"
            ) from exc
        if not token or not ca:
            raise KubernetesCredentialConfigurationError(
                "Kubernetes ServiceAccount token/CA files must not be empty"
            )
        return KubernetesCredentials(
            api_server=self._api_server,
            token=token,
            certificate_authority=ca,
        )


@dataclass
class KubernetesRuntime:
    """Own the HTTP client and Gateway registered in one worker process."""

    service: ExecutionService
    client: httpx.AsyncClient
    out_of_cluster: bool = False
    temp_files: list[str] = field(default_factory=list)

    async def close(self) -> None:
        await self.client.aclose()
        if self.out_of_cluster:
            release_temp_files()


def _parse_json_mapping(raw: str | None, name: str) -> dict[str, str]:
    """解析部署侧注入的 JSON 对象配置（当前用于 nodeSelector）。"""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise KubernetesCredentialConfigurationError(f"{name} must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise KubernetesCredentialConfigurationError(f"{name} must be a JSON object")
    return parsed


def _parse_json_list(raw: str | None, name: str) -> list[dict[str, Any]]:
    """解析部署侧注入的 JSON 数组配置（当前用于 tolerations）。"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise KubernetesCredentialConfigurationError(f"{name} must be valid JSON") from exc
    if not isinstance(parsed, list):
        raise KubernetesCredentialConfigurationError(f"{name} must be a JSON array")
    return parsed


def _security_context_kwargs(settings: Any) -> dict[str, Any]:
    """从部署侧 K8S_ADAPTER_* 配置读取 Job Pod 可调强化项。

    令牌隔离（automountServiceAccountToken=false）与 seccompProfile=RuntimeDefault
    由 manifest 无条件强制，这里不读取也不传递任何可关闭它们的配置。
    """
    return {
        "run_as_non_root": bool(getattr(settings, "K8S_ADAPTER_RUN_AS_NON_ROOT", False)),
        "run_as_user": getattr(settings, "K8S_ADAPTER_RUN_AS_USER", None),
        "run_as_group": getattr(settings, "K8S_ADAPTER_RUN_AS_GROUP", None),
        "fs_group": getattr(settings, "K8S_ADAPTER_FS_GROUP", None),
        "read_only_root_filesystem": bool(
            getattr(settings, "K8S_ADAPTER_READ_ONLY_ROOT_FILESYSTEM", False)
        ),
    }


def _build_in_cluster(settings: Any) -> tuple[KubernetesSecretProvider, httpx.AsyncClient]:
    token_file = Path(
        getattr(
            settings,
            "K8S_ADAPTER_TOKEN_FILE",
            "/var/run/secrets/kubernetes.io/serviceaccount/token",
        )
    )
    ca_file = Path(
        getattr(
            settings,
            "K8S_ADAPTER_CA_FILE",
            "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
        )
    )
    if not token_file.is_file() or not ca_file.is_file():
        raise KubernetesCredentialConfigurationError(
            "Kubernetes ServiceAccount token/CA files are unavailable"
        )
    api_server = (
        getattr(settings, "K8S_ADAPTER_API_SERVER", None)
        or "https://kubernetes.default.svc"
    )
    provider = InClusterSecretProvider(
        credential_ref=settings.K8S_ADAPTER_CREDENTIAL_REF,
        api_server=api_server,
        token_file=token_file,
        ca_file=ca_file,
    )
    client = httpx.AsyncClient(
        verify=str(ca_file),
        timeout=float(getattr(settings, "K8S_ADAPTER_REQUEST_TIMEOUT_SECONDS", 30)),
        trust_env=bool(getattr(settings, "K8S_ADAPTER_TRUST_ENV", False)),
    )
    return provider, client


def _build_out_of_cluster(
    settings: Any, kubeconfig_path: str
) -> tuple[KubernetesSecretProvider, httpx.AsyncClient]:
    credentials = load_kubeconfig_credentials(
        kubeconfig_path,
        context=getattr(settings, "K8S_ADAPTER_KUBECONFIG_CONTEXT", None),
    )
    provider = KubeconfigSecretProvider(
        credential_ref=settings.K8S_ADAPTER_CREDENTIAL_REF,
        credentials=credentials,
    )
    client = httpx.AsyncClient(
        verify=build_ssl_context(credentials),
        timeout=float(getattr(settings, "K8S_ADAPTER_REQUEST_TIMEOUT_SECONDS", 30)),
        trust_env=bool(getattr(settings, "K8S_ADAPTER_TRUST_ENV", False)),
    )
    return provider, client


def build_kubernetes_runtime(settings: Any) -> KubernetesRuntime | None:
    """Build the managed K8s Gateway when the feature flag is enabled."""
    if not settings.EXECUTOR_ENABLED_K8S:
        return None

    required = {
        "K8S_ADAPTER_CLUSTER_ALIAS": settings.K8S_ADAPTER_CLUSTER_ALIAS,
        "K8S_ADAPTER_NAMESPACE": settings.K8S_ADAPTER_NAMESPACE,
        "K8S_ADAPTER_CREDENTIAL_REF": settings.K8S_ADAPTER_CREDENTIAL_REF,
        "K8S_ADAPTER_SERVICE_ACCOUNT": settings.K8S_ADAPTER_SERVICE_ACCOUNT,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise KubernetesCredentialConfigurationError(
            "Kubernetes runtime requires: " + ", ".join(missing)
        )

    kubeconfig_path = getattr(settings, "K8S_ADAPTER_KUBECONFIG", None)
    out_of_cluster = bool(kubeconfig_path)
    if out_of_cluster:
        provider, client = _build_out_of_cluster(settings, kubeconfig_path)
    else:
        provider, client = _build_in_cluster(settings)

    object_storage_endpoint = getattr(settings, "K8S_ADAPTER_OBJECT_STORAGE_ENDPOINT", None)
    object_storage_bucket = getattr(settings, "K8S_ADAPTER_OBJECT_STORAGE_BUCKET", None)
    object_storage_secret_ref = getattr(settings, "K8S_ADAPTER_OBJECT_STORAGE_SECRET_REF", None)
    if settings.STORAGE_BACKEND != "minio":
        raise KubernetesCredentialConfigurationError(
            "Kubernetes runtime requires STORAGE_BACKEND=minio for artifact collection"
        )
    if not object_storage_endpoint or not object_storage_bucket or not object_storage_secret_ref:
        raise KubernetesCredentialConfigurationError(
            "Kubernetes runtime requires object-storage endpoint, bucket, and Secret ref"
        )
    from app.storage.minio_backend import MinIOStorageBackend

    object_storage = MinIOStorageBackend()
    collector = KubernetesArtifactCollector(
        object_storage,
        storage_config=KubernetesObjectStorageConfig(
            output_prefix=getattr(
                settings,
                "K8S_ADAPTER_OBJECT_STORAGE_OUTPUT_PREFIX",
                "executions",
            )
        ),
        staging_root=Path(
            getattr(
                settings,
                "K8S_ADAPTER_OBJECT_STORAGE_STAGING_ROOT",
                "/tmp/aidd-k8s-artifacts",
            )
        ),
    )

    async def collect_artifacts(external_id, config, credentials):
        return await collector.collect(external_id, config)

    transport = KubernetesHttpTransport(
        client=client,
        artifact_collector=collect_artifacts,
    )
    adapter = KubernetesJobExecutionAdapter(
        config=KubernetesJobExecutionConfig(
            cluster_alias=settings.K8S_ADAPTER_CLUSTER_ALIAS,
            namespace=settings.K8S_ADAPTER_NAMESPACE,
            credential_ref=settings.K8S_ADAPTER_CREDENTIAL_REF,
            service_account=settings.K8S_ADAPTER_SERVICE_ACCOUNT,
            job_name_prefix=settings.K8S_ADAPTER_JOB_NAME_PREFIX,
            # 已结束 Job 的保留时长。日志已在任务终态时归档进 task_logs
            # （services/runtime_logs.py），这里不必再留一整天。
            job_ttl_seconds=settings.K8S_ADAPTER_JOB_TTL_SECONDS,
            object_storage_endpoint=object_storage_endpoint,
            object_storage_bucket=object_storage_bucket,
            object_storage_secret_ref=object_storage_secret_ref,
            object_storage_output_prefix=getattr(
                settings,
                "K8S_ADAPTER_OBJECT_STORAGE_OUTPUT_PREFIX",
                "executions",
            ),
            node_selector=_parse_json_mapping(
                getattr(settings, "K8S_ADAPTER_NODE_SELECTOR_JSON", None),
                "K8S_ADAPTER_NODE_SELECTOR_JSON",
            ),
            tolerations=_parse_json_list(
                getattr(settings, "K8S_ADAPTER_TOLERATIONS_JSON", None),
                "K8S_ADAPTER_TOLERATIONS_JSON",
            ),
            gpu_resource_name=getattr(
                settings,
                "K8S_ADAPTER_GPU_RESOURCE_NAME",
                "nvidia.com/gpu",
            ),
            # 最小权限基线（附件 3 #3），默认值见 KubernetesJobExecutionConfig。
            **_security_context_kwargs(settings),
        ),
        secret_provider=provider,
        transport=transport,
    )
    return KubernetesRuntime(
        service=ExecutionService({"k8s_job": adapter}),
        client=client,
        out_of_cluster=out_of_cluster,
    )
