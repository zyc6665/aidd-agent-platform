"""Pocket2Mol 增量适配镜像 adaptor-bb5b1e5c：每批绑核、beam 概率兜底与 seed 钳位。

Revision ID: 20261201_01
Revises: 20261130_02
Create Date: 2026-12-01

Issue #175 剩余范围：把 4090 上基于 main ``bb5b1e5c`` 重建的适配层镜像钉到
``pocket2mol-pocket-ligand-generation``。该镜像叠加了 #223 的每批独立 CPU
taskset 绑定，以及 #236 的 beam 概率空队列/NaN 兜底和批量 seed int32 钳位；
参数契约（``beam_size`` / ``max_steps`` / ``seed``）不变，不需要再改 schema。

4090 冒烟结果：``batch_size=2`` 时 ``taskset_cpus=["118","119"]`` 两批各绑
一核，生成 5 个分子，产物上传与 ``result.json`` 校验均通过（exit 0）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json

import sqlalchemy as sa
from alembic import op

revision = "20261201_01"
down_revision = "20261130_02"
branch_labels = None
depends_on = None

SLUG = "pocket2mol-pocket-ligand-generation"
PREV_VERSION = "1.0.3"
NEW_VERSION = "1.0.4"
OLD_DIGEST = "sha256:f11c8c37acb8c37634e6e68d1398fce53c85e378bdb3bbcbf057b0765fe0b2ec"
NEW_DIGEST = "sha256:2fcd1eee050c1347c7e060503f26095b68e859c9b10402b5c08b6474f89a225a"

OLD_CHANGELOG = (
    "参数契约暴露 beam_size（搜索宽度，默认 300）、max_steps（最大生长步数，默认 50）"
    "与 seed（随机种子，默认 2020）；镜像无需重建"
)
NEW_CHANGELOG = (
    "叠加适配层 adaptor-bb5b1e5c：每批采样绑定独立 CPU 核（taskset），"
    "beam 概率选择增加空队列/NaN 兜底，批量 seed 做 int32 钳位；"
    "镜像 digest 更新，参数契约不变"
)


def _as_json_text(value) -> str:
    """将数据库取出的 json/text 字段统一转为 JSON 字符串。"""
    if value is None:
        return "{}"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _has_tables(bind) -> bool:
    names = set(sa.inspect(bind).get_table_names())
    return {"tools", "tool_versions"}.issubset(names)


def _replace_digest_in_config(config_text: str, source: str, target: str) -> tuple[str, bool]:
    """只替换镜像引用字段里的 digest，不碰描述等自由文本。

    早期实现对整个 config JSON 做 ``str.replace``；一旦有人在 changelog、description
    或参数说明里写了旧 digest，也会被顺带替换。这里按已知字段逐个改写，返回
    ``(新 JSON 文本, 是否有改动)``，字段布局与顺序保持不变。
    """
    try:
        config = json.loads(config_text)
    except (TypeError, ValueError):
        return config_text, False
    if not isinstance(config, dict):
        return config_text, False

    changed = False

    def swap(value):
        nonlocal changed
        if isinstance(value, str) and source in value:
            changed = True
            return value.replace(source, target)
        return value

    if "image" in config:
        config["image"] = swap(config["image"])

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

    if not changed:
        return config_text, False
    return json.dumps(config, ensure_ascii=False), True


def _rewrite(bind, *, forward: bool) -> None:
    row = bind.execute(
        sa.text(
            "SELECT v.id, v.config FROM tools t "
            "JOIN tool_versions v ON v.id = t.current_version_id "
            "WHERE t.slug = :slug"
        ),
        {"slug": SLUG},
    ).first()
    if not row:
        return

    version_id = str(row[0])
    source, target = (OLD_DIGEST, NEW_DIGEST) if forward else (NEW_DIGEST, OLD_DIGEST)
    config, changed = _replace_digest_in_config(_as_json_text(row[1]), source, target)
    if not changed:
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
            "version": NEW_VERSION if forward else PREV_VERSION,
            "changelog": NEW_CHANGELOG if forward else OLD_CHANGELOG,
            "config": config,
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
