"""Expose the 3D reference-ligand pharmacophore filter parameters on Vina (#284).

Revision ID: 20261209_03
Revises: 20261209_02

``20261209_02`` added the optional ``template_ligand`` input slot so a reference
ligand can reach the Vina runner, but the seeded ``parameters_schema`` for
``autodock-vina-docking`` (``additionalProperties: false``) never declared the
three parameters the runner consumes
(``deploy/model-images/shared/pharmacophore.py``::

    parse_pharmacophore_parameters():
        pharmacophore_filter            (bool,  default False)
        pharmacophore_tolerance         (float, 0.5-4.0, default 1.8)
        pharmacophore_min_match_ratio   (float, 0.0-1.0, default 0.5)

so any request that enabled the filter was rejected by
``run_preparation._validate_parameters_schema`` with
``Additional properties are not allowed``.

This migration adds those three properties to the Vina ``parameters_schema`` in
both the version ``config`` and ``tool_package_manifest`` (the two places
``_parameters_schema`` reads).  The downgrade removes only those three
properties and leaves every other parameter untouched.
"""

from __future__ import annotations

import json
from datetime import datetime

import sqlalchemy as sa
from alembic import op


revision = "20261209_03"
down_revision = "20261209_02"
branch_labels = None
depends_on = None

SLUG = "autodock-vina-docking"

# Mirrors ``apps/api/app/tool_templates/drug_discovery/vina-docking.yaml`` and the
# bounds enforced by ``deploy/model-images/shared/pharmacophore.py``.
PHARMACOPHORE_PROPERTIES = {
    "pharmacophore_filter": {
        "type": "boolean",
        "default": False,
        "description": "Filter docked poses by matches to a 3D reference ligand (template_ligand).",
    },
    "pharmacophore_tolerance": {
        "type": "number",
        "minimum": 0.5,
        "maximum": 4.0,
        "default": 1.8,
        "description": "Maximum same-family feature distance in angstroms.",
    },
    "pharmacophore_min_match_ratio": {
        "type": "number",
        "minimum": 0.0,
        "maximum": 1.0,
        "default": 0.5,
        "description": "Minimum fraction of reference features matched by a pose when filtering.",
    },
}


def patch_vina_pharmacophore_schema(schema: object, *, forward: bool) -> bool:
    """Add (or remove) the pharmacophore filter params on a Vina schema in place."""
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    if not isinstance(props, dict):
        return False
    changed = False
    if forward:
        for key, spec in PHARMACOPHORE_PROPERTIES.items():
            if props.get(key) != spec:
                props[key] = dict(spec)
                changed = True
    else:
        for key in PHARMACOPHORE_PROPERTIES:
            if key in props:
                props.pop(key, None)
                changed = True
    return changed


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


def _manifest_schema(config: dict) -> object:
    manifest = config.get("tool_package_manifest")
    if not isinstance(manifest, dict):
        return None
    return manifest.get("parameters_schema")


def _write_config(bind, version_id: str, config: dict) -> None:
    bind.execute(
        sa.text(
            "UPDATE tool_versions SET config = :config, updated_at = :now WHERE id = :id"
        ),
        {"id": version_id, "config": json.dumps(config), "now": datetime.utcnow()},
    )


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    loaded = _load_config(bind)
    if not loaded:
        return
    version_id, config = loaded
    changed = patch_vina_pharmacophore_schema(config.get("parameters_schema"), forward=True)
    if patch_vina_pharmacophore_schema(_manifest_schema(config), forward=True):
        changed = True
    if changed:
        _write_config(bind, version_id, config)


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    loaded = _load_config(bind)
    if not loaded:
        return
    version_id, config = loaded
    changed = patch_vina_pharmacophore_schema(config.get("parameters_schema"), forward=False)
    if patch_vina_pharmacophore_schema(_manifest_schema(config), forward=False):
        changed = True
    if changed:
        _write_config(bind, version_id, config)
