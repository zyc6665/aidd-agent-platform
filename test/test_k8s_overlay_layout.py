"""守护：`deploy/k8s` 的 base/overlays 分层没有串味。

P2 之前所有清单平铺在 `deploy/kubernetes/`，`kubectl apply -k` 一次就把开发环境的
PostgreSQL/Redis/MinIO/Registry 全部建出来。拆成 base + overlays 后，必须保证：

1. base 只含所有环境都要的命名空间与执行 RBAC，绝不能混入任何 `*-dev` 清单；
2. dev overlay 显式引用 base 与四个开发中间件清单，且 NodePort 文件不被默认 apply；
3. prod overlay 只引用 base，镜像/Secret 由部署方按注释注入，不把开发值带进生产；
4. 每个 kustomization 的 resource 路径真实存在，且能被 `kubectl kustomize` 渲染
   （本机有 kubectl 时才跑渲染断言）。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
K8S = ROOT / "deploy" / "k8s"
BASE = K8S / "base"
DEV = K8S / "overlays" / "dev"
PROD = K8S / "overlays" / "prod"


def _kustomization(directory: Path) -> dict:
    path = directory / "kustomization.yaml"
    assert path.is_file(), f"缺少 {path}"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _assert_resources_exist(directory: Path, kustomization: dict) -> None:
    for resource in kustomization.get("resources", []):
        assert (directory / resource).exists(), f"{directory} 的 resource 不存在: {resource}"


def test_base_contains_only_shared_primitives() -> None:
    kustomization = _kustomization(BASE)
    assert set(kustomization["resources"]) == {"namespace.yaml", "execution-rbac.yaml"}
    _assert_resources_exist(BASE, kustomization)

    dev_only = [path.name for path in BASE.iterdir() if path.name.endswith("-dev.yaml")]
    assert dev_only == [], f"base 里混入了开发环境清单: {dev_only}"


def test_dev_overlay_composes_base_and_dev_middleware() -> None:
    kustomization = _kustomization(DEV)
    assert set(kustomization["resources"]) == {
        "../../base",
        "data-services-dev.yaml",
        "minio-dev.yaml",
        "registry-dev.yaml",
        "network-policies-dev.yaml",
    }
    _assert_resources_exist(DEV, kustomization)

    # NodePort 清单保留但不默认启用：宿主访问走 port-forward。
    for nodeport in ("minio-dev-nodeport.yaml", "registry-dev-nodeport.yaml"):
        assert (DEV / nodeport).is_file()
        assert nodeport not in kustomization["resources"]


def test_prod_overlay_is_base_only_and_leaves_values_to_operator() -> None:
    kustomization = _kustomization(PROD)
    assert kustomization["resources"] == ["../../base"]
    _assert_resources_exist(PROD, kustomization)

    # 生产不允许内置 dev 中间件、NodePort 或明文凭据。
    assert "images" not in kustomization or all(
        "example.invalid" not in str(item) for item in kustomization["images"]
    )
    for path in PROD.rglob("*.yaml"):
        content = path.read_text(encoding="utf-8")
        assert "NodePort" not in content, f"{path} 不应包含 NodePort"
        assert "POSTGRES_PASSWORD:" not in content, f"{path} 不应内置数据库密码"


@pytest.mark.skipif(shutil.which("kubectl") is None, reason="本机没有 kubectl")
def test_overlays_render_with_kubectl() -> None:
    def render(directory: Path) -> list[dict]:
        result = subprocess.run(
            ["kubectl", "kustomize", str(directory)],
            capture_output=True,
            text=True,
            check=True,
        )
        return [item for item in yaml.safe_load_all(result.stdout) if item]

    base_objects = render(BASE)
    assert {item["kind"] for item in base_objects} == {
        "Namespace",
        "ServiceAccount",
        "Role",
        "RoleBinding",
    }

    dev_objects = render(DEV)
    dev_names = {item["metadata"]["name"] for item in dev_objects}
    assert {"aidd-postgres", "aidd-redis", "aidd-minio", "aidd-registry"} <= dev_names

    prod_objects = render(PROD)
    assert {item["metadata"]["name"] for item in prod_objects} == {
        item["metadata"]["name"] for item in base_objects
    }
