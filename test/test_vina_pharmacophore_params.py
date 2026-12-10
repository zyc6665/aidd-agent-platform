"""#284：AutoDock Vina ``parameters_schema`` 补 3D 参考配体药效团过滤参数。

覆盖三层：
1. seeding 折叠后 ``build_platform_tool_specs()`` 的 Vina ``parameters_schema``
   （config + manifest 两处）都声明了 ``pharmacophore_filter`` /
   ``pharmacophore_tolerance`` / ``pharmacophore_min_match_ratio``，且默认值与
   Vina 镜像 ``parse_pharmacophore_parameters`` 一致；
2. 用落库 schema 校验带这三项参数的请求不再触发 ``additionalProperties`` 拒绝；
3. 迁移 ``20261209_03`` 的 upgrade/downgrade 可往返，只增删这三个属性。
"""

from __future__ import annotations

import copy
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.services.platform_tool_seeding import build_platform_tool_specs
from app.tools.schema_validator import ToolSchemaValidator

_VERSIONS_DIR = Path(__file__).resolve().parents[1] / "apps" / "api" / "alembic" / "versions"

_EXPECTED_NAMES = {
    "pharmacophore_filter",
    "pharmacophore_tolerance",
    "pharmacophore_min_match_ratio",
}


def _load_migration_module(filename: str):
    spec = importlib.util.spec_from_file_location(f"_vph_{filename}", _VERSIONS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seeded_vina_parameters_declare_pharmacophore_filter() -> None:
    specs = {spec.slug: spec for spec in build_platform_tool_specs()}
    cfg = specs["autodock-vina-docking"].config

    for schema in (
        cfg["parameters_schema"],
        cfg["tool_package_manifest"]["parameters_schema"],
    ):
        props = schema["properties"]
        assert _EXPECTED_NAMES.issubset(props.keys())
        assert props["pharmacophore_filter"]["type"] == "boolean"
        assert props["pharmacophore_filter"]["default"] is False
        assert props["pharmacophore_tolerance"]["minimum"] == 0.5
        assert props["pharmacophore_tolerance"]["maximum"] == 4.0
        assert props["pharmacophore_tolerance"]["default"] == 1.8
        assert props["pharmacophore_min_match_ratio"]["minimum"] == 0.0
        assert props["pharmacophore_min_match_ratio"]["maximum"] == 1.0
        assert props["pharmacophore_min_match_ratio"]["default"] == 0.5

    # 原有参数不得被覆盖。
    assert {
        "box_size",
        "exhaustiveness",
        "n_poses",
        "pharmacophore_min_features",
        "docking_score_cutoff",
        "top_n",
        "seed",
        "center_x",
        "center_y",
        "center_z",
    }.issubset(cfg["parameters_schema"]["properties"].keys())


def test_seeded_vina_accepts_pharmacophore_parameters() -> None:
    specs = {spec.slug: spec for spec in build_platform_tool_specs()}
    schema = specs["autodock-vina-docking"].config["parameters_schema"]

    params = {
        "box_size": 22,
        "exhaustiveness": 8,
        "pharmacophore_min_features": 3,
        "pharmacophore_filter": True,
        "pharmacophore_tolerance": 1.8,
        "pharmacophore_min_match_ratio": 0.5,
    }
    errors = ToolSchemaValidator.validate_input_params(params, schema, raise_exception=False)
    assert errors == []


def test_vina_pharmacophore_migration_round_trip(tmp_path) -> None:
    prev_mod = _load_migration_module("20261106_01_vina_funnel_tool.py")
    curr_mod = _load_migration_module("20261209_03_vina_pharmacophore_filter_params.py")

    base_schema = copy.deepcopy(prev_mod.NEW_SCHEMA)
    assert not (_EXPECTED_NAMES & set(base_schema["properties"]))
    seed_config = {
        "parameters_schema": copy.deepcopy(base_schema),
        "tool_package_manifest": {"parameters_schema": copy.deepcopy(base_schema)},
    }
    prior_names = set(base_schema["properties"])

    db_path = tmp_path / "vina_pharmacophore.db"
    engine = sa.create_engine(f"sqlite:///{db_path}")
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE tools (id TEXT PRIMARY KEY, slug TEXT NOT NULL, current_version_id TEXT)"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE tool_versions (id TEXT PRIMARY KEY, config TEXT, updated_at DATETIME)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO tools (id, slug, current_version_id) VALUES (:tid, :slug, :vid)"
            ),
            {"tid": "t1", "slug": "autodock-vina-docking", "vid": "v1"},
        )
        conn.execute(
            sa.text(
                "INSERT INTO tool_versions (id, config, updated_at) VALUES (:vid, :cfg, :now)"
            ),
            {"vid": "v1", "cfg": json.dumps(seed_config), "now": now},
        )

        orig_op = curr_mod.op
        curr_mod.op = Operations(MigrationContext.configure(conn))
        try:
            def _props() -> dict:
                raw = conn.execute(
                    sa.text("SELECT config FROM tool_versions WHERE id='v1'")
                ).scalar_one()
                cfg = json.loads(raw)
                return cfg

            curr_mod.upgrade()
            up = _props()
            assert _EXPECTED_NAMES.issubset(up["parameters_schema"]["properties"])
            assert _EXPECTED_NAMES.issubset(
                up["tool_package_manifest"]["parameters_schema"]["properties"]
            )
            # 原有参数完整保留。
            assert prior_names.issubset(up["parameters_schema"]["properties"])

            # 幂等：重复 upgrade 不改变结果。
            curr_mod.upgrade()
            up_again = _props()
            assert up_again["parameters_schema"] == up["parameters_schema"]

            curr_mod.downgrade()
            down = _props()
            assert not (_EXPECTED_NAMES & set(down["parameters_schema"]["properties"]))
            assert not (
                _EXPECTED_NAMES
                & set(down["tool_package_manifest"]["parameters_schema"]["properties"])
            )
            assert set(down["parameters_schema"]["properties"]) == prior_names
        finally:
            curr_mod.op = orig_op

    engine.dispose()
