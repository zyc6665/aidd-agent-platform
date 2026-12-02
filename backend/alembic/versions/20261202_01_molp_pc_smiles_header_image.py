"""MolP-PC 工具版本升级到 1.1.2：SMILES 表头大小写不敏感

Revision ID: 20261202_01
Revises: 20261201_02
Create Date: 2026-12-02

背景：
平台通过 ``app/services/molecule_table_normalization.py`` 把无表头的分子表统一规范为
表头是小写 ``smiles`` 的 CSV（例如上游 LDDM 产出的 ``generated_molecules.csv``），
而 ``compute-molp-pc`` 1.0.0（``sha256:c7e5dfdc...``）的 runner 只认大写 ``SMILES``
列，导致「分子生成 → ADMET」跨工具串联时稳定报：

    ValueError: Input CSV must contain a SMILES column:
    /workspace/input/smiles_csv/generated_molecules.csv

``1.1.2`` 镜像（``sha256:af67484d...``，已推入内网 registry
``10.202.2.228:30500/aidd/compute-molp-pc``）已将读表逻辑改为大小写不敏感并就地归一为
``SMILES``。本迁移将 ``molp-pc-property-prediction`` 的镜像与版本号原地升级到 ``1.1.2``，
不改 ``parameters_schema``，不影响已提交任务的参数校验。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json

import sqlalchemy as sa
from alembic import op

revision = "20261202_01"
down_revision = "20261201_02"
branch_labels = None
depends_on = None

SLUG = "molp-pc-property-prediction"
PREV_VERSION = "1.0.0"
NEW_VERSION = "1.1.2"
OLD_DIGEST = "sha256:c7e5dfdc8ce1f4669aa00faef71a21a9d61c4ab78449293d9dab81c993a5f516"
NEW_DIGEST = "sha256:af67484df115437db543f48934d106531dd07c5f319fb0497274b7aa764beb06"

OLD_CHANGELOG = "MolP-PC 真实模型包（K8s GPU，权重内置）"
NEW_CHANGELOG = "分子表表头大小写不敏感：接受平台规范化的 smiles 小写列并就地归一为 SMILES"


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
    """只替换已知镜像引用字段里的 digest，不碰描述等自由文本。"""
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
                if isinstance(variant, dict):
                    for key in ("image", "image_digest"):
                        if key in variant:
                            variant[key] = swap(variant[key])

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
