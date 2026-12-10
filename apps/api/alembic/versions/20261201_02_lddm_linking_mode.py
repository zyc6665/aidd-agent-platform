"""LDDM 契约暴露 ``linking`` 生成模式（片段连接）。

Revision ID: 20261201_02
Revises: 20261201_01
Create Date: 2026-12-01

上游 LDDM 没有独立的 linker 模式：``scripts/sample.py design --ligand <sdf>``
在同一条 SDF 记录里读到多个不连通片段时，会把所有片段原子标成 known，只在
片段之间生成新原子。平台的 ``lddm_platform.py`` 也早就把 ``linking`` 归一成
``fragment`` 并原样传给 ``--ligand``，但工具契约的 ``generation_mode`` 枚举里
没有 ``linking``，前端无法把“片段连接”作为一个正式模式暴露出来。

本迁移给契约枚举补 ``linking``、同步 ``generation_mode`` 的说明文案，并推进
补丁版本。适配器同时增加“恰好两个不连通片段”的后端校验，因此镜像已重建并把
digest 一并固定到本迁移。LDDM 不在 ``platform_tool_seeding.py`` 的必备清单里，
新环境仍通过 ToolPackage v2 导入 ``example/lddm/tool-package/tool.yaml``
（该文件已同步到 1.0.2）；本迁移负责把已存在的库原地升级。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json

import sqlalchemy as sa
from alembic import op

revision = "20261201_02"
down_revision = "20261201_01"
branch_labels = None
depends_on = None

SLUG = "lddm-pocket-ligand-generation"
PREV_VERSION = "1.0.1-k8s-gpu"
NEW_VERSION = "1.0.2-k8s-gpu"
PREV_CHANGELOG = "Registered from Tool Package lddm-pocket-ligand-generation@1.0.1"
NEW_CHANGELOG = (
    "新增 linking 生成模式：同一条 SDF 记录内两个不连通片段之间生成连接子；"
    "适配器增加片段数校验并记录 requested/execution mode，镜像升级到 linking 版本"
)
LINKING = "linking"
OLD_DIGEST = "sha256:6fc5496e4e27b424f1042be19a6166a14739ae0434845bee21466d2031b889b6"
NEW_DIGEST = "sha256:0ae09214d11704dd097ced85e0269484420032cb8fc0ed42ac45b0ba8d8bdb16"
PREV_DESCRIPTION = "denovo：从头分子生成；fragment：固定片段生长/连接；dock：口袋内全配体或局部对接。"
NEW_DESCRIPTION = (
    "denovo：从头分子生成；fragment：固定一个或多个片段生长；"
    "linking：同一条 SDF 记录内恰好两个不连通片段，模型在两者之间生成连接子；"
    "dock：口袋内全配体或局部对接。"
)


def _has_tables(bind) -> bool:
    names = set(sa.inspect(bind).get_table_names())
    return {"tools", "tool_versions"}.issubset(names)


def _load_config(raw) -> dict | None:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _patch_schema(schema: object, *, forward: bool) -> bool:
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    if not isinstance(props, dict):
        return False
    mode = props.get("generation_mode")
    if not isinstance(mode, dict):
        return False
    enum = mode.get("enum")
    if not isinstance(enum, list):
        return False
    changed = False
    if forward:
        if LINKING not in enum:
            # 放在 fragment 之后、dock 之前，保持“生长 → 连接 → 对接”的阅读顺序。
            insert_at = enum.index("fragment") + 1 if "fragment" in enum else len(enum)
            enum.insert(insert_at, LINKING)
            changed = True
        expected = NEW_DESCRIPTION
    else:
        if LINKING in enum:
            enum.remove(LINKING)
            changed = True
        expected = PREV_DESCRIPTION
    if mode.get("description") != expected:
        mode["description"] = expected
        changed = True
    return changed


def _replace_digest(config: dict, source: str, target: str) -> bool:
    """只改镜像引用字段，避免误改描述/说明里的旧 digest 文本。"""
    changed = False

    def swap(value):
        nonlocal changed
        if isinstance(value, str) and source in value:
            changed = True
            return value.replace(source, target)
        return value

    runtime = config.get("runtime")
    if isinstance(runtime, dict) and "image" in runtime:
        runtime["image"] = swap(runtime["image"])

    manifest = config.get("tool_package_manifest")
    if isinstance(manifest, dict):
        runtime = manifest.get("runtime")
        if isinstance(runtime, dict):
            artifacts = runtime.get("artifacts")
            if isinstance(artifacts, dict):
                for slot in ("primary", "fallback"):
                    entry = artifacts.get(slot)
                    if isinstance(entry, dict):
                        for key in ("image", "image_digest"):
                            if key in entry:
                                entry[key] = swap(entry[key])
        variants = manifest.get("variants")
        if isinstance(variants, list):
            for variant in variants:
                if isinstance(variant, dict) and "image" in variant:
                    variant["image"] = swap(variant["image"])
    return changed


def _rewrite(bind, *, forward: bool) -> None:
    # 只迁移 tools.current_version_id 指向的当前版本；同 slug 的历史版本行
    # 不参与调度，保留旧 digest 不会影响运行，故不做批量回写。
    row = bind.execute(
        sa.text(
            "SELECT v.id, v.version, v.changelog, v.config FROM tools t "
            "JOIN tool_versions v ON v.id = t.current_version_id "
            "WHERE t.slug = :slug"
        ),
        {"slug": SLUG},
    ).first()
    if not row:
        return

    version_id = str(row[0])
    current_version = str(row[1] or "")
    current_changelog = str(row[2] or "")
    config = _load_config(row[3])
    if config is None:
        return

    changed = _patch_schema(config.get("parameters_schema"), forward=forward)
    manifest = config.get("tool_package_manifest")
    if isinstance(manifest, dict):
        changed = _patch_schema(manifest.get("parameters_schema"), forward=forward) or changed
    source, target = (OLD_DIGEST, NEW_DIGEST) if forward else (NEW_DIGEST, OLD_DIGEST)
    changed = _replace_digest(config, source, target) or changed

    # 只在当前版本符合预期时才推进/回退版本号；否则只改 schema 与 digest，
    # 避免覆盖其他分支已经抬高的 version/changelog。
    expected_version = PREV_VERSION if forward else NEW_VERSION
    version_changed = current_version == expected_version
    if not changed and not version_changed:
        return

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config_expr = "CAST(:config AS json)" if bind.dialect.name == "postgresql" else ":config"
    bind.execute(
        sa.text(
            f"UPDATE tool_versions SET version = :version, changelog = :changelog, "
            f"config = {config_expr}, updated_at = :now WHERE id = :id"
        ),
        {
            "id": version_id,
            "version": (NEW_VERSION if forward else PREV_VERSION)
            if version_changed
            else current_version,
            "changelog": (NEW_CHANGELOG if forward else PREV_CHANGELOG)
            if version_changed
            else current_changelog,
            "config": json.dumps(config, ensure_ascii=False),
            "now": now,
        },
    )


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    _rewrite(bind, forward=True)


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_tables(bind):
        return
    _rewrite(bind, forward=False)
