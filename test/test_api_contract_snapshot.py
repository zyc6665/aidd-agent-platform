"""守护：``packages/contracts/openapi.json`` 是可用、可解析的契约快照。

不做逐字节 diff：不同环境（是否启用 K8s executor、GPU 探测等）会让 schema 细节变化，
逐字节比对会把「环境差异」误报成「契约过期」。逐字节校验留给本地/CI 的
``python packages/contracts/scripts/export_openapi.py --check``，这里锁定结构性约束。
"""

from __future__ import annotations

import json
from pathlib import Path

CONTRACT = Path(__file__).resolve().parents[1] / "packages" / "contracts" / "openapi.json"


def _load() -> dict:
    assert CONTRACT.is_file(), "packages/contracts/openapi.json 未入库"
    return json.loads(CONTRACT.read_text(encoding="utf-8"))


def test_snapshot_is_openapi_31_with_metadata() -> None:
    schema = _load()
    assert schema["openapi"].startswith("3.1")
    assert schema["info"]["title"]
    assert schema["info"]["version"]


def test_snapshot_covers_platform_entry_points() -> None:
    paths = _load()["paths"]
    # 一条健康检查 + 一组智能体接口 + 一组任务接口，覆盖三类消费方最常用的入口。
    for required in (
        "/api/v1/system/health",
        "/api/v1/agent/sessions",
        "/api/v1/tasks",
    ):
        assert required in paths, f"OpenAPI 快照缺少 {required}"

    assert len(paths) >= 100, f"路径数量异常偏少（{len(paths)}），快照可能被截断"


def test_snapshot_declares_component_schemas() -> None:
    components = _load().get("components", {})
    assert components.get("schemas"), "OpenAPI 快照没有 components.schemas"
