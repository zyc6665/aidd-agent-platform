"""Add the ``template_ligand`` input slot to the AutoDock Vina contract (#284).

Revision ID: 20261209_02
Revises: 20261209_01

The Vina reference-ligand 3D pharmacophore filter needs a ``template_ligand``
input, but the seeded ``autodock-vina-docking`` manifest only declared
``protein_pdb`` / ``ligand_sdf`` / ``ligand_smiles`` / ``binding_pocket`` — the
slot existed only in the ``vina-docking.yaml`` template and ``capabilities.py``.
As a result a ``template_ligand`` upload was silently dropped
(``run_preparation``) or rejected (``request_builder``:
``Input binding references unknown manifest inputs: template_ligand``).

This migration appends the optional ``template_ligand`` slot to the Vina
``tool_package_manifest.artifacts.inputs`` so it matches the template and GNINA.
The downgrade removes only that slot by name and leaves every other input
untouched.
"""

from __future__ import annotations

import json
from datetime import datetime

import sqlalchemy as sa
from alembic import op


revision = "20261209_02"
down_revision = "20261209_01"
branch_labels = None
depends_on = None

SLUG = "autodock-vina-docking"
INPUT_NAME = "template_ligand"

TEMPLATE_LIGAND_INPUT = {
    "name": INPUT_NAME,
    "title": "参考配体（3D，用于药效团过滤）",
    "type": "ligand_structure@1",
    "required": False,
    "role_preferences": ["structure_3d_sdf", "structure_file"],
    "readiness_policy": "prefer_3d_ligand",
    "suggested_preparation_tool": "builtin-rdkit-conformer",
}


def _has_tables(bind) -> bool:
    names = set(sa.inspect(bind).get_table_names())
    return {"tools", "tool_versions"}.issubset(names)


def _load_config(bind) -> tuple[str, dict] | None:
    """Load the current version id + config dict for the Vina tool row."""
    row = bind.execute(
        sa.text("SELECT t.current_version_id FROM tools t WHERE t.slug = :slug"),
        {"slug": SLUG},
    ).first()
    if not row or not row[0]:
        return None
    version_id = str(row[0])
    version_row = bind.execute(
        sa.text("SELECT config FROM tool_versions WHERE id = :id"), {"id": version_id}
    ).first()
    if not version_row:
        return None
    raw = version_row[0]
    if isinstance(raw, dict):
        config = raw
    else:
        try:
            config = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return None
    if not isinstance(config, dict):
        return None
    return version_id, config


def _manifest_inputs(config: dict) -> list | None:
    manifest = config.get("tool_package_manifest")
    if not isinstance(manifest, dict):
        return None
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        return None
    inputs = artifacts.get("inputs")
    return inputs if isinstance(inputs, list) else None


def _write_config(bind, version_id: str, config: dict) -> None:
    bind.execute(
        sa.text(
            "UPDATE tool_versions SET config = :config, updated_at = :now WHERE id = :id"
        ),
        {"id": version_id, "config": json.dumps(config), "now": datetime.utcnow()},
    )


def _has_template_ligand(inputs: list) -> bool:
    return any(
        isinstance(item, dict) and item.get("name") == INPUT_NAME for item in inputs
    )


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    loaded = _load_config(bind)
    if not loaded:
        return
    version_id, config = loaded
    inputs = _manifest_inputs(config)
    if inputs is None or _has_template_ligand(inputs):
        return
    inputs.append(dict(TEMPLATE_LIGAND_INPUT))
    _write_config(bind, version_id, config)


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    loaded = _load_config(bind)
    if not loaded:
        return
    version_id, config = loaded
    inputs = _manifest_inputs(config)
    if inputs is None or not _has_template_ligand(inputs):
        return
    filtered = [
        item
        for item in inputs
        if not (isinstance(item, dict) and item.get("name") == INPUT_NAME)
    ]
    config["tool_package_manifest"]["artifacts"]["inputs"] = filtered
    _write_config(bind, version_id, config)
