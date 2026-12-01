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
            }
        )
    catalog.sort(key=lambda item: item["slug"])
    return catalog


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

    task_rows = await db.execute(
        select(Task.name, Task.status)
        .where(Task.project_id == project_id)
        .order_by(Task.created_at.desc())
        .limit(8)
    )
    recent_tasks = [
        {"name": (name or "")[:60], "status": str(status)}
        for name, status in task_rows.all()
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
            }
            for target in targets
        ],
        "proteins": proteins,
        "artifact_summary": artifact_summary,
        "recent_tasks": recent_tasks,
        "tools": await build_tool_catalog(db),
    }


async def protein_sequence(db: AsyncSession, protein_id: str) -> str | None:
    protein = await db.get(Protein, protein_id)
    return protein.sequence if protein is not None else None
