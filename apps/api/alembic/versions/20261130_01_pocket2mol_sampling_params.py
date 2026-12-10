"""Pocket2Mol 采样参数契约暴露 beam_size / max_steps / seed（#224）。

Revision ID: 20261130_01
Revises: 20261127_02
Create Date: 2026-11-30

镜像内的 ``pocket2mol_platform.py`` 早已支持这三个参数，但平台契约一直没有
暴露，用户只能使用镜像 fallback。4090 实测表明：分子大小上限由 ``max_steps``
决定，``num_samples`` 是「完成分子数」配额，而 ``beam_size`` 是搜索宽度；
固定 ``num_samples`` 时调小 beam 会让分子长得更大。默认值保持上游口径
（300 / 50 / 2020），避免改变现有任务行为；类药分子场景由前端预设给出
20 / 50 的组合。

本迁移只改 ``tool_versions.config`` 里的 schema（含 manifest）并推进 patch
版本，不换镜像 digest。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json

import sqlalchemy as sa
from alembic import op

revision = "20261130_01"
down_revision = "20261127_02"
branch_labels = None
depends_on = None

SLUG = "pocket2mol-pocket-ligand-generation"
PREV_VERSION = "1.0.2"
NEW_VERSION = "1.0.3"
PREV_CHANGELOG = (
    "支持 batch_size（并行采样批数）并叠加适配层 adaptor-bd0f0fc0："
    "后处理补充 9 个 RDKit 理化描述符与 Murcko 骨架列，生成表直接对接类药性筛选面板"
)
NEW_CHANGELOG = (
    "参数契约暴露 beam_size（搜索宽度，默认 300）、max_steps（最大生长步数，默认 50）"
    "与 seed（随机种子，默认 2020）；镜像无需重建"
)

DEVICE_SCHEMA = {
    "type": "string",
    "enum": ["auto", "gpu", "cpu"],
    "default": "auto",
    "title": "计算设备",
    "description": "默认 auto：有 GPU 时用 GPU，否则退回 CPU。",
}

NUM_SAMPLES_SCHEMA = {
    "type": "integer",
    "minimum": 1,
    "maximum": 1000,
    "default": 100,
    "title": "生成数量",
    "description": "本次希望生成的分子数量。",
}

BATCH_SIZE_SCHEMA = {
    "type": "integer",
    "minimum": 1,
    "maximum": 8,
    "default": 2,
    "title": "并行采样批数",
    "description": (
        "同时起几路采样进程。上游采样是逐分子生成的，这里控制的是并行度，"
        "不是单次前向的分子数；每路约 5~7GB 显存，24GB 卡建议不超过 2 路。"
    ),
}

BEAM_SIZE_SCHEMA = {
    "type": "integer",
    "minimum": 10,
    "maximum": 500,
    "default": 300,
    "title": "搜索宽度",
    "description": (
        "每步保留的候选分支数。固定生成数量时，调小 beam 会让分子长得更大；"
        "默认 300 与上游一致，类药分子建议 20。"
    ),
}

MAX_STEPS_SCHEMA = {
    "type": "integer",
    "minimum": 1,
    "maximum": 100,
    "default": 50,
    "title": "最大生长步数",
    "description": "每个分子最多生长多少步，每步只加一个重原子；这是分子大小的硬上限。",
}

SEED_SCHEMA = {
    "type": "integer",
    "minimum": 0,
    "maximum": 2147483647,
    "default": 2020,
    "title": "随机种子",
    "description": "固定后可复现；多批并行时每批在基础种子上递增。",
}

NEW_PROPERTIES = {
    "beam_size": BEAM_SIZE_SCHEMA,
    "max_steps": MAX_STEPS_SCHEMA,
    "seed": SEED_SCHEMA,
}

NEW_SCHEMA = {
    "type": "object",
    "properties": {
        "device": DEVICE_SCHEMA,
        "num_samples": NUM_SAMPLES_SCHEMA,
        "batch_size": BATCH_SIZE_SCHEMA,
        "beam_size": BEAM_SIZE_SCHEMA,
        "max_steps": MAX_STEPS_SCHEMA,
        "seed": SEED_SCHEMA,
        "center_x": {"type": "number", "title": "口袋中心 X"},
        "center_y": {"type": "number", "title": "口袋中心 Y"},
        "center_z": {"type": "number", "title": "口袋中心 Z"},
    },
    "additionalProperties": False,
}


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
    changed = False
    if forward:
        for key, prop in NEW_PROPERTIES.items():
            if props.get(key) != prop:
                props[key] = dict(prop)
                changed = True
        return changed
    for key in NEW_PROPERTIES:
        if key in props:
            props.pop(key, None)
            changed = True
    return changed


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
    config = _load_config(row[1])
    if config is None:
        return

    changed = _patch_schema(config.get("parameters_schema"), forward=forward)
    manifest = config.get("tool_package_manifest")
    if isinstance(manifest, dict):
        changed = _patch_schema(manifest.get("parameters_schema"), forward=forward) or changed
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
            "changelog": NEW_CHANGELOG if forward else PREV_CHANGELOG,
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
