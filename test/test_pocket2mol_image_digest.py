"""Pocket2Mol 增量适配镜像 digest 与迁移对齐守护。"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.services.platform_tool_seeding import build_platform_tool_specs

_VERSIONS_DIR = Path(__file__).resolve().parents[1] / "apps" / "api" / "alembic" / "versions"


def _load_migration_module(filename: str):
    spec = importlib.util.spec_from_file_location(f"_p2m_digest_{filename}", _VERSIONS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_image_digest(config: dict, digest: str) -> None:
    """断言所有镜像引用点（顶层、primary/fallback、variants）都指向 digest。"""
    assert config["image"].endswith(f"@{digest}")
    manifest = config["tool_package_manifest"]
    for slot in ("primary", "fallback"):
        entry = manifest["runtime"]["artifacts"][slot]
        assert entry["image_digest"] == digest
        assert entry["image"].endswith(f"@{digest}")
    for variant in manifest["variants"]:
        if variant.get("image"):
            assert variant["image"].endswith(f"@{digest}")


def test_seeded_config_pins_rebuilt_adaptor_digest() -> None:
    module = _load_migration_module("20261201_01_pocket2mol_taskset_digest.py")
    specs = {spec.slug: spec for spec in build_platform_tool_specs()}

    spec = specs[module.SLUG]
    _assert_image_digest(spec.config, module.NEW_DIGEST)
    assert spec.version == module.NEW_VERSION
    assert spec.changelog == module.NEW_CHANGELOG


def test_migration_upgrade_and_downgrade_round_trip(tmp_path) -> None:
    prev_mod = _load_migration_module("20261130_01_pocket2mol_sampling_params.py")
    curr_mod = _load_migration_module("20261201_01_pocket2mol_taskset_digest.py")

    db_path = tmp_path / "p2m_mig.db"
    engine = sa.create_engine(f"sqlite:///{db_path}")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    seeded_config = {
        "image": f"10.202.2.228:30500/aidd/compute-pocket2mol@{curr_mod.OLD_DIGEST}",
        "description": f"built from {curr_mod.OLD_DIGEST}",
        "tool_package_manifest": {
            "runtime": {
                "artifacts": {
                    "primary": {
                        "image": f"10.202.2.228:30500/aidd/compute-pocket2mol@{curr_mod.OLD_DIGEST}",
                        "image_digest": curr_mod.OLD_DIGEST,
                    },
                    "fallback": {
                        "image": f"10.202.2.228:30500/aidd/compute-pocket2mol@{curr_mod.OLD_DIGEST}",
                        "image_digest": curr_mod.OLD_DIGEST,
                    },
                }
            },
            "variants": [
                {"name": "default", "image": f"10.202.2.228:30500/aidd/compute-pocket2mol@{curr_mod.OLD_DIGEST}"}
            ],
        },
    }

    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE tools (id TEXT PRIMARY KEY, slug TEXT NOT NULL, current_version_id TEXT)"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE tool_versions "
                "(id TEXT PRIMARY KEY, version TEXT, changelog TEXT, config TEXT, updated_at DATETIME)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO tools (id, slug, current_version_id) VALUES ('t1', :slug, 'v1')"
            ),
            {"slug": curr_mod.SLUG},
        )
        conn.execute(
            sa.text(
                "INSERT INTO tool_versions (id, version, changelog, config, updated_at) "
                "VALUES ('v1', :ver, :cl, :cfg, :now)"
            ),
            {
                "ver": prev_mod.NEW_VERSION,
                "cl": curr_mod.OLD_CHANGELOG,
                "cfg": json.dumps(seeded_config),
                "now": now,
            },
        )

        orig_op = curr_mod.op
        ctx = MigrationContext.configure(conn)
        curr_mod.op = Operations(ctx)
        try:
            curr_mod.upgrade()
            row_up = conn.execute(
                sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
            ).one()
            config_up = json.loads(row_up[2])
            _assert_image_digest(config_up, curr_mod.NEW_DIGEST)
            # 自由文本里出现的旧 digest 不应被替换，证明改写是按字段而不是整串。
            assert config_up["description"] == f"built from {curr_mod.OLD_DIGEST}"
            assert row_up[0] == curr_mod.NEW_VERSION
            assert row_up[1] == curr_mod.NEW_CHANGELOG

            curr_mod.downgrade()
            row_down = conn.execute(
                sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
            ).one()
            config_down = json.loads(row_down[2])
            _assert_image_digest(config_down, curr_mod.OLD_DIGEST)
            assert config_down["description"] == f"built from {curr_mod.OLD_DIGEST}"
            assert row_down[0] == curr_mod.PREV_VERSION
            assert row_down[1] == curr_mod.OLD_CHANGELOG
        finally:
            curr_mod.op = orig_op

    engine.dispose()
