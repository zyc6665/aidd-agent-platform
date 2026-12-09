"""Kubernetes worker runtime bootstrap tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_in_cluster_provider_reads_service_account_credentials(tmp_path: Path):
    from app.execution.transports.kubernetes_runtime import InClusterSecretProvider

    token_file = tmp_path / "token"
    ca_file = tmp_path / "ca.crt"
    token_file.write_text("worker-token\n", encoding="utf-8")
    ca_file.write_text("CA DATA\n", encoding="utf-8")
    provider = InClusterSecretProvider(
        credential_ref="platform-k8s",
        api_server="https://kubernetes.default.svc",
        token_file=token_file,
        ca_file=ca_file,
    )

    credentials = await provider.resolve("platform-k8s")

    assert credentials.api_server == "https://kubernetes.default.svc"
    assert credentials.token == "worker-token"
    assert credentials.certificate_authority == "CA DATA\n"


@pytest.mark.asyncio
async def test_in_cluster_provider_rejects_wrong_reference_and_missing_files(tmp_path: Path):
    from app.execution.transports.kubernetes_runtime import (
        KubernetesCredentialConfigurationError,
        InClusterSecretProvider,
    )

    provider = InClusterSecretProvider(
        credential_ref="platform-k8s",
        api_server="https://kubernetes.default.svc",
        token_file=tmp_path / "missing-token",
        ca_file=tmp_path / "missing-ca",
    )

    with pytest.raises(KubernetesCredentialConfigurationError, match="credential reference"):
        await provider.resolve("other-cluster")
    with pytest.raises(KubernetesCredentialConfigurationError, match="ServiceAccount"):
        await provider.resolve("platform-k8s")


def test_runtime_factory_keeps_k8s_disabled_by_default(monkeypatch):
    from app.config import Settings
    from app.execution.transports.kubernetes_runtime import build_kubernetes_runtime

    settings = Settings(EXECUTOR_ENABLED_K8S=False)
    runtime = build_kubernetes_runtime(settings)

    assert runtime is None


def test_runtime_scheduling_json_parsers_reject_invalid_payloads():
    from app.execution.transports.kubernetes_runtime import (
        KubernetesCredentialConfigurationError,
        _parse_json_list,
        _parse_json_mapping,
    )

    assert _parse_json_mapping(None, "K8S_ADAPTER_NODE_SELECTOR_JSON") == {}
    assert _parse_json_mapping("", "K8S_ADAPTER_NODE_SELECTOR_JSON") == {}
    assert _parse_json_mapping('{"a":"b"}', "K8S_ADAPTER_NODE_SELECTOR_JSON") == {"a": "b"}
    assert _parse_json_list(None, "K8S_ADAPTER_TOLERATIONS_JSON") == []
    assert _parse_json_list("[]", "K8S_ADAPTER_TOLERATIONS_JSON") == []

    with pytest.raises(KubernetesCredentialConfigurationError, match="valid JSON"):
        _parse_json_mapping("{oops", "K8S_ADAPTER_NODE_SELECTOR_JSON")
    with pytest.raises(KubernetesCredentialConfigurationError, match="JSON object"):
        _parse_json_mapping("[1]", "K8S_ADAPTER_NODE_SELECTOR_JSON")
    with pytest.raises(KubernetesCredentialConfigurationError, match="valid JSON"):
        _parse_json_list("[{oops", "K8S_ADAPTER_TOLERATIONS_JSON")
    with pytest.raises(KubernetesCredentialConfigurationError, match="JSON array"):
        _parse_json_list('{"a":1}', "K8S_ADAPTER_TOLERATIONS_JSON")


def test_runtime_factory_requires_all_platform_bindings_when_enabled():
    from app.config import Settings
    from app.execution.transports.kubernetes_runtime import (
        KubernetesCredentialConfigurationError,
        build_kubernetes_runtime,
    )

    settings = Settings(
        EXECUTOR_ENABLED_K8S=True,
        K8S_ADAPTER_CLUSTER_ALIAS="platform",
        K8S_ADAPTER_NAMESPACE="model-jobs",
        K8S_ADAPTER_CREDENTIAL_REF="platform-k8s",
        K8S_ADAPTER_SERVICE_ACCOUNT="model-runner",
    )

    with pytest.raises(KubernetesCredentialConfigurationError, match="ServiceAccount"):
        build_kubernetes_runtime(settings)


def test_worker_runtime_configurator_does_not_replace_gateway_when_disabled():
    from app.execution.runtime import get_execution_service
    from app.worker.celery_app import configure_managed_execution_runtime

    original = get_execution_service()

    runtime = configure_managed_execution_runtime()

    assert runtime is None
    assert get_execution_service() is original


def test_direct_runtime_configurator_is_gated_by_direct_execution(monkeypatch):
    import app.main as main

    calls = []
    sentinel = object()

    monkeypatch.setattr(main, "use_direct_task_execution", lambda: True)
    monkeypatch.setattr(
        main,
        "configure_managed_execution_runtime",
        lambda: calls.append("configured") or sentinel,
    )

    assert main.configure_direct_managed_execution_runtime() is sentinel
    assert calls == ["configured"]


def test_direct_runtime_configurator_does_not_touch_managed_gateway_when_not_direct(monkeypatch):
    import app.main as main

    calls = []
    monkeypatch.setattr(main, "use_direct_task_execution", lambda: False)
    monkeypatch.setattr(
        main,
        "configure_managed_execution_runtime",
        lambda: calls.append("configured"),
    )

    assert main.configure_direct_managed_execution_runtime() is None
    assert calls == []


def test_runtime_security_context_settings_default_to_least_privilege_baseline():
    from app.config import Settings
    from app.execution.transports.kubernetes_runtime import _security_context_kwargs

    assert _security_context_kwargs(Settings(EXECUTOR_ENABLED_K8S=False)) == {
        "run_as_non_root": False,
        "run_as_user": None,
        "run_as_group": None,
        "fs_group": None,
        "read_only_root_filesystem": False,
    }


def test_runtime_security_context_settings_are_overridable_by_deployment():
    from app.config import Settings
    from app.execution.adapters.kubernetes import KubernetesJobExecutionConfig
    from app.execution.adapters.kubernetes_manifest import _pod_security_context
    from app.execution.transports.kubernetes_runtime import _security_context_kwargs

    settings = Settings(
        EXECUTOR_ENABLED_K8S=False,
        K8S_ADAPTER_RUN_AS_NON_ROOT=True,
        K8S_ADAPTER_RUN_AS_USER=1000,
        K8S_ADAPTER_RUN_AS_GROUP=1000,
        K8S_ADAPTER_FS_GROUP=1000,
        K8S_ADAPTER_READ_ONLY_ROOT_FILESYSTEM=True,
    )

    config = KubernetesJobExecutionConfig(
        cluster_alias="platform",
        namespace="model-jobs",
        credential_ref="platform-k8s",
        service_account="model-runner",
        **_security_context_kwargs(settings),
    )

    assert config.run_as_non_root is True
    assert config.run_as_user == 1000
    assert config.run_as_group == 1000
    assert config.fs_group == 1000
    assert config.read_only_root_filesystem is True
    # 令牌挂载与 seccomp 不是可配置字段，强化项打开后 seccomp 仍为 RuntimeDefault。
    assert "automount_service_account_token" not in KubernetesJobExecutionConfig.model_fields
    assert "seccomp_profile_type" not in KubernetesJobExecutionConfig.model_fields
    assert _pod_security_context(config)["seccompProfile"] == {"type": "RuntimeDefault"}


def test_runtime_security_context_settings_read_k8s_adapter_env(monkeypatch):
    from app.config import Settings
    from app.execution.transports.kubernetes_runtime import _security_context_kwargs

    # 旧的关闭开关即使仍残留在部署环境里也不会被读取。
    monkeypatch.setenv("K8S_ADAPTER_AUTOMOUNT_SERVICE_ACCOUNT_TOKEN", "true")
    monkeypatch.setenv("K8S_ADAPTER_SECCOMP_PROFILE_TYPE", "")
    monkeypatch.setenv("K8S_ADAPTER_RUN_AS_NON_ROOT", "true")
    monkeypatch.setenv("K8S_ADAPTER_RUN_AS_USER", "1001")
    monkeypatch.setenv("K8S_ADAPTER_READ_ONLY_ROOT_FILESYSTEM", "true")

    kwargs = _security_context_kwargs(Settings(EXECUTOR_ENABLED_K8S=False))

    assert set(kwargs) == {
        "run_as_non_root",
        "run_as_user",
        "run_as_group",
        "fs_group",
        "read_only_root_filesystem",
    }
    assert kwargs["run_as_non_root"] is True
    assert kwargs["run_as_user"] == 1001
    assert kwargs["read_only_root_filesystem"] is True
