"""把平台已有的项目数据压缩成可注入 LLM 的上下文。

只读、只取摘要：序列取前若干残基，产物按类型聚合计数，任务只取最近若干条。
目的是让模型「知道项目里有什么」，而不是把整库塞进提示词。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.artifacts import Artifact
from app.models.projects import Project
from app.models.targets import Protein, Target
from app.models.tasks import Task
from app.models.tools import Tool

SEQUENCE_PREVIEW = 120
MAX_SCHEMA_FIELDS = 20
MAX_DEFAULT_STRING = 120

STAGE_ORDER = ("structure", "pocket", "generation", "admet", "affinity", "docking", "other")


def classify_stage(slug: str | None, category: str | None = None) -> str:
    """把工具归类到前端工作台的阶段轴。

    优先按 slug 的语义关键词判断，其次按工具 ``category`` 兜底；
    无法归类时返回 ``other``，前端会把它放在「其他」分组。
    """
    text = (slug or "").lower()
    category_text = (category or "").lower()
    combined = f"{text} {category_text}"

    if any(keyword in combined for keyword in ("affinity", "msign", "binding-free-energy")):
        return "affinity"
    if any(keyword in combined for keyword in ("docking", "vina", "smina", "autodock")):
        return "docking"
    if any(
        keyword in combined
        for keyword in ("structure-prediction", "structure_prediction", "boltz2-structure", "therapainter")
    ):
        return "structure"
    if "pocket" in combined and "ligand-generation" not in combined:
        return "pocket"
    if any(
        keyword in combined
        for keyword in ("ligand-generation", "molecule-generation", "molecule_generation")
    ):
        return "generation"
    if any(
        keyword in combined
        for keyword in ("molp-pc", "admet", "toxicity", "property-prediction", "property_prediction")
    ):
        return "admet"
    if category_text in {"structure", "pocket", "generation", "admet", "affinity", "docking"}:
        return category_text
    return "other"


def _manifest(tool_config: Any) -> dict[str, Any]:
    if isinstance(tool_config, str):
        try:
            tool_config = json.loads(tool_config)
        except (ValueError, TypeError):
            return {}
    if not isinstance(tool_config, dict):
        return {}
    manifest = tool_config.get("tool_package_manifest") or {}
    return manifest if isinstance(manifest, dict) else {}


def _compact_params_schema(schema: Any) -> dict[str, dict[str, Any]]:
    """把完整 JSON-Schema 压成前端参数表单需要的精简字段。

    只保留 ``type/title/description/default/minimum/maximum/enum``；
    大示例（长序列、长字符串默认值等）直接剔除，避免上下文体积失控。
    """
    if not isinstance(schema, dict):
        return {}
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict):
        return {}
    compact: dict[str, dict[str, Any]] = {}
    for name, spec in list(properties.items())[:MAX_SCHEMA_FIELDS]:
        if not isinstance(spec, dict):
            continue
        item: dict[str, Any] = {}
        for key in ("type", "title", "description", "default", "minimum", "maximum", "enum"):
            if key not in spec:
                continue
            value = spec[key]
            if key == "default" and isinstance(value, str) and len(value) > MAX_DEFAULT_STRING:
                continue
            if key == "description" and isinstance(value, str):
                value = value[:200]
            if key == "enum" and isinstance(value, list) and len(value) > 50:
                value = value[:50]
            item[key] = value
        if item:
            compact[str(name)] = item
    return compact


async def build_tool_catalog(db: AsyncSession) -> list[dict[str, Any]]:
    """列出当前平台「可被智能体使用」的工具及其产物契约。"""
    rows = await db.execute(
        select(Tool)
        .options(selectinload(Tool.current_version))
        .where(Tool.status == "published", Tool.is_public.is_(True))
    )
    catalog: list[dict[str, Any]] = []
    for tool in rows.scalars().all():
        version = tool.current_version
        if version is None or not version.is_active or version.deprecated:
            continue
        config = version.config
        manifest = _manifest(config)
        artifacts = (manifest.get("artifacts") or {}) if isinstance(manifest, dict) else {}
        params_schema = manifest.get("parameters_schema") or (
            config.get("parameters_schema") if isinstance(config, dict) else {}
        ) or {}
        catalog.append(
            {
                "slug": tool.slug,
                "name": tool.name,
                "category": tool.category,
                "description": (tool.description or "")[:200],
                "stage": classify_stage(tool.slug, tool.category),
                "inputs": [
                    {
                        "name": item.get("name"),
                        "type": item.get("type"),
                        "required": bool(item.get("required")),
                    }
                    for item in (artifacts.get("inputs") or [])
                ],
                "outputs": [
                    {"name": item.get("name"), "type": item.get("type")}
                    for item in (artifacts.get("outputs") or [])
                ],
                "params": sorted((params_schema.get("properties") or {}).keys()),
                "params_schema": _compact_params_schema(params_schema),
                "required": [
                    str(item)
                    for item in (params_schema.get("required") or [])
                    if str(item).strip()
                ],
            }
        )
    catalog.sort(key=lambda item: item["slug"])
    return catalog


async def load_parameter_schemas(
    db: AsyncSession, slugs: set[str] | list[str]
) -> dict[str, dict[str, Any]]:
    """返回 ``{tool_slug: 完整 parameters_schema}``，供后端校验使用。

    ``build_tool_catalog`` 里的 ``params_schema`` 为了控制 prompt 体积只保留前
    ``MAX_SCHEMA_FIELDS`` 个字段；审批/重跑校验必须拿真实工具版本里的完整
    schema，否则第 20 个以后的参数违规会被静默放行。
    """
    wanted = {str(slug) for slug in slugs if str(slug or "").strip()}
    if not wanted:
        return {}
    rows = await db.execute(
        select(Tool)
        .options(selectinload(Tool.current_version))
        .where(Tool.slug.in_(wanted))
    )
    schemas: dict[str, dict[str, Any]] = {}
    for tool in rows.scalars().all():
        version = tool.current_version
        if version is None:
            continue
        config = version.config
        manifest = _manifest(config)
        schema = manifest.get("parameters_schema") or (
            config.get("parameters_schema") if isinstance(config, dict) else {}
        ) or {}
        if isinstance(schema, dict) and schema:
            schemas[str(tool.slug)] = schema
    return schemas


async def build_project_context(db: AsyncSession, project_id: str) -> dict[str, Any]:
    project = await db.get(Project, project_id)
    if project is None:
        raise ValueError(f"项目不存在: {project_id}")

    target_rows = await db.execute(
        select(Target).where(Target.project_id == project_id).order_by(Target.created_at)
    )
    targets = target_rows.scalars().all()

    proteins: list[dict[str, Any]] = []
    for target in targets:
        rows = await db.execute(
            select(Protein).where(Protein.target_id == target.id).order_by(Protein.created_at)
        )
        for protein in rows.scalars().all():
            proteins.append(
                {
                    "id": protein.id,
                    "protein_id": protein.id,
                    "target_name": target.name,
                    "name": protein.name,
                    "seq_length": protein.seq_length,
                    "sequence_preview": (protein.sequence or "")[:SEQUENCE_PREVIEW],
                }
            )

    artifact_rows = await db.execute(
        select(Artifact.standard_type, func.count(Artifact.id))
        .where(Artifact.project_id == project_id)
        .group_by(Artifact.standard_type)
    )
    artifact_summary = {str(kind): int(count) for kind, count in artifact_rows.all()}

    recent_artifact_rows = await db.execute(
        select(Artifact)
        .where(Artifact.project_id == project_id)
        .order_by(Artifact.created_at.desc())
        .limit(12)
    )
    recent_artifacts = [
        {
            "id": artifact.id,
            "name": artifact.name,
            "standard_type": artifact.standard_type,
            "task_id": artifact.source_task_id,
        }
        for artifact in recent_artifact_rows.scalars().all()
    ]

    task_rows = await db.execute(
        select(Task.id, Task.name, Task.status)
        .where(Task.project_id == project_id)
        .order_by(Task.created_at.desc())
        .limit(8)
    )
    recent_tasks = [
        {"id": str(task_id), "name": (name or "")[:60], "status": str(status)}
        for task_id, name, status in task_rows.all()
    ]

    return {
        "project": {
            "id": project.id,
            "name": project.name,
            "goal": (project.goal or "")[:300],
        },
        "targets": [
            {
                "id": target.id,
                "name": target.name,
                "target_type": target.target_type,
                "gene_name": target.gene_name,
                "uniprot_id": target.uniprot_id,
            }
            for target in targets
        ],
        "proteins": proteins,
        "artifact_summary": artifact_summary,
        "recent_artifacts": recent_artifacts,
        "recent_tasks": recent_tasks,
        "tools": await build_tool_catalog(db),
    }


async def protein_sequence(db: AsyncSession, protein_id: str) -> str | None:
    protein = await db.get(Protein, protein_id)
    return protein.sequence if protein is not None else None
