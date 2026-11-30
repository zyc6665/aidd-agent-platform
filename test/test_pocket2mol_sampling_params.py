"""Pocket2Mol 参数契约暴露 beam_size / max_steps / seed 的守护测试（#224）。"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.services.platform_tool_seeding import build_platform_tool_specs

_VERSIONS_DIR = Path(__file__).resolve().parents[1] / "backend" / "alembic" / "versions"


def _load_migration_module(filename: str):
    spec = importlib.util.spec_from_file_location(f"_p2m_sampling_{filename}", _VERSIONS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seeded_pocket2mol_schema_exposes_sampling_params() -> None:
    module = _load_migration_module("20261130_01_pocket2mol_sampling_params.py")
    specs = {spec.slug: spec for spec in build_platform_tool_specs()}

    config = specs[module.SLUG].config
    for schema in (
        config.get("parameters_schema"),
        (config.get("tool_package_manifest") or {}).get("parameters_schema"),
    ):
        assert isinstance(schema, dict)
        props = schema["properties"]
        assert schema == module.NEW_SCHEMA
        assert set(props.keys()) == {
            "device",
            "num_samples",
            "batch_size",
            "beam_size",
            "max_steps",
            "seed",
            "center_x",
            "center_y",
            "center_z",
        }
        assert props["beam_size"]["default"] == 300
        assert props["beam_size"]["minimum"] == 10
        assert props["beam_size"]["maximum"] == 500
        assert props["max_steps"]["default"] == 50
        assert props["seed"]["default"] == 2020

    assert specs[module.SLUG].version == module.NEW_VERSION
    assert specs[module.SLUG].changelog == module.NEW_CHANGELOG


def test_pocket2mol_sampling_params_migration_round_trip(tmp_path) -> None:
    prev_mod = _load_migration_module("20261125_02_pocket2mol_drop_pocket_radius.py")
    curr_mod = _load_migration_module("20261130_01_pocket2mol_sampling_params.py")

    db_path = tmp_path / "p2m_sampling_params.db"
    engine = sa.create_engine(f"sqlite:///{db_path}")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    seeded_config = {
        "parameters_schema": json.loads(json.dumps(prev_mod.NEW_SCHEMA)),
        "tool_package_manifest": {
            "parameters_schema": json.loads(json.dumps(prev_mod.NEW_SCHEMA)),
        },
    }

    with engine.begin() as conn:
        conn.execute(
            sa.text("CREATE TABLE tools (id TEXT PRIMARY KEY, slug TEXT NOT NULL, current_version_id TEXT)")
        )
        conn.execute(
            sa.text(
                "CREATE TABLE tool_versions ("
                "id TEXT PRIMARY KEY, version TEXT, changelog TEXT, config TEXT, updated_at DATETIME)"
            )
        )
        conn.execute(
            sa.text("INSERT INTO tools (id, slug, current_version_id) VALUES ('t1', :slug, 'v1')"),
            {"slug": curr_mod.SLUG},
        )
        conn.execute(
            sa.text(
                "INSERT INTO tool_versions (id, version, changelog, config, updated_at) "
                "VALUES ('v1', :version, :changelog, :cfg, :now)"
            ),
            {
                "version": curr_mod.PREV_VERSION,
                "changelog": curr_mod.PREV_CHANGELOG,
                "cfg": json.dumps(seeded_config),
                "now": now,
            },
        )

        orig_op = curr_mod.op
        ctx = MigrationContext.configure(conn)
        curr_mod.op = Operations(ctx)
        try:
            curr_mod.upgrade()
            up_row = conn.execute(
                sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
            ).one()
            up_cfg = json.loads(up_row[2])
            for schema in (
                up_cfg["parameters_schema"],
                up_cfg["tool_package_manifest"]["parameters_schema"],
            ):
                assert schema == curr_mod.NEW_SCHEMA
            assert up_row[0] == curr_mod.NEW_VERSION
            assert up_row[1] == curr_mod.NEW_CHANGELOG

            curr_mod.downgrade()
            down_row = conn.execute(
                sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
            ).one()
            down_cfg = json.loads(down_row[2])
            for schema in (
                down_cfg["parameters_schema"],
                down_cfg["tool_package_manifest"]["parameters_schema"],
            ):
                props = schema["properties"]
                assert "beam_size" not in props
                assert "max_steps" not in props
                assert "seed" not in props
            assert down_row[0] == curr_mod.PREV_VERSION
            assert down_row[1] == curr_mod.PREV_CHANGELOG
        finally:
            curr_mod.op = orig_op

    engine.dispose()
