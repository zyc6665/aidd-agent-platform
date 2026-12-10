"""Research project APIs."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, delete as sa_delete
from sqlalchemy import func, or_, select, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth.dependencies import get_current_user
from app.common.exceptions import ConflictException
from app.common.responses import success_response
from app.common.time import utcnow
from app.database.session import get_db
from app.files.file_records import delete_stored_content
from app.files.lifecycle_manager import collect_file_reference_sources
from app.feature_flags import require_feature_flag
from app.logging.audit import AuditAction, ResourceType
from app.models.artifacts import (
    Artifact,
    ArtifactLineage,
    ArtifactVersion,
    ArtifactVersionFile,
)
from app.models.data_resources import REF_TYPE_PROJECT, DataResourceRef
from app.models.activities import ActivityRecord, ImportBatch, ImportError
from app.models.executions import ExecutionRecord
from app.models.exclusions import ExclusionItem, ExclusionList
from app.models.project_data_grants import CompoundProjectRef, ProjectDataGrant
from app.models.files import File, FileAccessLog
from app.models.prediction_results import PredictionResult
from app.models.projects import Organization, Project, ProjectMember
from app.models.quotas import ProjectQuota
from app.models.statistics import FileStatistics
from app.models.tasks import Task
from app.models.users import User
from app.storage.factory import get_storage_backend
from app.models.workflows import (
    ResearchBoard,
    WorkflowDefinition,
    WorkflowRun,
)
from app.schemas.projects import (
    ProjectCreate,
    ProjectMemberCreate,
    ProjectMemberUpdate,
    ProjectUpdate,
)
from app.services.audit_mutations import record_domain_action
from app.services.domain_compounds import (
    delete_project_compound_rows,
    project_compound_counts,
)
from app.services.domain_targets import delete_project_domain_rows, project_domain_counts
from app.services.project_access import load_project_membership, require_project_role

logger = logging.getLogger(__name__)

router = APIRouter(
    dependencies=[Depends(require_feature_flag("AIDD_PROJECT_WORKSPACE_ENABLED"))]
)
DEFAULT_ORGANIZATION_SLUG = "default"


def _serialize(project: Project, membership: ProjectMember | None) -> dict:
    # Platform admins bypass membership, so ``membership`` may be None. The
    # top-level ``role`` is always a string so clients never have to null-check
    # it (admins without a member row report ``"admin"``).
    return {
        "id": project.id,
        "organization_id": project.organization_id,
        "created_by": project.created_by,
        "name": project.name,
        "goal": project.goal,
        "status": project.status,
        "model_policy": project.model_policy or {},
        "data_policy": project.data_policy or {},
        "version": project.version,
        "role": membership.role if membership is not None else "admin",
        # Kept for backward compatibility; may be null for an admin non-member.
        "membership": (
            {"id": membership.id, "role": membership.role}
            if membership is not None
            else None
        ),
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


def _serialize_member(membership: ProjectMember) -> dict:
    user = membership.user
    return {
        "id": membership.id,
        "project_id": membership.project_id,
        "user_id": membership.user_id,
        "username": user.username if user else None,
        "email": user.email if user else None,
        "display_name": user.display_name if user else None,
        "role": membership.role,
        "created_at": membership.created_at,
        "updated_at": membership.updated_at,
    }


def _serialize_artifact_version(version: ArtifactVersion) -> dict:
    return {
        "id": version.id,
        "version": version.version,
        "filename": version.filename,
        "content_type": version.content_type,
        "size_bytes": version.size_bytes,
        "sha256": version.sha256,
        "status": version.status,
        "expires_at": version.expires_at,
        "created_at": version.created_at,
        # 版本级来源（哪次执行产出、哪次尝试），供前端追溯与项目文物视图展示。
        "source_task_id": version.source_task_id,
        "source_attempt_id": version.source_attempt_id,
    }


def _serialize_artifact(artifact: Artifact) -> dict:
    return {
        "id": artifact.id,
        "project_id": artifact.project_id,
        "artifact_type": artifact.artifact_type,
        "semantic_type": artifact.semantic_type,
        "standard_type": artifact.standard_type,
        "standard_version": artifact.standard_version,
        "name": artifact.name,
        "description": artifact.description,
        "latest_version": _serialize_artifact_version(artifact.latest_version),
        "created_at": artifact.created_at,
        "updated_at": artifact.updated_at,
    }


def _serialize_project_task(task: Task) -> dict:
    return {
        "id": task.id,
        "name": task.name,
        "status": (task.status or "").lower(),
        "progress": task.progress,
        "progress_message": task.progress_message,
        "error_message": task.error_message,
        "tool_id": task.tool_id,
        "tool_name": task.tool.name if task.tool else None,
        "tool_slug": task.tool.slug if task.tool else None,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def _serialize_workflow_definition(workflow: WorkflowDefinition) -> dict:
    return {
        "id": workflow.id,
        "project_id": workflow.project_id,
        "name": workflow.name,
        "description": workflow.description,
        "status": workflow.status,
        "updated_at": workflow.updated_at,
        "created_at": workflow.created_at,
    }


async def _get_or_create_default_organization(db: AsyncSession) -> Organization:
    organization = (
        await db.execute(
            select(Organization).where(Organization.slug == DEFAULT_ORGANIZATION_SLUG)
        )
    ).scalar_one_or_none()
    if organization is None:
        organization = Organization(
            name="Default Organization", slug=DEFAULT_ORGANIZATION_SLUG
        )
        db.add(organization)
        await db.flush()
    return organization


@router.get("", response_model=dict)
async def list_projects(
    include_archived: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role == "admin":
        # Admins bypass membership everywhere else (get/update/members/...),
        # so the list must show every project too — otherwise a non-member
        # project 200s on detail but is invisible in the list.
        project_query = select(Project).order_by(Project.updated_at.desc())
        if not include_archived:
            project_query = project_query.where(Project.status != "archived")
        projects = (await db.execute(project_query)).scalars().all()
        items = [_serialize(project, None) for project in projects]
    else:
        query = (
            select(Project, ProjectMember)
            .join(ProjectMember, ProjectMember.project_id == Project.id)
            .where(ProjectMember.user_id == current_user.id)
            .order_by(Project.updated_at.desc())
        )
        if not include_archived:
            query = query.where(Project.status != "archived")
        result = await db.execute(query)
        items = [_serialize(project, member) for project, member in result.all()]
    return success_response(data={"items": items})


@router.post("", response_model=dict)
async def create_project(
    data: ProjectCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    organization = await _get_or_create_default_organization(db)
    project = Project(
        organization_id=organization.id,
        created_by=current_user.id,
        **data.model_dump(),
    )
    db.add(project)
    await db.flush()
    membership = ProjectMember(
        project_id=project.id, user_id=current_user.id, role="owner"
    )
    db.add(membership)
    await db.commit()
    await db.refresh(project)
    await db.refresh(membership)
    return success_response(
        data=_serialize(project, membership), message="研究项目已创建"
    )


@router.get("/{project_id}", response_model=dict)
async def get_project(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, membership = await load_project_membership(
        db,
        project_id=project_id,
        user_id=current_user.id,
    )
    return success_response(data=_serialize(project, membership))


@router.get("/{project_id}/overview", response_model=dict)
async def get_project_overview(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, membership = await load_project_membership(
        db,
        project_id=project_id,
        user_id=current_user.id,
    )
    task_filter = Task.project_id_expression() == project_id
    artifact_filter = (
        Artifact.project_id == project_id,
        ArtifactVersion.status == "available",
        or_(ArtifactVersion.expires_at.is_(None), ArtifactVersion.expires_at > utcnow()),
    )

    task_result = await db.execute(
        select(Task)
        .options(selectinload(Task.tool))
        .where(task_filter)
        .order_by(Task.updated_at.desc())
        .limit(8)
    )
    artifact_result = await db.execute(
        select(Artifact)
        .options(selectinload(Artifact.latest_version))
        .join(ArtifactVersion, ArtifactVersion.id == Artifact.latest_version_id)
        .where(*artifact_filter)
        .order_by(Artifact.updated_at.desc())
        .limit(8)
    )
    workflow_result = await db.execute(
        select(WorkflowDefinition)
        .where(WorkflowDefinition.project_id == project_id)
        .order_by(WorkflowDefinition.updated_at.desc())
        .limit(8)
    )
    task_count = await db.scalar(select(func.count(Task.id)).where(task_filter))
    artifact_count = await db.scalar(
        select(func.count(Artifact.id))
        .join(ArtifactVersion, ArtifactVersion.id == Artifact.latest_version_id)
        .where(*artifact_filter)
    )
    workflow_count = await db.scalar(
        select(func.count(WorkflowDefinition.id)).where(
            WorkflowDefinition.project_id == project_id
        )
    )
    domain_counts = await project_domain_counts(db, project_id=project_id)
    compound_counts = await project_compound_counts(db, project_id=project_id)
    return success_response(
        data={
            "project": _serialize(project, membership),
            "counts": {
                "artifacts": artifact_count or 0,
                "tasks": task_count or 0,
                "workflows": workflow_count or 0,
                "targets": domain_counts["targets"],
                "structures": domain_counts["structures"],
                "pockets": domain_counts["pockets"],
                "candidates": compound_counts["candidates"],
                "candidate_sets": compound_counts["candidate_sets"],
            },
            "tasks": [_serialize_project_task(task) for task in task_result.scalars()],
            "artifacts": [
                _serialize_artifact(artifact) for artifact in artifact_result.scalars()
            ],
            "workflows": [
                _serialize_workflow_definition(workflow)
                for workflow in workflow_result.scalars()
            ],
        }
    )


@router.patch("/{project_id}", response_model=dict)
async def update_project(
    project_id: str,
    data: ProjectUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, membership = await require_project_role(
        db,
        project_id=project_id,
        user=current_user,
        allowed_roles={"owner", "editor"},
    )
    values = data.model_dump(exclude_unset=True, exclude={"expected_version"})
    expected_version = data.expected_version
    values["updated_at"] = utcnow()
    if expected_version is not None:
        values["version"] = expected_version + 1
        result = await db.execute(
            sa_update(Project)
            .where(Project.id == project_id, Project.version == expected_version)
            .values(**values)
        )
        if result.rowcount == 0:
            await db.rollback()
            current_version = (
                await db.execute(
                    select(Project.version).where(Project.id == project_id)
                )
            ).scalar_one_or_none()
            raise ConflictException(
                "项目已被其他人修改，请刷新后重试",
                detail={"currentVersion": current_version},
            )
    else:
        values["version"] = (project.version or 1) + 1
        await db.execute(
            sa_update(Project).where(Project.id == project_id).values(**values)
        )
    await db.commit()
    await db.refresh(project)
    # 项目元数据变更是可逆动作，但同样要留痕（谁把项目改成了什么），
    # 字段名取自请求体，审计员无需再对比前后快照。
    record_domain_action(
        action=AuditAction.UPDATE,
        request=request,
        current_user=current_user,
        resource_type=ResourceType.PROJECT,
        resource_id=project_id,
        resource_name=str(project.name),
        changed_fields=sorted(data.model_fields_set - {"expected_version"}),
    )
    return success_response(
        data=_serialize(project, membership), message="研究项目已更新"
    )


@router.post("/{project_id}/archive", response_model=dict)
async def archive_project(
    project_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, membership = await require_project_role(
        db,
        project_id=project_id,
        user=current_user,
        allowed_roles={"owner", "editor"},
    )
    previous_status = str(project.status)
    project.status = "archived"
    await db.commit()
    await db.refresh(project)
    record_domain_action(
        action=AuditAction.UPDATE,
        request=request,
        current_user=current_user,
        resource_type=ResourceType.PROJECT,
        resource_id=project_id,
        resource_name=str(project.name),
        # 归档是可逆动作，但不是「无影响的动作」：结果会被默认列表藏起来，
        # 所以审计里要留下「从什么状态归档的」，撤销时才知道恢复成什么。
        previous_status=previous_status,
        status="archived",
    )
    return success_response(data=_serialize(project, membership), message="研究项目已归档")


@router.post("/{project_id}/unarchive", response_model=dict)
async def unarchive_project(
    project_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """撤销归档：把项目恢复成 ``active``。

    ``projects`` 表不记「归档前的状态」，所以恢复只能落在语义最宽的 ``active``——
    归档只是把项目从默认列表里移走（见 ``docs/04`` §项目状态），不是终态，
    恢复后它要能继续承接任务与产物。
    """
    project, membership = await require_project_role(
        db,
        project_id=project_id,
        user=current_user,
        allowed_roles={"owner", "editor"},
    )
    if str(project.status) != "archived":
        raise ConflictException("项目当前未归档，无需撤销归档")
    project.status = "active"
    await db.commit()
    await db.refresh(project)
    record_domain_action(
        action=AuditAction.UPDATE,
        request=request,
        current_user=current_user,
        resource_type=ResourceType.PROJECT,
        resource_id=project_id,
        resource_name=str(project.name),
        previous_status="archived",
        status="active",
    )
    return success_response(data=_serialize(project, membership), message="已撤销归档")



async def _delete_project_related_rows(db: AsyncSession, project_id: str) -> None:
    # ``data_resource_ref.project_id`` 是 restrictive 外键（见迁移
    # 20261207_01）：必须在删除 projects 行之前清掉关联，否则 PG 上会
    # ForeignKeyViolation 回滚整个删除事务，且此前已执行的存储对象删除无法撤销。
    # 兼容历史数据：项目级关联的 project_id 与 ref_id 都应指向该项目。
    await db.execute(
        sa_delete(DataResourceRef).where(
            or_(
                DataResourceRef.project_id == project_id,
                and_(
                    DataResourceRef.ref_type == REF_TYPE_PROJECT,
                    DataResourceRef.ref_id == project_id,
                ),
            )
        )
    )
    # 排除清单（MOL-02-7）：``exclusion_item`` 只有 ``exclusion_list_id`` 外键，
    # 没有直接指向项目的列。先按项目取出清单 ID，再显式删子行、主行——SQLite
    # 默认不强制外键，且仓库口径是删除路径显式清理而不是依赖 ON DELETE CASCADE。
    # 本函数运行在 delete_project 已持有的 ``Project`` 行锁内，清单创建 / 条目
    # 追加路径同样先锁同一个 projects 行，因此不会在清理之后又插回新行。
    exclusion_list_ids = list(
        (
            await db.execute(
                select(ExclusionList.exclusion_list_id).where(
                    ExclusionList.project_id == project_id
                )
            )
        ).scalars()
    )
    if exclusion_list_ids:
        await db.execute(
            sa_delete(ExclusionItem).where(
                ExclusionItem.exclusion_list_id.in_(exclusion_list_ids)
            )
        )
        await db.execute(
            sa_delete(ExclusionList).where(
                ExclusionList.exclusion_list_id.in_(exclusion_list_ids)
            )
        )
    # 项目间数据授权与化合物项目引用（DATA-01-5）：两张表都有指向
    # ``projects.id`` 的外键，必须在删除 projects 行之前显式清理，否则 PG 上
    # ForeignKeyViolation 会让整个删除事务回滚（此前已执行的存储对象删除无法
    # 撤销）。授权按源 / 目标任一方向命中；引用按项目归属删除。
    await db.execute(
        sa_delete(ProjectDataGrant).where(
            or_(
                ProjectDataGrant.source_project_id == project_id,
                ProjectDataGrant.target_project_id == project_id,
            )
        )
    )
    await db.execute(
        sa_delete(CompoundProjectRef).where(
            CompoundProjectRef.project_id == project_id
        )
    )
    artifact_ids = list(
        (
            await db.execute(select(Artifact.id).where(Artifact.project_id == project_id))
        ).scalars()
    )
    if artifact_ids:
        await db.execute(
            sa_update(Artifact)
            .where(Artifact.id.in_(artifact_ids))
            .values(latest_version_id=None)
        )
        await db.execute(
            sa_delete(ArtifactLineage).where(ArtifactLineage.project_id == project_id)
        )
        # 先删对象再删行：只删行会在对象存储留下永久孤儿（无法再从库里枚举）。
        storage_keys = list(
            (
                await db.execute(
                    select(ArtifactVersion.storage_key).where(
                        ArtifactVersion.artifact_id.in_(artifact_ids)
                    )
                )
            ).scalars()
        )
        storage_backend = get_storage_backend()
        for storage_key in storage_keys:
            if not storage_key:
                continue
            try:
                await storage_backend.delete(storage_key)
            except Exception:  # noqa: BLE001 - 单个对象失败不阻塞项目删除
                logger.warning("删除项目产物对象失败: %s", storage_key, exc_info=True)
        # ArtifactVersionFile.artifact_version_id 外键没有 ondelete（见
        # 20260801_01_standard_artifact_versions.py），必须显式先删子行，
        # 否则 PG 上删版本会 ForeignKeyViolation 导致整个删除事务回滚。
        version_ids = list(
            (
                await db.execute(
                    select(ArtifactVersion.id).where(
                        ArtifactVersion.artifact_id.in_(artifact_ids)
                    )
                )
            ).scalars()
        )
        if version_ids:
            await db.execute(
                sa_delete(ArtifactVersionFile).where(
                    ArtifactVersionFile.artifact_version_id.in_(version_ids)
                )
            )
        await db.execute(
            sa_delete(ArtifactVersion).where(ArtifactVersion.artifact_id.in_(artifact_ids))
        )
        await db.execute(sa_delete(Artifact).where(Artifact.id.in_(artifact_ids)))

    await db.execute(sa_delete(ExecutionRecord).where(ExecutionRecord.project_id == project_id))
    await db.execute(sa_delete(WorkflowRun).where(WorkflowRun.project_id == project_id))
    await db.execute(
        sa_delete(WorkflowDefinition).where(WorkflowDefinition.project_id == project_id)
    )
    await db.execute(sa_delete(ResearchBoard).where(ResearchBoard.project_id == project_id))
    # 导入批次 / 活性数据（PR-2E / DATA-02-3 / DATA-03-4）必须先于文件清理：
    # ``import_batch.file_id`` 外键指向 ``files``，``activity_record.dataset_id``
    # 与 ``import_batch.dataset_id`` 指向 ``datasets``。三张表都没有 ON DELETE
    # CASCADE（SQLite 默认还不强制外键），若先删文件 / 数据集，PG 上会直接
    # ForeignKeyViolation 让整个删除事务回滚。按「错误 → 活性 → 批次」显式清理。
    project_batch_ids = select(ImportBatch.import_batch_id).where(
        ImportBatch.project_id == project_id
    )
    await db.execute(
        sa_delete(ImportError).where(
            ImportError.import_batch_id.in_(project_batch_ids)
        )
    )
    await db.execute(
        sa_delete(ActivityRecord).where(ActivityRecord.project_id == project_id)
    )
    await db.execute(
        sa_delete(ImportBatch).where(ImportBatch.project_id == project_id)
    )
    # 项目内的普通文件（USER_INPUT / system / SYSTEM / UPLOAD 等）不在 artifact_gc
    # 的回收范围内（它只回收 source_type='tool_output'），只把 project_id 置 NULL
    # 会让对象永久泄漏、files 行永久孤儿。因此先删存储对象再删行；删除是幂等的，
    # 与 artifact_gc 的职责不重叠（这里只处理 project_id 指向该项目的记录）。
    project_files = list(
        (await db.execute(select(File).where(File.project_id == project_id))).scalars()
    )
    project_file_ids = [file_record.id for file_record in project_files]
    # 上传去重按 sha256 + owner 查（files.py 的上传路径不带 project 过滤），同一个
    # File 行可能被同一 owner 的多个项目共用，后续项目只是没有 project_id。只要它
    # 仍被任何产物版本外键或任务输入/输出/快照引用，删 File 行在 PG 上就会
    # ForeignKeyViolation（JSON/裸列则留下悬挂引用）并破坏其它项目。
    # 引用判定统一走 lifecycle_manager 的 collect_file_reference_sources，避免
    # 项目删除与单文件删除各维护一套表清单。
    referenced_file_ids: set[str] = set()
    if project_file_ids:
        reference_sources = await collect_file_reference_sources(
            db, project_file_ids
        )
        referenced_file_ids = {
            file_id for file_id, labels in reference_sources.items() if labels
        }
    deletable_files = [
        file_record
        for file_record in project_files
        if file_record.id not in referenced_file_ids
    ]
    for file_record in project_files:
        if file_record.id in referenced_file_ids:
            logger.info(
                "文件仍被其它项目产物或任务引用，跳过删除: file_id=%s",
                file_record.id,
            )
    if deletable_files:
        deletable_file_ids = [file_record.id for file_record in deletable_files]
        # file_access_logs 同样没有 ondelete，且批量 delete 不会触发 ORM 的
        # cascade；file_statistics 虽有 ondelete=CASCADE，但 SQLite 默认不强制
        # 外键，显式清理可避免留下孤儿统计行。
        await db.execute(
            sa_delete(FileAccessLog).where(FileAccessLog.file_id.in_(deletable_file_ids))
        )
        await db.execute(
            sa_delete(FileStatistics).where(FileStatistics.file_id.in_(deletable_file_ids))
        )
        for file_record in deletable_files:
            try:
                await delete_stored_content(file_record)
            except Exception:  # noqa: BLE001 - 单个对象失败不阻塞项目删除
                logger.warning("删除项目文件对象失败: %s", file_record.id, exc_info=True)
        await db.execute(sa_delete(File).where(File.id.in_(deletable_file_ids)))
    # 预测结果（PR-2D / ADMET-05）：`prediction_result` 同时外键指向
    # projects / tasks / candidates / targets。tasks 是 SET NULL 会存活，但
    # candidates / targets 在本函数后面会被硬删——必须先按 project_id 清掉
    # 预测结果，否则 PG 上 ForeignKeyViolation 会让整个删除事务回滚（此前已
    # 执行的存储对象删除无法撤销）。写入路径同样先锁 projects 行，不会在清理
    # 之后又插回新行。
    await db.execute(
        sa_delete(PredictionResult).where(PredictionResult.project_id == project_id)
    )
    await delete_project_compound_rows(db, project_id=project_id)
    await delete_project_domain_rows(db, project_id=project_id)
    # 配额是项目的一等附属行，必须在删项目之前显式清掉：`project_quotas.project_id`
    # 是普通外键（SQLite 默认不强制），留着孤儿行会让重建同名项目沿用旧配额，
    # 也会让 `GET /compute/quota` 把已删项目的额度继续算进分母。
    await db.execute(sa_delete(ProjectQuota).where(ProjectQuota.project_id == project_id))
    await db.execute(sa_delete(ProjectMember).where(ProjectMember.project_id == project_id))


@router.delete("/{project_id}", response_model=dict)
async def delete_project(
    project_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, _membership = await require_project_role(
        db,
        project_id=project_id,
        user=current_user,
        allowed_roles={"owner"},
    )
    # 先锁住 projects 行再清理：与 data_resources.create_ref 的项目级绑定
    # 串行化（它也先锁同一个 projects 行）。否则并发 create_ref 可能恰好在
    # ``_delete_project_related_rows`` 清完关联之后、最后 ``DELETE FROM
    # projects`` 之前插入一行 ref：PG 上外键会让整个删除事务回滚，而此前的
    # 对象存储删除已经执行、无法撤销，项目就变成「关联还在、对象没了」的
    # 半删状态。行锁把窗口彻底关掉。
    locked_project_id = await db.scalar(
        select(Project.id)
        .where(Project.id == project_id)
        .with_for_update()
    )
    if locked_project_id is None:
        # 权限校验之后被并发删除：等价于项目不存在。
        raise HTTPException(status_code=404, detail="研究项目不存在")
    deleted_id = project.id
    # 删除不可逆，且删完 projects 行就 join 不到名字了：必须在删除前取快照。
    project_name = str(project.name)
    await _delete_project_related_rows(db, project_id=project.id)
    await db.delete(project)
    await db.commit()
    record_domain_action(
        action=AuditAction.DELETE,
        request=request,
        current_user=current_user,
        resource_type=ResourceType.PROJECT,
        resource_id=deleted_id,
        resource_name=project_name,
    )
    return success_response(data={"id": deleted_id}, message="研究项目已删除")


@router.get("/{project_id}/members", response_model=dict)
async def list_project_members(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await load_project_membership(
        db,
        project_id=project_id,
        user_id=current_user.id,
    )
    members = (
        (
            await db.execute(
                select(ProjectMember)
                .options(selectinload(ProjectMember.user))
                .where(ProjectMember.project_id == project_id)
                .order_by(ProjectMember.created_at.asc(), ProjectMember.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return success_response(
        data={"items": [_serialize_member(member) for member in members]}
    )


@router.post("/{project_id}/members", response_model=dict)
async def add_project_member(
    project_id: str,
    data: ProjectMemberCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, _membership = await require_project_role(
        db,
        project_id=project_id,
        user=current_user,
        allowed_roles={"owner"},
    )
    user = None
    if data.username:
        user = (
            await db.execute(
                select(User).where(func.lower(User.username) == data.username.lower())
            )
        ).scalar_one_or_none()
    elif data.email:
        user = (
            await db.execute(select(User).where(User.email == data.email))
        ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    existing = (
        await db.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="用户已经是项目成员")
    membership = ProjectMember(project_id=project_id, user_id=user.id, role=data.role)
    db.add(membership)
    await db.commit()
    await db.refresh(membership)
    await db.refresh(user)
    membership.user = user
    # 「把某人加进项目」是数据外带的前置动作，与删除同等重要：审计行里
    # 必须能直接看到被操作的 username 与授予的角色，而不是只剩一个 UUID。
    record_domain_action(
        action=AuditAction.CREATE,
        request=request,
        current_user=current_user,
        resource_type=ResourceType.PROJECT,
        resource_id=project_id,
        resource_name=str(project.name),
        member_username=user.username,
        member_role=data.role,
    )
    return success_response(
        data=_serialize_member(membership),
        message="项目成员已添加",
    )


async def _load_project_member_or_404(
    db: AsyncSession,
    *,
    project_id: str,
    membership_id: str,
) -> ProjectMember:
    membership = (
        await db.execute(
            select(ProjectMember)
            .options(selectinload(ProjectMember.user))
            .where(
                ProjectMember.project_id == project_id,
                ProjectMember.id == membership_id,
            )
        )
    ).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="项目成员不存在")
    return membership


async def _project_owner_count(db: AsyncSession, project_id: str) -> int:
    return (
        await db.scalar(
            select(func.count(ProjectMember.id)).where(
                ProjectMember.project_id == project_id,
                ProjectMember.role == "owner",
            )
        )
        or 0
    )


@router.patch("/{project_id}/members/{membership_id}", response_model=dict)
async def update_project_member(
    project_id: str,
    membership_id: str,
    data: ProjectMemberUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, _membership = await require_project_role(
        db,
        project_id=project_id,
        user=current_user,
        allowed_roles={"owner"},
    )
    membership = await _load_project_member_or_404(
        db,
        project_id=project_id,
        membership_id=membership_id,
    )
    if membership.role == "owner" and data.role != "owner":
        raise HTTPException(status_code=400, detail="不能修改项目 owner 角色")
    # 提权/降权是「只读用户变成可写可删」的关键动作，审计行里必须同时留下
    # 被操作用户名与变更前后角色，事后才看得出谁在什么时候放开了什么权限。
    role_before = membership.role
    member_username = membership.user.username if membership.user else None
    membership.role = data.role
    await db.commit()
    await db.refresh(membership)
    record_domain_action(
        action=AuditAction.UPDATE,
        request=request,
        current_user=current_user,
        resource_type=ResourceType.PROJECT,
        resource_id=project_id,
        resource_name=str(project.name),
        member_username=member_username,
        role_before=role_before,
        role_after=data.role,
    )
    return success_response(data=_serialize_member(membership), message="项目成员已更新")


@router.delete("/{project_id}/members/{membership_id}", response_model=dict)
async def remove_project_member(
    project_id: str,
    membership_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, _membership = await require_project_role(
        db,
        project_id=project_id,
        user=current_user,
        allowed_roles={"owner"},
    )
    membership = await _load_project_member_or_404(
        db,
        project_id=project_id,
        membership_id=membership_id,
    )
    if membership.role == "owner" and await _project_owner_count(db, project_id) <= 1:
        raise HTTPException(status_code=400, detail="不能移除项目最后一个 owner")
    removed_id = membership.id
    # 删除成员行后 username 就取不到了：先取快照，再删除。
    removed_username = membership.user.username if membership.user else None
    removed_role = membership.role
    await db.delete(membership)
    await db.commit()
    record_domain_action(
        action=AuditAction.DELETE,
        request=request,
        current_user=current_user,
        resource_type=ResourceType.PROJECT,
        resource_id=project_id,
        resource_name=str(project.name),
        member_username=removed_username,
        member_role=removed_role,
    )
    return success_response(data={"id": removed_id}, message="项目成员已移除")
