"""Raise GROMACS MD step limit to 200 ns and add a trajectory output interval.

Revision ID: 20261130_02
Revises: 20261130_01
Create Date: 2026-11-30

``gromacs-md`` 的 ``nsteps.maximum`` 自 1.1.0 起一直是 500000（2 fs 下仅 1 ns），
而生产模拟常用 100~200 ns；API 建任务又不校验 schema，UI 上限与实际可跑时长长期
矛盾。本迁移把上限提到 100000000 步（时长 = nsteps × dt，2 fs 下为 200 ns），并补
一个 ``output_interval`` 参数（默认 500 步，与历史 ``nstxout-compressed`` 一致），
让长时程模拟能主动调大输出间隔，避免轨迹文件按默认频率膨胀到上百 GB。

升级只改当时的当前版本，并把每个被改字段的原值/是否存在写入
``gromacs_md_long_run_schema_backup``。Downgrade 只按备份记录恢复仍等于迁移写入值
的字段：既不会漏掉升级后又切换走的旧版本，也不会覆盖升级前就存在的自定义 schema，
更不会误改从未被升级触及的历史版本。备份表随 downgrade 一起删除。
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json

import sqlalchemy as sa
from alembic import op

revision = "20261130_02"
down_revision = "20261130_01"
branch_labels = None
depends_on = None

SLUG = "gromacs-md"
OLD_NSTEPS_MAX = 500000
NEW_NSTEPS_MAX = 100000000
OLD_NSTEPS_DESC = "2 fs/步；默认 2500 步 = 5 ps。"
NEW_NSTEPS_DESC = (
    "步长由 dt 决定（默认 2 fs）；默认 2500 步 = 5 ps；"
    "上限 100000000 步（2 fs 下 200 ns）。"
)

OUTPUT_INTERVAL_PROPERTY = {
    "type": "integer",
    "minimum": 1,
    "maximum": 100000,
    "default": 500,
    "title": "轨迹输出间隔（步）",
    "description": (
        "每隔多少步写一帧轨迹与能量（默认 500 步，2 fs 下 1 ps/帧）。"
        "长时程模拟建议调大，避免轨迹文件膨胀到上百 GB。"
    ),
}

BACKUP_TABLE = "gromacs_md_long_run_schema_backup"
BACKUP_LOCATIONS = ("parameters_schema", "tool_package_manifest")
BACKUP_FIELDS = ("nsteps.maximum", "nsteps.description", "output_interval")


def _has_tables(bind) -> bool:
    names = set(sa.inspect(bind).get_table_names())
    return {"tools", "tool_versions"}.issubset(names)


def _load_config(raw) -> dict | None:
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def patch_gromacs_long_run_schema(schema: object, *, forward: bool) -> bool:
    """Apply the 200 ns step limit and output interval to one parameters_schema."""
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    if not isinstance(props, dict):
        return False
    changed = False
    nsteps = props.get("nsteps")
    if isinstance(nsteps, dict):
        if forward:
            if nsteps.get("maximum") != NEW_NSTEPS_MAX:
                nsteps["maximum"] = NEW_NSTEPS_MAX
                changed = True
            if nsteps.get("description") != NEW_NSTEPS_DESC:
                nsteps["description"] = NEW_NSTEPS_DESC
                changed = True
        else:
            # 只回滚本迁移写进去的值。升级后又发布了自定义 schema 的版本时，
            # 不能把别人的上限/描述一起改掉。
            if nsteps.get("maximum") == NEW_NSTEPS_MAX:
                nsteps["maximum"] = OLD_NSTEPS_MAX
                changed = True
            if nsteps.get("description") == NEW_NSTEPS_DESC:
                nsteps["description"] = OLD_NSTEPS_DESC
                changed = True
    if forward:
        if props.get("output_interval") != OUTPUT_INTERVAL_PROPERTY:
            props["output_interval"] = copy.deepcopy(OUTPUT_INTERVAL_PROPERTY)
            changed = True
    elif props.get("output_interval") == OUTPUT_INTERVAL_PROPERTY:
        props.pop("output_interval")
        changed = True
    return changed


def _capture_field(schema: dict, field: str) -> dict:
    """Snapshot one field before the upgrade mutates it."""
    props = schema.get("properties")
    if not isinstance(props, dict):
        return {"present": False, "value": None}
    if field == "output_interval":
        present = "output_interval" in props
        return {
            "present": present,
            "value": copy.deepcopy(props.get("output_interval")),
        }
    parent_name, child = field.split(".", 1)
    parent = props.get(parent_name)
    if not isinstance(parent, dict):
        return {"present": False, "value": None}
    present = child in parent
    return {"present": present, "value": copy.deepcopy(parent.get(child))}


def _capture_schema_backup(schema: dict) -> dict:
    return {field: _capture_field(schema, field) for field in BACKUP_FIELDS}


def _restore_field(schema: dict, field: str, backup: dict) -> bool:
    """Restore one field, but only if it still holds the value this migration wrote."""
    props = schema.get("properties")
    if not isinstance(props, dict):
        return False
    if field == "output_interval":
        if props.get("output_interval") != OUTPUT_INTERVAL_PROPERTY:
            return False
        if backup.get("present"):
            props["output_interval"] = copy.deepcopy(backup.get("value"))
        else:
            props.pop("output_interval", None)
        return True
    parent_name, child = field.split(".", 1)
    parent = props.get(parent_name)
    if not isinstance(parent, dict):
        return False
    written_value = NEW_NSTEPS_MAX if field == "nsteps.maximum" else NEW_NSTEPS_DESC
    if parent.get(child) != written_value:
        return False
    if backup.get("present"):
        parent[child] = copy.deepcopy(backup.get("value"))
    else:
        parent.pop(child, None)
    return True


def _restore_schema_backup(schema: dict, backup: dict) -> bool:
    changed = False
    for field in BACKUP_FIELDS:
        field_backup = backup.get(field)
        if isinstance(field_backup, dict):
            changed = _restore_field(schema, field, field_backup) or changed
    return changed


def _backup_table_exists(bind) -> bool:
    return BACKUP_TABLE in set(sa.inspect(bind).get_table_names())


def _ensure_backup_table(bind) -> None:
    bind.execute(
        sa.text(
            f"CREATE TABLE IF NOT EXISTS {BACKUP_TABLE} ("
            "version_id VARCHAR(64) PRIMARY KEY, "
            "revision VARCHAR(32) NOT NULL, "
            "backup TEXT NOT NULL, "
            "created_at TIMESTAMP NOT NULL)"
        )
    )


def _save_backup(bind, version_id: str, backup: dict) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    bind.execute(
        sa.text(f"DELETE FROM {BACKUP_TABLE} WHERE version_id = :id AND revision = :rev"),
        {"id": version_id, "rev": revision},
    )
    bind.execute(
        sa.text(
            f"INSERT INTO {BACKUP_TABLE} (version_id, revision, backup, created_at) "
            "VALUES (:id, :rev, :backup, :now)"
        ),
        {
            "id": version_id,
            "rev": revision,
            "backup": json.dumps(backup, ensure_ascii=False),
            "now": now,
        },
    )


def _load_backups(bind) -> list[tuple[str, dict]]:
    rows = bind.execute(
        sa.text(f"SELECT version_id, backup FROM {BACKUP_TABLE} WHERE revision = :rev"),
        {"rev": revision},
    ).all()
    backups: list[tuple[str, dict]] = []
    for version_id, raw in rows:
        backup = raw
        if isinstance(raw, str):
            try:
                backup = json.loads(raw)
            except ValueError:
                continue
        if isinstance(backup, dict):
            backups.append((str(version_id), backup))
    return backups


def _drop_backup_table(bind) -> None:
    bind.execute(sa.text(f"DROP TABLE IF EXISTS {BACKUP_TABLE}"))


def _write_config(bind, version_id: str, config: dict) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config_expr = "CAST(:config AS json)" if bind.dialect.name == "postgresql" else ":config"
    bind.execute(
        sa.text(f"UPDATE tool_versions SET config = {config_expr}, updated_at = :now WHERE id = :id"),
        {"id": version_id, "config": json.dumps(config, ensure_ascii=False), "now": now},
    )


def _slug_version_rows(bind, slug: str, *, current_only: bool) -> list:
    join = (
        "v.id = t.current_version_id"
        if current_only
        else "v.tool_id = t.id"
    )
    return list(
        bind.execute(
            sa.text(
                "SELECT v.id, v.config FROM tools t "
                f"JOIN tool_versions v ON {join} "
                "WHERE t.slug = :slug"
            ),
            {"slug": slug},
        ).all()
    )


def _rewrite_versions(bind, slug: str, patcher, *, forward: bool) -> None:
    if not forward:
        if not _backup_table_exists(bind):
            return
        for version_id, backup in _load_backups(bind):
            row = bind.execute(
                sa.text("SELECT config FROM tool_versions WHERE id = :id"),
                {"id": version_id},
            ).first()
            if row is None:
                continue
            config = _load_config(row[0])
            if config is None:
                continue
            changed = False
            for location, field_backup in backup.items():
                schema = config.get(location)
                if isinstance(schema, dict) and isinstance(field_backup, dict):
                    changed = _restore_schema_backup(schema, field_backup) or changed
            if changed:
                _write_config(bind, version_id, config)
        _drop_backup_table(bind)
        return

    # 升级只改当时的当前版本，历史版本保持快照不变。备份表记录每个实际被改字段
    # 的原值，downgrade 才能精确恢复；单靠值匹配无法区分「迁移写的」与「本来
    # 就是这个值」。
    _ensure_backup_table(bind)
    for row in _slug_version_rows(bind, slug, current_only=True):
        version_id = str(row[0])
        config = _load_config(row[1])
        if config is None:
            continue
        backup: dict[str, dict] = {}
        changed = False
        for location in BACKUP_LOCATIONS:
            schema = config.get(location)
            if not isinstance(schema, dict):
                continue
            before = copy.deepcopy(schema)
            if not patcher(schema, forward=True):
                continue
            backup[location] = _capture_schema_backup(before)
            changed = True
        if not changed:
            continue
        _save_backup(bind, version_id, backup)
        _write_config(bind, version_id, config)


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    _rewrite_versions(bind, SLUG, patch_gromacs_long_run_schema, forward=True)


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    _rewrite_versions(bind, SLUG, patch_gromacs_long_run_schema, forward=False)
