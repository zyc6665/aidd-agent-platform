"""工作流桥接服务（DEV07 / 设计 v2.0 §6.1–§6.4）。

负责把研究执行意图绑定到既有工作流运行记录，并保持两事务边界：

* **T1 接单**（:func:`accept_command`）：复用 ``runtime.reserve_intent``，同一
  业务键只预留一笔预算、只产生一个执行意图；
* **T2 绑定**（:func:`bind_intent`）：锁 Campaign → 锁 ExecutionIntent，核对
  授权、版本/摘要与项目归属，用 ``prepare_workflow_run`` 只 flush 工作流运行
  记录并写关联；**严禁 commit 与派发**；已有映射直接复用（幂等重放）；
* **T3 派发**（:func:`dispatch_after_commit`）：仅在调用方提交绑定之后调用，
  复用 ``start_ready_workflow_nodes`` 的节点状态幂等；取消请求/终态/暂停时不
  创建新派发；
* **T4 收口**（:func:`settle_intent`）：按实际尝试唯一结算一次预算，未知后端
  状态保留预留并标记 ``reconciling``；
* **取消请求**（:func:`request_job_cancel`）：锁 Campaign 校验版本后按公开作业
  引用定位意图，写 ``cancel_state="requested"`` 与持久事件，保留预算预留。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import event as sa_event
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.common.exceptions import NotFoundException, ValidationException
from app.common.time import utcnow
from app.database.errors import is_unique_violation_error
from app.models.campaigns import Campaign, CampaignGrant, CampaignRevision
from app.models.research_runtime import (
    BudgetAccount,
    BudgetEntry,
    CampaignEvent,
    ExecutionIntent,
)
from app.models.tools import Tool
from app.models.users import User
from app.models.workflows import WorkflowDefinition, WorkflowRun
from app.schemas.workflows import WorkflowRunCreate
from app.services.campaigns import runtime
from app.services.campaigns.policy import canonical_json
from app.services.project_access import require_project_role
from app.services.workflow_run_materialization import materialize_workflow_run_definition
from app.services.workflow_runs import prepare_workflow_run
from app.services.workflow_scheduler import start_ready_workflow_nodes
from app.services.workflow_tool_lookup import load_available_workflow_tool
from app.services.workflow_tool_version import load_resolved_tool_version
from app.services.workflow_validation import (
    is_loop_node,
    is_tool_node,
    validate_workflow_definition,
)

#: 执行意图状态（设计 §6.4）。
INTENT_RESERVED = "reserved"
INTENT_BOUND = "bound"
INTENT_SUBMITTED = "submitted"
INTENT_TERMINAL = "terminal"
INTENT_SETTLED = "settled"
INTENT_RECONCILING = "reconciling"
INTENT_VOID = "void"

#: 取消请求状态（设计 §6.2 / §7.2）。
CANCEL_REQUESTED = "requested"

#: 事件类型。
EVENT_WORKFLOW_BOUND = "workflow.bound"
EVENT_WORKFLOW_DISPATCHED = "workflow.dispatched"
EVENT_JOB_CANCEL_REQUESTED = "job.cancel_requested"
EVENT_INTENT_SETTLED = "intent.settled"
EVENT_INTENT_RECONCILING = "intent.reconciling"

#: 绑定相关写权限角色（viewer 只读，不得绑定/重放）。
WRITE_ROLES = frozenset({"runner", "editor", "owner"})

#: 桥接层拒绝原因（路由层可映射为 409/422）。
REASON_PROJECT_MISMATCH = "PROJECT_MISMATCH"
REASON_INTENT_STATE = "INTENT_STATE_CONFLICT"
REASON_INTENT_CANCELLED = "INTENT_CANCELLED"
REASON_INTENT_NOT_BOUND = "INTENT_NOT_BOUND"
REASON_CAMPAIGN_PAUSED = "CAMPAIGN_PAUSED"
REASON_CAMPAIGN_NOT_DISPATCHABLE = "CAMPAIGN_NOT_DISPATCHABLE"
REASON_GRANT_EXPIRED = "GRANT_EXPIRED"
REASON_BINDING_UNCOMMITTED = "BINDING_NOT_COMMITTED"
REASON_BINDING_DRIFT = "BINDING_DRIFT"
REASON_TOOL_VERSION_DRIFT = "TOOL_VERSION_DRIFT"
REASON_DEFINITION_STATUS = "DEFINITION_STATUS_INVALID"
REASON_WORKFLOW_RUN_CANCELED = "WORKFLOW_RUN_CANCELED"

#: 允许用于研究任务绑定的工作流定义状态。
ALLOWED_DEFINITION_STATUSES = frozenset({"active"})

#: 暂停/阻塞的 Campaign 不允许新绑定或新派发。
CAMPAIGN_PAUSED_STATUSES = frozenset({"paused", "blocked"})
#: 终态或停止的 Campaign 同样不允许新派发。
CAMPAIGN_NO_DISPATCH_STATUSES = frozenset(
    {"paused", "blocked", "stopped", "completed"}
)

#: AsyncSession.info 中记录「已 flush 但尚未 commit」的绑定意图集合。
_PENDING_BINDINGS_INFO_KEY = "campaigns_pending_binding_intent_ids"
_PENDING_BINDING_LISTENER_KEY = "campaigns_pending_binding_listener"
#: 进程内兜底：同一进程里跨会话也识别未提交绑定（SQLite StaticPool 共享连接）。
_PENDING_BINDING_INTENTS: set[str] = set()

#: 后端结果状态归类：成功终态 / 失败终态 / 其余视为未知或仍在途。
_RESULT_SUCCESS_STATES = frozenset(
    {"success", "succeeded", "completed", "done", "ok", "passed"}
)
_RESULT_FAILURE_STATES = frozenset(
    {"failure", "failed", "canceled", "cancelled", "stopped", "error", "terminated", "aborted"}
)


@dataclass(frozen=True)
class IntentBinding:
    """T2 绑定结果：意图与唯一工作流运行的关联。"""

    intent_id: str
    workflow_run_id: str
    plan_digest: str
    step_key: str
    attempt: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DispatchAdmission:
    """研究关联运行共享准入判定结果（T3 / sync / retry 共用）。"""

    allowed: bool
    reason: str | None = None
    fields: tuple[str, ...] = ()
    intent: ExecutionIntent | None = None
    campaign: Campaign | None = None
    run: WorkflowRun | None = None
    binding_digest: str | None = None


@dataclass(frozen=True)
class CancelJobResult:
    """取消请求回执（与契约 ``cancel`` 的 202 data 对齐）。"""

    job_id: str
    state: str


@dataclass(frozen=True)
class SettlementResult:
    """T4 收口结果：预算结算一次，重复调用返回既有结算。"""

    intent_id: str
    state: str
    replayed: bool
    settled_units: int = 0
    released_units: int = 0
    adjusted_units: int = 0
    account: BudgetAccount | None = None


# ---------------------------------------------------------------------------
# 内部加载 / 锁辅助（固定锁顺序：Campaign → ExecutionIntent）
# ---------------------------------------------------------------------------


async def _lock_campaign(db: AsyncSession, campaign_id: str) -> Campaign | None:
    return (
        await db.execute(
            select(Campaign)
            .where(Campaign.id == str(campaign_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _lock_intent(
    db: AsyncSession, intent_id: str
) -> ExecutionIntent | None:
    return (
        await db.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == str(intent_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _lock_grant(
    db: AsyncSession, *, grant_id: str, campaign_id: str
) -> CampaignGrant | None:
    return (
        await db.execute(
            select(CampaignGrant)
            .where(
                CampaignGrant.id == str(grant_id),
                CampaignGrant.campaign_id == str(campaign_id),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _load_intent(
    db: AsyncSession, intent_id: str
) -> ExecutionIntent | None:
    return (
        await db.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == str(intent_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _load_run(db: AsyncSession, run_id: str) -> WorkflowRun | None:
    return (
        await db.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == str(run_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _lock_definition_record(
    db: AsyncSession, definition_id: str
) -> WorkflowDefinition | None:
    """按固定锁序最后锁定 WorkflowDefinition，防止校验与提交之间定义变更。

    固定锁序：Campaign → CampaignGrant → ExecutionIntent → WorkflowDefinition。
    """
    return (
        await db.execute(
            select(WorkflowDefinition)
            .where(WorkflowDefinition.id == str(definition_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _current_plan_digest(
    db: AsyncSession, campaign: Campaign
) -> str | None:
    revision = (
        await db.execute(
            select(CampaignRevision)
            .where(
                CampaignRevision.campaign_id == str(campaign.id),
                CampaignRevision.revision == int(campaign.current_revision),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if revision is None:
        return None
    return runtime.campaign_plan_digest(campaign, revision)


def _is_expired(expires_at: datetime | None) -> bool:
    if expires_at is None:
        return False
    value = expires_at
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value <= utcnow()


def _binding_from_intent(
    intent: ExecutionIntent,
    run: WorkflowRun,
    *,
    campaign_id: str,
    replayed: bool,
    binding_digest: str | None = None,
) -> IntentBinding:
    metadata: dict[str, Any] = {
        "replayed": replayed,
        "campaign_id": str(campaign_id),
        "workflow_definition_id": str(run.workflow_definition_id),
    }
    if binding_digest:
        metadata["binding_digest"] = str(binding_digest)
    return IntentBinding(
        intent_id=str(intent.id),
        workflow_run_id=str(run.id),
        plan_digest=str(intent.plan_digest),
        step_key=str(intent.step_key),
        attempt=int(intent.attempt or 1),
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# 绑定摘要与工具版本约束
# ---------------------------------------------------------------------------


def _definition_payload(record: WorkflowDefinition) -> dict[str, Any]:
    return {
        "nodes": [dict(node) for node in (record.nodes or [])],
        "edges": [dict(edge) for edge in (record.edges or [])],
        "selected_tool_by_node": dict(record.selected_tool_by_node or {}),
        "artifact_bindings_by_node": dict(record.artifact_bindings_by_node or {}),
    }


def _iter_tool_nodes(
    definition: Mapping[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """列出工具节点（含 loop body 子节点）及其稳定路径。"""
    result: list[tuple[str, dict[str, Any]]] = []
    for node in definition.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        node_dict = dict(node)
        node_path = str(node_dict.get("id") or "")
        if is_tool_node(node_dict):
            result.append((node_path, node_dict))
        if is_loop_node(node_dict):
            for body_node in node_dict.get("body") or []:
                if isinstance(body_node, Mapping) and is_tool_node(dict(body_node)):
                    result.append(
                        (
                            f"{node_path}:{body_node.get('id') or ''}",
                            dict(body_node),
                        )
                    )
    return result


async def _refresh_workflow_tools(
    db: AsyncSession, definition: Mapping[str, Any]
) -> None:
    """强制刷新工具及其当前版本，避免身份映射里的旧版本掩盖漂移。"""
    for _path, node in _iter_tool_nodes(definition):
        statement = select(Tool).options(selectinload(Tool.current_version))
        if node.get("tool_id"):
            statement = statement.where(Tool.id == str(node.get("tool_id")))
        elif node.get("tool_slug"):
            statement = statement.where(Tool.slug == str(node.get("tool_slug")))
        else:
            continue
        await db.execute(statement.execution_options(populate_existing=True))


async def _validate_definition_tool_pins(
    db: AsyncSession, definition: Mapping[str, Any]
) -> None:
    """绑定前核对定义里声明的工具版本快照与当前可用版本一致。"""
    await _refresh_workflow_tools(db, definition)
    for _path, node in _iter_tool_nodes(definition):
        tool = await load_available_workflow_tool(db, node=node)
        if (
            node.get("tool_id")
            and node.get("tool_slug")
            and str(tool.slug) != str(node.get("tool_slug"))
        ):
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_slug",)
            )
        declared = node.get("tool_version")
        if isinstance(declared, Mapping):
            pinned_id = declared.get("id")
            pinned_version = declared.get("version")
            if pinned_id and str(pinned_id) != str(tool.current_version_id):
                raise runtime.CampaignRuntimeConflict(
                    REASON_TOOL_VERSION_DRIFT, ("tool_version",)
                )
            if (
                pinned_version
                and tool.current_version is not None
                and str(pinned_version) != str(tool.current_version.version)
            ):
                raise runtime.CampaignRuntimeConflict(
                    REASON_TOOL_VERSION_DRIFT, ("tool_version",)
                )
        pinned_field = node.get("tool_version_id")
        if pinned_field and str(pinned_field) != str(tool.current_version_id):
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_version",)
            )


async def _validate_materialized_tool_nodes(
    db: AsyncSession, materialized_definition: Mapping[str, Any]
) -> None:
    """核对物化后的工具节点都已固定到有效版本且无未固定/不可用工具。"""
    await _refresh_workflow_tools(db, materialized_definition)
    for _path, node in _iter_tool_nodes(materialized_definition):
        tool_id = node.get("tool_id")
        tool_slug = node.get("tool_slug")
        snapshot = node.get("tool_version")
        if (
            not tool_id
            or not tool_slug
            or not isinstance(snapshot, Mapping)
            or not snapshot.get("id")
            or not snapshot.get("version")
        ):
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_version",)
            )
        try:
            tool = await load_available_workflow_tool(db, node=node)
            version = await load_resolved_tool_version(
                db, tool=tool, resolved_version_id=snapshot.get("id")
            )
        except ValidationException as exc:
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_version",)
            ) from exc
        if str(tool.id) != str(tool_id):
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_id",)
            )
        if str(tool.current_version_id) != str(snapshot.get("id")):
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_version",)
            )
        if version is None or getattr(version, "id", None) is None:
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_version",)
            )
        if str(snapshot.get("version")) != str(getattr(version, "version", "")):
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_version",)
            )
        if getattr(version, "is_active", None) is not True or (
            getattr(version, "deprecated", None) is True
        ):
            raise runtime.CampaignRuntimeConflict(
                REASON_TOOL_VERSION_DRIFT, ("tool_version",)
            )


def _compute_binding_digest(
    *,
    workflow_definition_id: str,
    project_id: str | None,
    materialized_definition: Mapping[str, Any],
) -> str:
    """计算实际工作流定义与物化工具版本的规范摘要（sha256）。"""
    tool_versions = sorted(
        (
            {
                "path": path,
                "tool_id": str(node.get("tool_id") or ""),
                "tool_slug": str(node.get("tool_slug") or ""),
                "version_id": str(
                    (node.get("tool_version") or {}).get("id")
                    if isinstance(node.get("tool_version"), Mapping)
                    else ""
                ),
                "version": str(
                    (node.get("tool_version") or {}).get("version")
                    if isinstance(node.get("tool_version"), Mapping)
                    else ""
                ),
            }
            for path, node in _iter_tool_nodes(materialized_definition)
        ),
        key=lambda item: item["path"],
    )
    payload = {
        "workflow_definition_id": str(workflow_definition_id),
        "project_id": str(project_id or ""),
        "nodes": list(materialized_definition.get("nodes") or []),
        "edges": list(materialized_definition.get("edges") or []),
        "selected_tool_by_node": dict(
            materialized_definition.get("selected_tool_by_node") or {}
        ),
        "artifact_bindings_by_node": dict(
            materialized_definition.get("artifact_bindings_by_node") or {}
        ),
        "tool_versions": tool_versions,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


async def _load_definition_record(
    db: AsyncSession, definition_id: str, *, lock: bool = False
) -> WorkflowDefinition | None:
    if lock:
        return await _lock_definition_record(db, definition_id)
    return (
        await db.execute(
            select(WorkflowDefinition)
            .where(WorkflowDefinition.id == str(definition_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _load_binding_digest(
    db: AsyncSession, intent: ExecutionIntent
) -> str | None:
    """从 ``workflow.bound`` 事件读取该意图绑定时记录的摘要。"""
    events = (
        await db.execute(
            select(CampaignEvent)
            .where(
                CampaignEvent.campaign_id == str(intent.campaign_id),
                CampaignEvent.type == EVENT_WORKFLOW_BOUND,
            )
            .order_by(CampaignEvent.seq.desc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    for event in events:
        data = dict(event.data or {})
        if str(data.get("intent_id") or "") != str(intent.id):
            continue
        digest = data.get("binding_digest")
        if digest:
            return str(digest)
    return None


async def _current_binding_digest(
    db: AsyncSession, definition_record: WorkflowDefinition
) -> str:
    """按当前定义内容与当前可用工具版本重新物化并计算摘要。"""
    definition = _definition_payload(definition_record)
    validate_workflow_definition(definition)
    await _refresh_workflow_tools(db, definition)
    materialized = await materialize_workflow_run_definition(db, definition=definition)
    await _validate_materialized_tool_nodes(db, materialized)
    return _compute_binding_digest(
        workflow_definition_id=str(definition_record.id),
        project_id=definition_record.project_id,
        materialized_definition=materialized,
    )


async def _verify_binding_integrity(
    db: AsyncSession,
    campaign: Campaign,
    intent: ExecutionIntent,
    run: WorkflowRun,
    *,
    lock_definition: bool = True,
) -> str:
    """复核绑定摘要与当前工作流定义/工具版本一致，漂移则拒绝。

    绑定与派发准入路径会持有 WorkflowDefinition 行锁（``lock_definition=True``），
    使摘要校验一直保护到任务提交边界；定义并发修改在锁释放后才会被看到，
    下一次校验会因摘要不一致而拒绝并要求重新预演。
    """
    record = await _load_definition_record(
        db, str(run.workflow_definition_id), lock=lock_definition
    )
    if record is None:
        raise runtime.CampaignRuntimeConflict(
            REASON_BINDING_DRIFT, ("workflow_definition_id",)
        )
    if str(record.project_id or "") != str(campaign.project_id):
        raise runtime.CampaignRuntimeConflict(
            REASON_PROJECT_MISMATCH, ("workflow_definition_id",)
        )
    if str(record.status) not in ALLOWED_DEFINITION_STATUSES:
        raise runtime.CampaignRuntimeConflict(
            REASON_DEFINITION_STATUS, ("status",)
        )
    expected = await _load_binding_digest(db, intent)
    if not expected:
        raise runtime.CampaignRuntimeConflict(
            REASON_BINDING_DRIFT, ("binding_digest",)
        )
    try:
        current = await _current_binding_digest(db, record)
    except ValidationException as exc:
        raise runtime.CampaignRuntimeConflict(
            REASON_BINDING_DRIFT, ("workflow_definition_id",)
        ) from exc
    if current != expected:
        raise runtime.CampaignRuntimeConflict(
            REASON_BINDING_DRIFT, ("binding_digest",)
        )
    return expected


# ---------------------------------------------------------------------------
# 未提交绑定标记：flush 后 commit/rollback 前禁止派发
# ---------------------------------------------------------------------------


def _ensure_binding_listener(db: AsyncSession) -> None:
    if db.info.get(_PENDING_BINDING_LISTENER_KEY):
        return
    session = db.sync_session

    def _clear(sync_session: Any, _transaction: Any = None) -> None:
        pending = set(sync_session.info.get(_PENDING_BINDINGS_INFO_KEY) or ())
        for intent_id in pending:
            _PENDING_BINDING_INTENTS.discard(intent_id)
        sync_session.info[_PENDING_BINDINGS_INFO_KEY] = set()

    # 事务结束（commit / rollback / close）即视为绑定已落库或已回滚。
    sa_event.listen(session, "after_transaction_end", _clear)
    db.info[_PENDING_BINDING_LISTENER_KEY] = True
    db.info.setdefault(_PENDING_BINDINGS_INFO_KEY, set())


def _mark_binding_pending(db: AsyncSession, intent_id: str) -> None:
    _ensure_binding_listener(db)
    pending = set(db.info.get(_PENDING_BINDINGS_INFO_KEY) or ())
    pending.add(str(intent_id))
    db.info[_PENDING_BINDINGS_INFO_KEY] = pending
    _PENDING_BINDING_INTENTS.add(str(intent_id))


def _binding_is_pending(db: AsyncSession, intent_id: str) -> bool:
    pending = db.info.get(_PENDING_BINDINGS_INFO_KEY) or set()
    return str(intent_id) in pending or str(intent_id) in _PENDING_BINDING_INTENTS


# ---------------------------------------------------------------------------
# T1 接单：一次授权按业务键只预留一笔
# ---------------------------------------------------------------------------


def _command_field(command: Any, name: str) -> Any:
    if command is None:
        return None
    if isinstance(command, Mapping):
        return command.get(name)
    return getattr(command, name, None)


async def accept_command(
    db: AsyncSession,
    *,
    command: Any = None,
    campaign_id: str | None = None,
    grant_id: str | None = None,
    business_key: str | None = None,
    plan_digest: str | None = None,
    step_key: str | None = None,
    units: int | None = None,
    resource: str = runtime.RESOURCE_COMPUTE_UNITS,
    correlation_id: str | None = None,
    branch_id: str | None = None,
    attempt: int = 1,
) -> runtime.ReserveIntentResult:
    """T1 接单：复用 ``reserve_intent`` 按业务键幂等预留预算。"""
    values = {
        "campaign_id": campaign_id if campaign_id is not None else _command_field(command, "campaign_id"),
        "grant_id": grant_id if grant_id is not None else _command_field(command, "grant_id"),
        "business_key": business_key if business_key is not None else _command_field(command, "business_key"),
        "plan_digest": plan_digest if plan_digest is not None else _command_field(command, "plan_digest"),
        "step_key": step_key if step_key is not None else _command_field(command, "step_key"),
        "units": units if units is not None else _command_field(command, "units"),
    }
    resource_value = _command_field(command, "resource")
    if resource == runtime.RESOURCE_COMPUTE_UNITS and resource_value:
        resource = str(resource_value)
    correlation_value = (
        correlation_id
        if correlation_id is not None
        else _command_field(command, "correlation_id")
    )
    branch_value = (
        branch_id
        if branch_id is not None
        else _command_field(command, "branch_id")
    )
    attempt_value = _command_field(command, "attempt")

    for field_name in ("campaign_id", "grant_id", "business_key", "plan_digest", "step_key"):
        if values[field_name] is None:
            raise ValueError(f"accept_command missing required field: {field_name}")

    return await runtime.reserve_intent(
        db,
        campaign_id=str(values["campaign_id"]),
        grant_id=str(values["grant_id"]),
        business_key=str(values["business_key"]),
        plan_digest=str(values["plan_digest"]),
        step_key=str(values["step_key"]),
        units=values["units"],
        resource=str(resource),
        correlation_id=str(correlation_value) if correlation_value is not None else None,
        branch_id=str(branch_value) if branch_value is not None else None,
        attempt=int(attempt_value) if attempt_value is not None else int(attempt),
    )


# ---------------------------------------------------------------------------
# T2 绑定：只 flush，不 commit，不派发
# ---------------------------------------------------------------------------


async def bind_intent(
    db: AsyncSession,
    *,
    intent_id: str,
    current_user: User,
    workflow_definition_id: str,
    data: WorkflowRunCreate,
    correlation_id: str | None = None,
) -> IntentBinding:
    """T2 绑定：锁定意图并复用既有映射，写入唯一 WorkflowRun 与关联。

    事务内只允许 flush；任何失败整体回滚，不留半成品 WorkflowRun 或绑定。
    """
    try:
        intent_preview = await _load_intent(db, intent_id)
        if intent_preview is None:
            raise HTTPException(status_code=404, detail="执行意图不存在")
        campaign_id = str(intent_preview.campaign_id)

        # 固定锁顺序：先锁 Campaign，再锁 ExecutionIntent。
        campaign = await _lock_campaign(db, campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="Campaign 不存在")
        # 无论新绑定还是已绑定重放，都先按当前用户复验项目写权限，
        # 防止 viewer 新绑定或成员被降权/移除后用旧键拿到缓存绑定。
        await require_project_role(
            db,
            project_id=str(campaign.project_id),
            user=current_user,
            allowed_roles=WRITE_ROLES,
        )
        # 固定锁序：Campaign → CampaignGrant → ExecutionIntent → WorkflowDefinition。
        # Grant 可能不存在（后续按原语义报 GRANT_NOT_FOUND），存在时先加锁以与
        # 撤权/派发准入保持一致的行锁顺序。
        grant = None
        if intent_preview.grant_id:
            grant = await _lock_grant(
                db,
                grant_id=str(intent_preview.grant_id),
                campaign_id=campaign_id,
            )
        intent = await _lock_intent(db, intent_id)
        if intent is None or str(intent.campaign_id) != campaign_id:
            raise HTTPException(status_code=404, detail="执行意图不存在")

        if intent.workflow_run_id:
            existing_run = await _load_run(db, str(intent.workflow_run_id))
            if existing_run is None:
                raise runtime.CampaignRuntimeConflict(
                    REASON_INTENT_NOT_BOUND, ("workflow_run_id",)
                )
            digest = await _verify_binding_integrity(
                db, campaign, intent, existing_run
            )
            return _binding_from_intent(
                intent,
                existing_run,
                campaign_id=campaign_id,
                replayed=True,
                binding_digest=digest,
            )

        if str(campaign.status) in CAMPAIGN_PAUSED_STATUSES:
            raise runtime.CampaignRuntimeConflict(
                REASON_CAMPAIGN_PAUSED, ("status",)
            )
        if str(intent.state) != INTENT_RESERVED:
            raise runtime.CampaignRuntimeConflict(
                REASON_INTENT_STATE, ("state",)
            )
        if str(intent.cancel_state or "") == CANCEL_REQUESTED:
            raise runtime.CampaignRuntimeConflict(
                REASON_INTENT_CANCELLED, ("cancel_state",)
            )

        if grant is None or str(grant.id) != str(intent.grant_id):
            raise runtime.CampaignRuntimeConflict(
                runtime.REASON_GRANT_NOT_FOUND, ("grant_id",)
            )
        if grant.revoked_at is not None:
            raise runtime.CampaignRuntimeConflict(
                runtime.REASON_GRANT_REVOKED, ("grant_id",)
            )
        if _is_expired(grant.expires_at):
            raise runtime.CampaignRuntimeConflict(
                REASON_GRANT_EXPIRED, ("grant_id",)
            )

        current_digest = await _current_plan_digest(db, campaign)
        if current_digest is None:
            raise runtime.CampaignRuntimeConflict(
                runtime.REASON_STALE_REVISION, ("expected_revision",)
            )
        if str(intent.plan_digest) != current_digest:
            raise runtime.CampaignRuntimeConflict(
                runtime.REASON_PLAN_DRIFT, ("plan_digest",)
            )

        # 在摘要计算、物化与提交边界之间锁定定义行，防止并发更新绕过校验。
        definition = await _lock_definition_record(db, str(workflow_definition_id))
        if definition is None:
            raise NotFoundException("Workflow definition not found")
        if str(definition.project_id or "") != str(campaign.project_id):
            raise runtime.CampaignRuntimeConflict(
                REASON_PROJECT_MISMATCH, ("workflow_definition_id",)
            )
        if str(definition.status) not in ALLOWED_DEFINITION_STATUSES:
            raise runtime.CampaignRuntimeConflict(
                REASON_DEFINITION_STATUS, ("status",)
            )
        await _validate_definition_tool_pins(db, _definition_payload(definition))

        run = await prepare_workflow_run(
            db,
            current_user=current_user,
            workflow_definition_id=workflow_definition_id,
            data=data,
        )
        if str(run.project_id or "") != str(campaign.project_id):
            raise runtime.CampaignRuntimeConflict(
                REASON_PROJECT_MISMATCH, ("project_id",)
            )
        await _validate_materialized_tool_nodes(db, run.definition or {})
        binding_digest = _compute_binding_digest(
            workflow_definition_id=str(run.workflow_definition_id),
            project_id=run.project_id,
            materialized_definition=run.definition or {},
        )

        intent.workflow_run_id = str(run.id)
        intent.state = INTENT_BOUND
        await runtime.append_campaign_event(
            db,
            campaign,
            event_type=EVENT_WORKFLOW_BOUND,
            revision=int(campaign.current_revision),
            data={
                "intent_id": str(intent.id),
                "workflow_run_id": str(run.id),
                "workflow_definition_id": str(run.workflow_definition_id),
                "plan_digest": str(intent.plan_digest),
                "binding_digest": binding_digest,
                "step_key": str(intent.step_key),
                "attempt": int(intent.attempt or 1),
                "business_key": str(intent.business_key),
            },
            correlation_id=correlation_id,
        )
        await db.flush()
        _mark_binding_pending(db, str(intent.id))
        return _binding_from_intent(
            intent,
            run,
            campaign_id=campaign_id,
            replayed=False,
            binding_digest=binding_digest,
        )
    except BaseException:
        await db.rollback()
        raise


# ---------------------------------------------------------------------------
# T3 派发：提交之后复用就绪节点派发
# ---------------------------------------------------------------------------


def _dispatch_blocked(intent: ExecutionIntent, campaign: Campaign) -> bool:
    if str(intent.cancel_state or "") == CANCEL_REQUESTED:
        return True
    if str(intent.state) in {
        INTENT_TERMINAL,
        INTENT_SETTLED,
        INTENT_VOID,
        INTENT_SUBMITTED,
    }:
        return True
    return str(campaign.status) in CAMPAIGN_NO_DISPATCH_STATUSES


async def research_dispatch_admission(
    db: AsyncSession,
    *,
    intent_id: str | None = None,
    run_id: str | None = None,
    run: WorkflowRun | None = None,
    lock: bool = True,
) -> DispatchAdmission | None:
    """研究关联运行共享持久准入：锁行读取最新状态后判定是否允许新派发。

    * 以 ``run_id`` 查询且该运行不是研究关联运行（无 ExecutionIntent）时返回
      ``None``，旧快捷工作流不受影响；
    * 允许新派发的条件：绑定已提交、意图状态为 ``bound``/``submitted``、未请求
      取消、Campaign 非暂停/blocked/终态、授权未撤销未过期、工作流运行存在且
      当前定义/工具版本与绑定摘要一致；
    * 不通过时返回 ``allowed=False`` 及机器可读 ``reason``，由调用方决定静默
      不调度（dispatch/sync/retry 均不新建执行尝试）还是上抛冲突。
    """
    if intent_id is None and run_id is None:
        raise ValueError("research_dispatch_admission requires intent_id or run_id")

    if intent_id is not None:
        intent_preview = await _load_intent(db, str(intent_id))
        if intent_preview is None:
            raise HTTPException(status_code=404, detail="执行意图不存在")
    else:
        intent_preview = (
            await db.execute(
                select(ExecutionIntent)
                .where(ExecutionIntent.workflow_run_id == str(run_id))
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if intent_preview is None:
            return None

    campaign_id = str(intent_preview.campaign_id)
    grant_id = str(intent_preview.grant_id)
    # 固定锁顺序：先锁 Campaign，再锁 CampaignGrant，最后锁 ExecutionIntent，
    # 与 cancel / revoke / pause 路径保持同一行锁边界。
    if lock:
        campaign = await _lock_campaign(db, campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="Campaign 不存在")
        grant = await _lock_grant(
            db, grant_id=grant_id, campaign_id=campaign_id
        )
        intent = await _lock_intent(db, str(intent_preview.id))
    else:
        campaign = (
            await db.execute(
                select(Campaign)
                .where(Campaign.id == campaign_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        intent = await _load_intent(db, str(intent_preview.id))
        grant = (
            await db.execute(
                select(CampaignGrant)
                .where(
                    CampaignGrant.id == grant_id,
                    CampaignGrant.campaign_id == campaign_id,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    if intent is None or str(intent.campaign_id) != campaign_id:
        raise HTTPException(status_code=404, detail="执行意图不存在")

    target_run = run
    if target_run is None and intent.workflow_run_id:
        target_run = await _load_run(db, str(intent.workflow_run_id))

    def _denied(reason: str, fields: tuple[str, ...] = ()) -> DispatchAdmission:
        return DispatchAdmission(
            allowed=False,
            reason=reason,
            fields=tuple(fields),
            intent=intent,
            campaign=campaign,
            run=target_run,
        )

    if _binding_is_pending(db, str(intent.id)):
        return _denied(REASON_BINDING_UNCOMMITTED, ("workflow_run_id",))
    if str(intent.cancel_state or "") == CANCEL_REQUESTED:
        return _denied(REASON_INTENT_CANCELLED, ("cancel_state",))
    if str(intent.state) not in {INTENT_BOUND, INTENT_SUBMITTED}:
        return _denied(REASON_INTENT_STATE, ("state",))
    if str(campaign.status) in CAMPAIGN_PAUSED_STATUSES:
        return _denied(REASON_CAMPAIGN_PAUSED, ("status",))
    if str(campaign.status) in CAMPAIGN_NO_DISPATCH_STATUSES:
        return _denied(REASON_CAMPAIGN_NOT_DISPATCHABLE, ("status",))
    if not intent.workflow_run_id:
        return _denied(REASON_INTENT_NOT_BOUND, ("workflow_run_id",))
    if target_run is None or str(target_run.id) != str(intent.workflow_run_id):
        return _denied(REASON_INTENT_NOT_BOUND, ("workflow_run_id",))
    if (
        target_run.project_id
        and campaign.project_id
        and str(target_run.project_id) != str(campaign.project_id)
    ):
        return _denied(REASON_PROJECT_MISMATCH, ("project_id",))
    if str(target_run.status or "") == "canceled":
        return _denied(REASON_WORKFLOW_RUN_CANCELED, ("status",))

    if grant is None:
        return _denied(runtime.REASON_GRANT_NOT_FOUND, ("grant_id",))
    if grant.revoked_at is not None:
        return _denied(runtime.REASON_GRANT_REVOKED, ("grant_id",))
    if _is_expired(grant.expires_at):
        return _denied(REASON_GRANT_EXPIRED, ("grant_id",))

    current_plan_digest = await _current_plan_digest(db, campaign)
    if current_plan_digest is None:
        return _denied(runtime.REASON_STALE_REVISION, ("expected_revision",))
    if str(intent.plan_digest) != current_plan_digest:
        return _denied(runtime.REASON_PLAN_DRIFT, ("plan_digest",))

    try:
        digest = await _verify_binding_integrity(
            db, campaign, intent, target_run, lock_definition=lock
        )
    except runtime.CampaignRuntimeConflict as exc:
        return _denied(exc.reason, tuple(exc.fields))

    return DispatchAdmission(
        allowed=True,
        intent=intent,
        campaign=campaign,
        run=target_run,
        binding_digest=digest,
    )


class ResearchDispatchDenied(Exception):
    """研究 run 在节点派发边界的持久准入失败（禁止创建该节点任务）。"""

    def __init__(self, reason: str | None = None, fields: tuple[str, ...] = ()):
        super().__init__(reason or "research dispatch denied")
        self.reason = reason
        self.fields = tuple(fields)


class ResearchDispatchGuard:
    """包装 ``schedule_task_fn``：每次建任务前在同一事务持锁复验完整准入。

    ``schedule_task_fn`` 内部会提交任务；准入在调用它之前完成，因此 Campaign /
    Grant / ExecutionIntent 行锁一直持有到「任务插入 + 提交」这一原子边界，
    与 cancel / revoke / pause 的 Campaign 行锁互斥，消除检查与落库之间的竞态。
    """

    def __init__(
        self,
        db: AsyncSession,
        *,
        intent_id: str,
        run: WorkflowRun,
        schedule_task_fn,
    ) -> None:
        self.db = db
        self.intent_id = intent_id
        self.run = run
        self.schedule_task_fn = schedule_task_fn
        self.scheduled_calls = 0
        self.last_denial: str | None = None

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        admission = await research_dispatch_admission(
            self.db,
            intent_id=self.intent_id,
            run=self.run,
            lock=True,
        )
        if admission is None:
            self.last_denial = REASON_INTENT_NOT_BOUND
            raise ResearchDispatchDenied(REASON_INTENT_NOT_BOUND, ("workflow_run_id",))
        if not admission.allowed:
            self.last_denial = admission.reason
            raise ResearchDispatchDenied(admission.reason, admission.fields)
        task = await self.schedule_task_fn(*args, **kwargs)
        self.scheduled_calls += 1
        return task


async def build_research_dispatch_guard(
    db: AsyncSession | None,
    *,
    run: WorkflowRun,
    schedule_task_fn,
) -> ResearchDispatchGuard | None:
    """返回研究关联 run 的派发准入包装；旧快捷 run（无 ExecutionIntent）返回 None。"""
    if db is None or run is None or not hasattr(db, "execute"):
        return None
    run_id = getattr(run, "id", None)
    if not run_id:
        return None
    intent_id = (
        await db.execute(
            select(ExecutionIntent.id)
            .where(ExecutionIntent.workflow_run_id == str(run_id))
            .limit(1)
        )
    ).scalars().first()
    if intent_id is None:
        return None
    return ResearchDispatchGuard(
        db,
        intent_id=str(intent_id),
        run=run,
        schedule_task_fn=schedule_task_fn,
    )


async def dispatch_after_commit(
    db: AsyncSession,
    *,
    intent_id: str,
    current_user: User,
    schedule_task_fn,
) -> WorkflowRun:
    """T3 派发：仅在调用方提交绑定之后调用；重复调用不重复调度。

    调度前通过 :func:`research_dispatch_admission` 加锁读取最新持久状态：
    未提交绑定、取消请求、暂停/终态 Campaign、授权撤销/过期、状态非已提交
    绑定或定义/工具版本漂移时一律不创建新执行尝试。
    """
    admission = await research_dispatch_admission(
        db, intent_id=intent_id, lock=True
    )
    if admission is None or admission.intent is None:
        raise HTTPException(status_code=404, detail="执行意图不存在")
    intent = admission.intent
    run = admission.run
    if not intent.workflow_run_id:
        raise runtime.CampaignRuntimeConflict(
            REASON_INTENT_NOT_BOUND, ("workflow_run_id",)
        )
    if run is None:
        run = await _load_run(db, str(intent.workflow_run_id))
        if run is None:
            raise HTTPException(status_code=404, detail="工作流运行不存在")

    # 取消/已提交/终态幂等返回当前运行，不调度。
    if str(intent.cancel_state or "") == CANCEL_REQUESTED:
        return run
    if str(intent.state) in {
        INTENT_SUBMITTED,
        INTENT_SETTLED,
        INTENT_TERMINAL,
        INTENT_VOID,
    }:
        return run
    if not admission.allowed:
        # 未提交绑定、非 bound 状态、暂停/撤权/过期/漂移：拒绝调度。
        return run

    scheduled_count = await start_ready_workflow_nodes(
        db,
        current_user=current_user,
        run=run,
        schedule_task_fn=schedule_task_fn,
    )

    # 调度器内部会 commit 并刷新 run；重新加锁并执行**完整准入**复核。
    # 取消/撤权/暂停/漂移任一出现都不得标记 submitted 或写 dispatched 事件；
    # 期间已创建的任务按在途语义保留，不再继续新派发。
    post_admission = await research_dispatch_admission(
        db, intent_id=intent_id, run=run, lock=True
    )
    if post_admission is None or post_admission.intent is None:
        raise HTTPException(status_code=404, detail="执行意图不存在")
    intent_locked = post_admission.intent
    if str(intent_locked.state) in {
        INTENT_SUBMITTED,
        INTENT_SETTLED,
        INTENT_TERMINAL,
        INTENT_VOID,
    }:
        refreshed = await _load_run(db, str(run.id))
        return refreshed or run
    if str(intent_locked.cancel_state or "") == CANCEL_REQUESTED:
        refreshed = await _load_run(db, str(run.id))
        return refreshed or run
    if not post_admission.allowed or post_admission.campaign is None:
        refreshed = await _load_run(db, str(run.id))
        return refreshed or run
    campaign_locked = post_admission.campaign

    intent_locked.state = INTENT_SUBMITTED
    await runtime.append_campaign_event(
        db,
        campaign_locked,
        event_type=EVENT_WORKFLOW_DISPATCHED,
        revision=int(campaign_locked.current_revision),
        data={
            "intent_id": str(intent_locked.id),
            "workflow_run_id": str(run.id),
            "workflow_definition_id": str(run.workflow_definition_id),
            "binding_digest": post_admission.binding_digest,
            "scheduled_count": int(scheduled_count),
        },
    )
    await db.flush()
    await db.commit()
    refreshed = await _load_run(db, str(run.id))
    return refreshed or run


# ---------------------------------------------------------------------------
# T4 收口：按实际尝试唯一结算一次预算
# ---------------------------------------------------------------------------


def _lookup_result(result: Any, names: tuple[str, ...]) -> Any:
    if result is None:
        return None
    if isinstance(result, Mapping):
        for name in names:
            if name in result and result[name] is not None:
                return result[name]
        return None
    if isinstance(result, str):
        return result if ("state" in names or "status" in names) else None
    for name in names:
        if hasattr(result, name):
            value = getattr(result, name)
            if value is not None:
                return value
    return None


def _classify_result_state(result: Any) -> str:
    raw_state = _lookup_result(result, ("state", "status"))
    state = str(raw_state).strip().lower() if raw_state is not None else ""
    if state in _RESULT_SUCCESS_STATES:
        return "success"
    if state in _RESULT_FAILURE_STATES:
        return "failure"
    return "unknown"


def _validated_units(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise runtime.CampaignRuntimeConflict(
            runtime.REASON_BUDGET_CONFLICT, ("units",)
        )
    return int(value)


async def _find_account_for_intent(
    db: AsyncSession,
    intent: ExecutionIntent,
    *,
    lock: bool = False,
) -> BudgetAccount | None:
    statement = (
        select(BudgetAccount)
        .where(
            BudgetAccount.grant_id == str(intent.grant_id),
            BudgetAccount.resource == str(intent.resource),
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        statement = statement.with_for_update()
    return (await db.execute(statement)).scalar_one_or_none()


async def _find_budget_entry(
    db: AsyncSession,
    *,
    intent_id: str,
    resource: str,
    kind: str,
) -> BudgetEntry | None:
    return (
        await db.execute(
            select(BudgetEntry)
            .where(
                BudgetEntry.intent_id == str(intent_id),
                BudgetEntry.resource == str(resource),
                BudgetEntry.kind == str(kind),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def settle_intent(
    db: AsyncSession,
    *,
    intent_id: str,
    result: Any = None,
    actual_units: int | None = None,
    actor_id: str | None = None,
    correlation_id: str | None = None,
) -> SettlementResult:
    """T4 收口：按实际尝试结算一次预算。

    * 后端结果未知/仍在途：不改预算流水与账户，保留预留并标记 ``reconciling``；
    * 终态：``settle`` 流水与（若实际消耗小于预留）``release`` 差额各唯一一条，
      重复调用不重复扣费；超过预留的实际消耗用 ``adjust`` 补记。
    """
    preview = await _load_intent(db, intent_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="执行意图不存在")
    campaign = await _lock_campaign(db, str(preview.campaign_id))
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    intent = await _lock_intent(db, intent_id)
    if intent is None:
        raise HTTPException(status_code=404, detail="执行意图不存在")

    if str(intent.state) == INTENT_VOID:
        return SettlementResult(
            intent_id=str(intent.id), state=INTENT_VOID, replayed=False
        )

    existing_settle = await _find_budget_entry(
        db,
        intent_id=str(intent.id),
        resource=str(intent.resource),
        kind=runtime.ENTRY_KIND_SETTLE,
    )
    if str(intent.state) == INTENT_SETTLED or existing_settle is not None:
        account = await _find_account_for_intent(db, intent)
        existing_release = await _find_budget_entry(
            db,
            intent_id=str(intent.id),
            resource=str(intent.resource),
            kind=runtime.ENTRY_KIND_RELEASE,
        )
        existing_adjust = await _find_budget_entry(
            db,
            intent_id=str(intent.id),
            resource=str(intent.resource),
            kind=runtime.ENTRY_KIND_ADJUST,
        )
        return SettlementResult(
            intent_id=str(intent.id),
            state=INTENT_SETTLED,
            replayed=True,
            settled_units=int(existing_settle.units or 0) if existing_settle else 0,
            released_units=int(existing_release.units or 0) if existing_release else 0,
            adjusted_units=int(existing_adjust.units or 0) if existing_adjust else 0,
            account=account,
        )

    outcome = _classify_result_state(result)
    raw_state = _lookup_result(result, ("state", "status"))
    raw_actual = (
        actual_units
        if actual_units is not None
        else _lookup_result(result, ("actual_units", "units", "spent", "cost"))
    )
    # success 但没有任何计量字段：实际费用未知，不得拿预留额当实际结算，
    # 也不得释放预留；按费用未知处理（保留预留并标记 reconciling）。
    metering_missing = outcome == "success" and raw_actual is None
    if outcome == "unknown" or metering_missing:
        if str(intent.state) == INTENT_RECONCILING:
            return SettlementResult(
                intent_id=str(intent.id),
                state=INTENT_RECONCILING,
                replayed=True,
                account=await _find_account_for_intent(db, intent),
            )
        intent.state = INTENT_RECONCILING
        event_data: dict[str, Any] = {
            "intent_id": str(intent.id),
            "result_state": str(raw_state) if raw_state is not None else None,
            "actor_id": actor_id,
        }
        if metering_missing:
            event_data["reason"] = "METERING_MISSING"
        await runtime.append_campaign_event(
            db,
            campaign,
            event_type=EVENT_INTENT_RECONCILING,
            revision=int(campaign.current_revision),
            data=event_data,
            correlation_id=correlation_id,
        )
        await db.flush()
        await db.commit()
        return SettlementResult(
            intent_id=str(intent.id),
            state=INTENT_RECONCILING,
            replayed=False,
            account=await _find_account_for_intent(db, intent),
        )

    reserve_entry = await _find_budget_entry(
        db,
        intent_id=str(intent.id),
        resource=str(intent.resource),
        kind=runtime.ENTRY_KIND_RESERVE,
    )
    account = await _find_account_for_intent(db, intent, lock=True)
    if account is None:
        raise runtime.CampaignRuntimeConflict(
            runtime.REASON_BUDGET_ACCOUNT_NOT_FOUND, ("resource",)
        )

    if raw_actual is not None:
        actual = _validated_units(raw_actual)
    else:
        actual = 0

    reserved_units = int(reserve_entry.units or 0) if reserve_entry is not None else 0
    settled_units = min(actual, reserved_units)
    released_units = reserved_units - settled_units
    adjusted_units = max(actual - reserved_units, 0)
    try:
        # 即使没有 reserve 流水，也必须落 settle/adjust 流水并把真实费用计入
        # 账户 spent；settle 为 0 用于标记「已结算」供幂等重放识别。
        db.add(
            BudgetEntry(
                account_id=str(account.id),
                intent_id=str(intent.id),
                resource=str(intent.resource),
                kind=runtime.ENTRY_KIND_SETTLE,
                units=int(settled_units),
                source_event=correlation_id,
            )
        )
        if released_units > 0:
            db.add(
                BudgetEntry(
                    account_id=str(account.id),
                    intent_id=str(intent.id),
                    resource=str(intent.resource),
                    kind=runtime.ENTRY_KIND_RELEASE,
                    units=int(released_units),
                    source_event=correlation_id,
                )
            )
        if adjusted_units > 0:
            db.add(
                BudgetEntry(
                    account_id=str(account.id),
                    intent_id=str(intent.id),
                    resource=str(intent.resource),
                    kind=runtime.ENTRY_KIND_ADJUST,
                    units=int(adjusted_units),
                    source_event=correlation_id,
                )
            )
        if reserve_entry is not None:
            account.reserved = max(
                0,
                int(account.reserved or 0) - settled_units - released_units,
            )
        account.spent = int(account.spent or 0) + settled_units + adjusted_units

        intent.state = INTENT_SETTLED
        await runtime.append_campaign_event(
            db,
            campaign,
            event_type=EVENT_INTENT_SETTLED,
            revision=int(campaign.current_revision),
            data={
                "intent_id": str(intent.id),
                "result_state": outcome,
                "actual_units": int(actual),
                "settled_units": int(settled_units),
                "released_units": int(released_units),
                "adjusted_units": int(adjusted_units),
                "resource": str(intent.resource),
                "actor_id": actor_id,
            },
            correlation_id=correlation_id,
        )
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_violation_error(exc):
            existing = await _load_intent(db, intent_id)
            existing_settle = await _find_budget_entry(
                db,
                intent_id=str(intent_id),
                resource=str(existing.resource) if existing is not None else str(intent.resource),
                kind=runtime.ENTRY_KIND_SETTLE,
            )
            return SettlementResult(
                intent_id=str(intent_id),
                state=INTENT_SETTLED,
                replayed=True,
                settled_units=int(existing_settle.units or 0) if existing_settle else 0,
            )
        raise
    except BaseException:
        await db.rollback()
        raise

    return SettlementResult(
        intent_id=str(intent.id),
        state=INTENT_SETTLED,
        replayed=False,
        settled_units=int(settled_units),
        released_units=int(released_units),
        adjusted_units=int(adjusted_units),
        account=account,
    )


# ---------------------------------------------------------------------------
# 取消请求：保留预算预留，阻止后续新派发
# ---------------------------------------------------------------------------


async def mark_research_run_cancel_requested(
    db: AsyncSession,
    *,
    run_id: str,
    reason: str,
    actor_id: str | None = None,
    correlation_id: str | None = None,
) -> bool:
    """工作流运行取消入口联动研究执行意图：锁 Campaign/Intent 后写请求取消。

    返回 ``False`` 表示该运行不是研究关联运行（无按 ``workflow_run_id`` 关联的
    ExecutionIntent），旧快捷工作流保持原行为。研究关联运行时：
    * 固定锁序先锁 Campaign 再锁 ExecutionIntent，与派发准入/取消接口一致；
    * 已请求取消或意图已终态（terminal/settled/void）幂等返回，不重复写事件/状态；
    * 只 flush 不 commit，由调用方与运行取消状态同事务提交。
    """
    preview = (
        await db.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.workflow_run_id == str(run_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if preview is None:
        return False
    campaign_id = str(preview.campaign_id)
    campaign = await _lock_campaign(db, campaign_id)
    if campaign is None:
        return False
    intent = await _lock_intent(db, str(preview.id))
    if intent is None or str(intent.campaign_id) != campaign_id:
        return False
    cancel_state = str(intent.cancel_state or "")
    if cancel_state in {CANCEL_REQUESTED, "canceled", "cancelled"}:
        return True
    if str(intent.state or "") in {INTENT_TERMINAL, INTENT_SETTLED, INTENT_VOID}:
        return True
    intent.cancel_state = CANCEL_REQUESTED
    await runtime.append_campaign_event(
        db,
        campaign,
        event_type=EVENT_JOB_CANCEL_REQUESTED,
        revision=int(campaign.current_revision),
        data={
            "job_ref": str(run_id),
            "intent_id": str(intent.id),
            "workflow_run_id": str(intent.workflow_run_id),
            "reason": reason,
            "actor_id": actor_id,
            "state": CANCEL_REQUESTED,
        },
        correlation_id=correlation_id,
    )
    await db.flush()
    return True


async def request_job_cancel(
    db: AsyncSession,
    *,
    campaign_id: str,
    job_ref: str,
    expected_revision: int,
    reason: str,
    actor_id: str | None = None,
    correlation_id: str | None = None,
) -> CancelJobResult:
    """请求取消公开作业引用对应的执行意图；保留预算预留，幂等不重复事件。"""
    campaign = await _lock_campaign(db, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    if int(expected_revision) != int(campaign.current_revision):
        raise HTTPException(
            status_code=409,
            detail={
                "reason": runtime.REASON_STALE_REVISION,
                "fields": ["expected_revision"],
            },
        )

    intent = (
        await db.execute(
            select(ExecutionIntent)
            .where(
                ExecutionIntent.campaign_id == str(campaign.id),
                or_(
                    ExecutionIntent.workflow_run_id == str(job_ref),
                    ExecutionIntent.id == str(job_ref),
                    ExecutionIntent.backend_ref == str(job_ref),
                ),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if intent is None:
        raise HTTPException(status_code=404, detail="作业不存在")

    if str(intent.cancel_state or "") == CANCEL_REQUESTED:
        return CancelJobResult(job_id=str(job_ref), state=CANCEL_REQUESTED)
    if str(intent.state) in {INTENT_TERMINAL, INTENT_SETTLED, INTENT_VOID}:
        state = str(intent.cancel_state or intent.state)
        return CancelJobResult(job_id=str(job_ref), state=state)

    intent.cancel_state = CANCEL_REQUESTED
    await runtime.append_campaign_event(
        db,
        campaign,
        event_type=EVENT_JOB_CANCEL_REQUESTED,
        revision=int(campaign.current_revision),
        data={
            "job_ref": str(job_ref),
            "intent_id": str(intent.id),
            "workflow_run_id": intent.workflow_run_id,
            "reason": reason,
            "actor_id": actor_id,
            "state": CANCEL_REQUESTED,
        },
        correlation_id=correlation_id,
    )
    await db.flush()
    # 不在此处 commit：与路由层幂等快照（complete_request）同事务原子落库；
    # 直接服务调用由调用方 commit 或 get_db 收尾提交。
    return CancelJobResult(job_id=str(job_ref), state=CANCEL_REQUESTED)


class ExecutionBridge:
    """执行桥接端口（T1–T4），委托给模块级实现。"""

    async def accept_command(self, *, db: AsyncSession, command: Any = None, **kwargs: Any):
        """T1 接单：同事务写入预留与意图；同业务键重放不二次预留。"""
        return await accept_command(db, command=command, **kwargs)

    async def bind_intent(
        self,
        *,
        db: AsyncSession,
        intent_id: str,
        current_user: User,
        workflow_definition_id: str,
        data: WorkflowRunCreate,
        correlation_id: str | None = None,
    ) -> IntentBinding:
        """T2 绑定：只创建运行记录并绑定意图，内部只能 flush。"""
        return await bind_intent(
            db,
            intent_id=intent_id,
            current_user=current_user,
            workflow_definition_id=workflow_definition_id,
            data=data,
            correlation_id=correlation_id,
        )

    async def dispatch_after_commit(
        self,
        *,
        db: AsyncSession,
        intent_id: str,
        current_user: User,
        schedule_task_fn,
    ) -> WorkflowRun:
        """T3 派发：仅在调用方事务提交之后调用。"""
        return await dispatch_after_commit(
            db,
            intent_id=intent_id,
            current_user=current_user,
            schedule_task_fn=schedule_task_fn,
        )

    async def settle_intent(
        self,
        *,
        db: AsyncSession,
        intent_id: str,
        result: Any = None,
        **kwargs: Any,
    ) -> SettlementResult:
        """T4 收口：按实际尝试结算预算一次。"""
        return await settle_intent(
            db, intent_id=intent_id, result=result, **kwargs
        )


__all__ = [
    "ALLOWED_DEFINITION_STATUSES",
    "CANCEL_REQUESTED",
    "CAMPAIGN_NO_DISPATCH_STATUSES",
    "CAMPAIGN_PAUSED_STATUSES",
    "CancelJobResult",
    "DispatchAdmission",
    "EVENT_INTENT_RECONCILING",
    "EVENT_INTENT_SETTLED",
    "EVENT_JOB_CANCEL_REQUESTED",
    "EVENT_WORKFLOW_BOUND",
    "EVENT_WORKFLOW_DISPATCHED",
    "ExecutionBridge",
    "INTENT_BOUND",
    "INTENT_RECONCILING",
    "INTENT_RESERVED",
    "INTENT_SETTLED",
    "INTENT_SUBMITTED",
    "INTENT_TERMINAL",
    "INTENT_VOID",
    "IntentBinding",
    "REASON_BINDING_DRIFT",
    "REASON_BINDING_UNCOMMITTED",
    "REASON_CAMPAIGN_NOT_DISPATCHABLE",
    "REASON_CAMPAIGN_PAUSED",
    "REASON_DEFINITION_STATUS",
    "REASON_GRANT_EXPIRED",
    "REASON_INTENT_CANCELLED",
    "REASON_INTENT_NOT_BOUND",
    "REASON_INTENT_STATE",
    "REASON_PROJECT_MISMATCH",
    "REASON_TOOL_VERSION_DRIFT",
    "REASON_WORKFLOW_RUN_CANCELED",
    "ResearchDispatchDenied",
    "ResearchDispatchGuard",
    "SettlementResult",
    "WRITE_ROLES",
    "accept_command",
    "bind_intent",
    "build_research_dispatch_guard",
    "dispatch_after_commit",
    "mark_research_run_cancel_requested",
    "request_job_cancel",
    "research_dispatch_admission",
    "settle_intent",
]
