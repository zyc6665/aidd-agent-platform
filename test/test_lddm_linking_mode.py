"""LDDM ``linking`` 契约迁移的守护测试。

不依赖真实数据库：用 SQLite 造出 ``tools`` / ``tool_versions`` 两行，验证
upgrade 给 ``generation_mode.enum`` 补 ``linking``、同步说明文案、替换镜像
digest（就地改版本与 changelog），downgrade 再对称恢复。LDDM 不在启动必备
清单里，因此还要验证“库里没有该工具”时迁移是干净的空操作。
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_VERSIONS_DIR = Path(__file__).resolve().parents[1] / "apps" / "api" / "alembic" / "versions"


def _load_migration_module():
    path = _VERSIONS_DIR / "20261201_02_lddm_linking_mode.py"
    spec = importlib.util.spec_from_file_location("_lddm_linking_mode", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _base_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "generation_mode": {
                "type": "string",
                "enum": ["denovo", "fragment", "dock"],
                "default": "denovo",
                "description": (
                    "denovo：从头分子生成；fragment：固定片段生长/连接；"
                    "dock：口袋内全配体或局部对接。"
                ),
            },
            "n_samples": {"type": "integer", "default": 10},
        },
        "additionalProperties": False,
    }


def _create_tables(conn) -> None:
    conn.execute(
        sa.text("CREATE TABLE tools (id TEXT PRIMARY KEY, slug TEXT NOT NULL, current_version_id TEXT)")
    )
    conn.execute(
        sa.text(
            "CREATE TABLE tool_versions ("
            "id TEXT PRIMARY KEY, version TEXT, changelog TEXT, config TEXT, updated_at DATETIME)"
        )
    )


def _insert_tool(conn, module, schema: dict, *, version: str | None = None, changelog: str | None = None) -> None:
    old_image = f"registry.local/aidd/compute-lddm@{module.OLD_DIGEST}"
    config = {
        "parameters_schema": schema,
        "runtime": {"image": old_image},
        "tool_package_manifest": {
            "parameters_schema": json.loads(json.dumps(schema)),
            "runtime": {
                "artifacts": {
                    "primary": {"image": old_image, "image_digest": module.OLD_DIGEST},
                }
            },
            "variants": [{"name": "nvidia-cuda", "image": old_image}],
        },
    }
    conn.execute(
        sa.text("INSERT INTO tools (id, slug, current_version_id) VALUES ('t1', :slug, 'v1')"),
        {"slug": module.SLUG},
    )
    conn.execute(
        sa.text(
            "INSERT INTO tool_versions (id, version, changelog, config, updated_at) "
            "VALUES ('v1', :version, :changelog, :config, :now)"
        ),
        {
            "version": version if version is not None else module.PREV_VERSION,
            "changelog": changelog if changelog is not None else module.PREV_CHANGELOG,
            "config": json.dumps(config),
            "now": datetime.now(timezone.utc).replace(tzinfo=None),
        },
    )


def _assert_digest(config: dict, module, digest: str) -> None:
    assert config["runtime"]["image"].endswith(digest)
    primary = config["tool_package_manifest"]["runtime"]["artifacts"]["primary"]
    assert primary["image"].endswith(digest)
    assert primary["image_digest"] == digest
    assert config["tool_package_manifest"]["variants"][0]["image"].endswith(digest)


def _run(module, conn, action: str) -> None:
    original = module.op
    module.op = Operations(MigrationContext.configure(conn))
    try:
        getattr(module, action)()
    finally:
        module.op = original


def test_lddm_linking_migration_round_trip(tmp_path) -> None:
    module = _load_migration_module()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'lddm_linking.db'}")
    with engine.begin() as conn:
        _create_tables(conn)
        _insert_tool(conn, module, _base_schema())

        _run(module, conn, "upgrade")
        row = conn.execute(
            sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
        ).one()
        config = json.loads(row[2])
        for schema in (
            config["parameters_schema"],
            config["tool_package_manifest"]["parameters_schema"],
        ):
            mode = schema["properties"]["generation_mode"]
            assert mode["enum"] == ["denovo", "fragment", "linking", "dock"]
            assert mode["description"] == module.NEW_DESCRIPTION
        assert row[0] == module.NEW_VERSION
        assert row[1] == module.NEW_CHANGELOG
        _assert_digest(config, module, module.NEW_DIGEST)

        _run(module, conn, "downgrade")
        row = conn.execute(
            sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
        ).one()
        config = json.loads(row[2])
        for schema in (
            config["parameters_schema"],
            config["tool_package_manifest"]["parameters_schema"],
        ):
            mode = schema["properties"]["generation_mode"]
            assert mode["enum"] == ["denovo", "fragment", "dock"]
            assert mode["description"] == module.PREV_DESCRIPTION
        assert row[0] == module.PREV_VERSION
        assert row[1] == module.PREV_CHANGELOG
        _assert_digest(config, module, module.OLD_DIGEST)
    engine.dispose()


def test_lddm_linking_migration_keeps_unexpected_version(tmp_path) -> None:
    module = _load_migration_module()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'lddm_version_guard.db'}")
    with engine.begin() as conn:
        _create_tables(conn)
        _insert_tool(conn, module, _base_schema(), version="1.0.1-k8s-gpu+hotfix", changelog="hotfix")

        _run(module, conn, "upgrade")
        row = conn.execute(
            sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
        ).one()
        config = json.loads(row[2])
        assert row[0] == "1.0.1-k8s-gpu+hotfix"
        assert row[1] == "hotfix"
        assert "linking" in config["parameters_schema"]["properties"]["generation_mode"]["enum"]
        _assert_digest(config, module, module.NEW_DIGEST)

        _run(module, conn, "downgrade")
        row = conn.execute(
            sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
        ).one()
        config = json.loads(row[2])
        assert row[0] == "1.0.1-k8s-gpu+hotfix"
        assert row[1] == "hotfix"
        assert "linking" not in config["parameters_schema"]["properties"]["generation_mode"]["enum"]
        _assert_digest(config, module, module.OLD_DIGEST)
    engine.dispose()


def test_lddm_linking_migration_noops_when_tool_absent(tmp_path) -> None:
    module = _load_migration_module()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'lddm_missing.db'}")
    with engine.begin() as conn:
        _create_tables(conn)
        _run(module, conn, "upgrade")
        _run(module, conn, "downgrade")
        assert conn.execute(sa.text("SELECT COUNT(*) FROM tools")).scalar_one() == 0
    engine.dispose()
