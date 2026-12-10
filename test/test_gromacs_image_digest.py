"""GROMACS / gmx_MMPBSA 镜像 digest 与契约守护（`docs/26` H-1/H-3 及 1.1.0 复合物 MD 扩展）。

digest 与输入/参数契约同时出现在迁移文件（`20261110_01` / `20261127_01`）与启动期
种数据中，这里把两处对齐关系钉成断言。
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy import create_engine, text as sa_text

from app.services.platform_tool_seeding import build_platform_tool_specs

_VERSIONS_DIR = Path(__file__).resolve().parents[1] / "apps" / "api" / "alembic" / "versions"


def _load_migration_module(filename: str):
    spec = importlib.util.spec_from_file_location(f"_digest_guard_{filename}", _VERSIONS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _spec_by_slug() -> dict:
    return {spec.slug: spec for spec in build_platform_tool_specs()}


def test_seeded_configs_pin_the_rebuilt_digests() -> None:
    mmpbsa_mod = _load_migration_module("20261110_01_gromacs_image_refresh.py")
    gromacs_mod = _load_migration_module("20261127_01_gromacs_complex_interactions.py")
    specs = _spec_by_slug()

    expected = {
        "gmx-mmpbsa": mmpbsa_mod.NEW_DIGESTS["gmx-mmpbsa"][1],
        "gromacs-md": gromacs_mod.NEW_DIGEST,
    }
    for slug, new_digest in expected.items():
        config = specs[slug].config
        assert config["image"].endswith(f"@{new_digest}"), f"{slug} 的 image 未指向新 digest"
        manifest = config["tool_package_manifest"]
        for slot in ("primary", "fallback"):
            entry = manifest["runtime"]["artifacts"][slot]
            assert entry["image_digest"] == new_digest, f"{slug}.{slot} 仍钉旧 digest"
            assert entry["image"].endswith(f"@{new_digest}")
        for variant in manifest["variants"]:
            if variant.get("image"):
                assert variant["image"].endswith(f"@{new_digest}"), f"{slug} variant 仍钉旧 digest"


def test_seeded_versions_match_the_migration_changelog() -> None:
    mmpbsa_mod = _load_migration_module("20261110_01_gromacs_image_refresh.py")
    gromacs_mod = _load_migration_module("20261127_01_gromacs_complex_interactions.py")
    long_run_mod = _load_migration_module("20261130_02_gromacs_md_long_run_limits.py")
    specs = _spec_by_slug()

    assert specs["gmx-mmpbsa"].version == mmpbsa_mod.NEW_VERSION
    assert specs["gmx-mmpbsa"].changelog == mmpbsa_mod.NEW_CHANGELOG
    assert specs["gromacs-md"].version == gromacs_mod.NEW_VERSION
    assert specs["gromacs-md"].changelog == gromacs_mod.NEW_CHANGELOG
    # 种数据在 1.1.0 schema 之上折叠了 20261130_02（200 ns 上限 + output_interval）。
    expected_schema = copy.deepcopy(gromacs_mod.NEW_SCHEMA)
    assert long_run_mod.patch_gromacs_long_run_schema(expected_schema, forward=True)
    manifest = specs["gromacs-md"].config["tool_package_manifest"]
    assert manifest["artifacts"]["inputs"] == gromacs_mod.NEW_INPUTS
    assert manifest["parameters_schema"] == expected_schema
    assert specs["gromacs-md"].config["parameters_schema"] == expected_schema


def test_seeded_gromacs_md_supports_200ns_runs() -> None:
    schema = _spec_by_slug()["gromacs-md"].config["parameters_schema"]
    manifest_schema = _spec_by_slug()["gromacs-md"].config["tool_package_manifest"]["parameters_schema"]
    for candidate in (schema, manifest_schema):
        assert candidate["properties"]["nsteps"]["maximum"] == 100000000
        assert candidate["properties"]["output_interval"]["default"] == 500
        assert candidate["properties"]["output_interval"]["maximum"] == 100000


def test_long_run_migration_patch_round_trips() -> None:
    gromacs_mod = _load_migration_module("20261127_01_gromacs_complex_interactions.py")
    long_run_mod = _load_migration_module("20261130_02_gromacs_md_long_run_limits.py")
    schema = copy.deepcopy(gromacs_mod.NEW_SCHEMA)

    assert long_run_mod.patch_gromacs_long_run_schema(schema, forward=True)
    assert schema["properties"]["nsteps"]["maximum"] == long_run_mod.NEW_NSTEPS_MAX
    assert long_run_mod.patch_gromacs_long_run_schema(schema, forward=False)
    assert schema == gromacs_mod.NEW_SCHEMA


def _config_json(schema: dict) -> str:
    return json.dumps(
        {
            "type": "k8s_job",
            "parameters_schema": copy.deepcopy(schema),
            "tool_package_manifest": {"parameters_schema": copy.deepcopy(schema)},
        },
        ensure_ascii=False,
    )


def _sqlite_engine(versions: list[tuple[str, str]], current_version_id: str, slug: str):
    """Minimal real SQLite schema so the migration helpers exercise real SQL."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa_text(
                "CREATE TABLE tools (id TEXT PRIMARY KEY, slug TEXT NOT NULL, "
                "current_version_id TEXT)"
            )
        )
        conn.execute(
            sa_text(
                "CREATE TABLE tool_versions (id TEXT PRIMARY KEY, tool_id TEXT NOT NULL, "
                "config TEXT NOT NULL, updated_at TIMESTAMP)"
            )
        )
        conn.execute(
            sa_text(
                "INSERT INTO tools (id, slug, current_version_id) "
                "VALUES ('tool-1', :slug, :current)"
            ),
            {"slug": slug, "current": current_version_id},
        )
        for version_id, config in versions:
            conn.execute(
                sa_text(
                    "INSERT INTO tool_versions (id, tool_id, config) "
                    "VALUES (:id, 'tool-1', :config)"
                ),
                {"id": version_id, "config": config},
            )
    return engine


def _read_config(engine, version_id: str) -> dict:
    with engine.connect() as conn:
        raw = conn.execute(
            sa_text("SELECT config FROM tool_versions WHERE id = :id"),
            {"id": version_id},
        ).scalar_one()
    return json.loads(raw)


def _run_migration(engine, long_run_mod, *, forward: bool) -> None:
    with engine.begin() as conn:
        long_run_mod._rewrite_versions(
            conn,
            long_run_mod.SLUG,
            long_run_mod.patch_gromacs_long_run_schema,
            forward=forward,
        )


def test_long_run_upgrade_only_rewrites_current_version() -> None:
    gromacs_mod = _load_migration_module("20261127_01_gromacs_complex_interactions.py")
    long_run_mod = _load_migration_module("20261130_02_gromacs_md_long_run_limits.py")
    vanilla = copy.deepcopy(gromacs_mod.NEW_SCHEMA)
    engine = _sqlite_engine(
        [("version-old", _config_json(vanilla)), ("version-current", _config_json(vanilla))],
        current_version_id="version-current",
        slug=long_run_mod.SLUG,
    )

    _run_migration(engine, long_run_mod, forward=True)

    old = _read_config(engine, "version-old")
    current = _read_config(engine, "version-current")
    assert old["parameters_schema"]["properties"]["nsteps"]["maximum"] == 500000
    assert current["parameters_schema"]["properties"]["nsteps"]["maximum"] == 100000000


def test_long_run_downgrade_restores_upgraded_version_after_current_moves() -> None:
    """升级后若又发布了新版本，回滚仍要还原真正被升级过的旧版本。"""
    gromacs_mod = _load_migration_module("20261127_01_gromacs_complex_interactions.py")
    long_run_mod = _load_migration_module("20261130_02_gromacs_md_long_run_limits.py")
    vanilla = copy.deepcopy(gromacs_mod.NEW_SCHEMA)
    engine = _sqlite_engine(
        [("version-old", _config_json(vanilla)), ("version-new", _config_json(vanilla))],
        current_version_id="version-old",
        slug=long_run_mod.SLUG,
    )
    _run_migration(engine, long_run_mod, forward=True)

    upgraded = _read_config(engine, "version-old")
    assert upgraded["parameters_schema"]["properties"]["nsteps"]["maximum"] == 100000000
    # 升级后发布的新版本继承了新契约，并成为 current_version。
    with engine.begin() as conn:
        conn.execute(
            sa_text("UPDATE tool_versions SET config = :config WHERE id = 'version-new'"),
            {"config": json.dumps(upgraded, ensure_ascii=False)},
        )
        conn.execute(
            sa_text("UPDATE tools SET current_version_id = 'version-new' WHERE id = 'tool-1'")
        )

    _run_migration(engine, long_run_mod, forward=False)

    old_config = _read_config(engine, "version-old")
    assert old_config["parameters_schema"] == gromacs_mod.NEW_SCHEMA
    assert old_config["tool_package_manifest"]["parameters_schema"] == gromacs_mod.NEW_SCHEMA
    # 升级后新建的版本没有备份记录，保持发布时的契约，不被回滚误改。
    new_config = _read_config(engine, "version-new")
    assert new_config["parameters_schema"]["properties"]["nsteps"]["maximum"] == 100000000
    assert long_run_mod.BACKUP_TABLE not in set(sa.inspect(engine).get_table_names())


def test_long_run_downgrade_restores_pre_existing_custom_schema() -> None:
    """升级前就有的自定义上限/输出间隔，回滚后必须原样恢复。"""
    gromacs_mod = _load_migration_module("20261127_01_gromacs_complex_interactions.py")
    long_run_mod = _load_migration_module("20261130_02_gromacs_md_long_run_limits.py")
    custom = copy.deepcopy(gromacs_mod.NEW_SCHEMA)
    custom["properties"]["nsteps"]["maximum"] = 12345
    custom["properties"]["nsteps"]["description"] = "custom limit"
    custom["properties"]["output_interval"] = {
        "type": "integer",
        "minimum": 2,
        "default": 1000,
    }
    engine = _sqlite_engine(
        [("version-custom", _config_json(custom))],
        current_version_id="version-custom",
        slug=long_run_mod.SLUG,
    )
    _run_migration(engine, long_run_mod, forward=True)

    upgraded = _read_config(engine, "version-custom")
    assert upgraded["parameters_schema"]["properties"]["nsteps"]["maximum"] == 100000000
    assert upgraded["parameters_schema"]["properties"]["output_interval"]["default"] == 500

    _run_migration(engine, long_run_mod, forward=False)

    assert _read_config(engine, "version-custom") == json.loads(_config_json(custom))


def test_long_run_downgrade_does_not_touch_versions_outside_backup() -> None:
    """从未被升级触及的历史版本，即使值恰好等于迁移写入值也不应被回滚。"""
    gromacs_mod = _load_migration_module("20261127_01_gromacs_complex_interactions.py")
    long_run_mod = _load_migration_module("20261130_02_gromacs_md_long_run_limits.py")
    target = copy.deepcopy(gromacs_mod.NEW_SCHEMA)
    target["properties"]["nsteps"]["maximum"] = long_run_mod.NEW_NSTEPS_MAX
    target["properties"]["nsteps"]["description"] = long_run_mod.NEW_NSTEPS_DESC
    target["properties"]["output_interval"] = copy.deepcopy(
        long_run_mod.OUTPUT_INTERVAL_PROPERTY
    )
    engine = _sqlite_engine(
        [("version-history", _config_json(target))],
        current_version_id="version-history",
        slug=long_run_mod.SLUG,
    )

    _run_migration(engine, long_run_mod, forward=False)

    assert _read_config(engine, "version-history") == json.loads(_config_json(target))


def test_gromacs_and_mmpbsa_point_at_different_images() -> None:
    specs = _spec_by_slug()
    gromacs = specs["gromacs-md"].config["image"]
    mmpbsa = specs["gmx-mmpbsa"].config["image"]

    assert "/aidd/compute-gromacs@" in gromacs
    assert "/aidd/compute-gmx-mmpbsa@" in mmpbsa
