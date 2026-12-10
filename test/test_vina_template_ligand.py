"""#284：AutoDock Vina 契约补 ``template_ligand`` 输入槽。

覆盖两层：
1. seeding 折叠后 ``build_platform_tool_specs()`` 的 Vina manifest 确实带
   ``template_ligand``（可选、ligand_structure@1、药效团相关默认角色）；
2. 迁移 ``20261209_02`` 的 upgrade/downgrade 可往返：只增删该槽，保留原有四槽。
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

_VERSIONS_DIR = Path(__file__).resolve().parents[1] / "apps" / "api" / "alembic" / "versions"


def _load_migration_module(filename: str):
    spec = importlib.util.spec_from_file_location(f"_tlig_{filename}", _VERSIONS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _input_names(config: dict) -> list[str]:
    manifest = config["tool_package_manifest"]
    return [item["name"] for item in manifest["artifacts"]["inputs"]]


def test_seeded_vina_manifest_declares_template_ligand() -> None:
    specs = {spec.slug: spec for spec in build_platform_tool_specs()}
    vina_cfg = specs["autodock-vina-docking"].config

    inputs = vina_cfg["tool_package_manifest"]["artifacts"]["inputs"]
    by_name = {item["name"]: item for item in inputs}

    assert "template_ligand" in by_name
    slot = by_name["template_ligand"]
    assert slot["type"] == "ligand_structure@1"
    assert slot["required"] is False
    assert slot["role_preferences"] == ["structure_3d_sdf", "structure_file"]

    # 原有四槽必须原样保留（折叠是追加，不是替换）。
    assert {"protein_pdb", "ligand_sdf", "ligand_smiles", "binding_pocket"}.issubset(
        by_name
    )


def test_vina_template_ligand_migration_round_trip(tmp_path) -> None:
    prev_mod = _load_migration_module("20261106_01_vina_funnel_tool.py")
    curr_mod = _load_migration_module("20261209_02_vina_template_ligand.py")

    seed_config = {
        "tool_package_manifest": {
            "artifacts": {"inputs": copy.deepcopy(prev_mod.NEW_INPUTS)},
            "parameters_schema": {},
        }
    }
    prior_names = [item["name"] for item in prev_mod.NEW_INPUTS]
    assert "template_ligand" not in prior_names

    db_path = tmp_path / "vina_template_ligand.db"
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
            curr_mod.upgrade()
            up = json.loads(
                conn.execute(
                    sa.text("SELECT config FROM tool_versions WHERE id='v1'")
                ).scalar_one()
            )
            up_names = _input_names(up)
            assert "template_ligand" in up_names
            # 原有四槽仍在，且顺序未被破坏。
            assert up_names[: len(prior_names)] == prior_names
            assert len(up_names) == len(prior_names) + 1

            # 幂等：再跑一次 upgrade 不应重复追加。
            curr_mod.upgrade()
            up_again = json.loads(
                conn.execute(
                    sa.text("SELECT config FROM tool_versions WHERE id='v1'")
                ).scalar_one()
            )
            assert _input_names(up_again).count("template_ligand") == 1

            curr_mod.downgrade()
            down = json.loads(
                conn.execute(
                    sa.text("SELECT config FROM tool_versions WHERE id='v1'")
                ).scalar_one()
            )
            assert "template_ligand" not in _input_names(down)
            assert _input_names(down) == prior_names
        finally:
            curr_mod.op = orig_op

    engine.dispose()
