"""DEV07 工作流建单与派发测试。

覆盖：
- ``prepare_workflow_run`` 只 flush 不调度/不提交；旧 ``create_workflow_run`` 仍调度；
- 一次授权只走工作流：同一业务键重放只预留一次，绑定重放只生成一个 WorkflowRun，
  提交后派发重放只调度一次；
- 绑定失败（无效定义/缺输入/项目不匹配/计划漂移）整体回滚无残留；
- 取消请求：幂等头必填、同键重放/异文、写权限与撤权后复验、STALE_REVISION、
  跨 Campaign 404、保留预算预留、阻止后续派发、重复取消不重复事件；
- ``settle_intent`` 幂等结算一次，未知状态保留预留并标记 reconciling；
- ``accept_command`` 复用 ``reserve_intent`` 同键只预留一笔。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.services.campaigns.bridge as bridge
import app.services.workflow_map_scheduler as map_scheduler_module
import app.services.workflow_runs as workflow_runs_module
from app.auth.dependencies import get_current_user
from app.common.exceptions import ValidationException
from app.config import settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models import files as _files_models  # noqa: F401
from app.models import statistics as _statistics_models  # noqa: F401
from app.models import tasks as _task_models  # noqa: F401
from app.models import tools as _tools_models  # noqa: F401
from app.models.campaigns import Campaign, CampaignGrant, CampaignRevision
from app.models.files import File as FileModel, FileSourceType
from app.models.projects import Organization, Project, ProjectMember
from app.models.research_runtime import (
    BudgetAccount,
    BudgetEntry,
    CampaignEvent,
    ExecutionIntent,
)
from app.models.tasks import Task, TaskStatus
from app.models.tools import Tool, ToolStatus, ToolVersion
from app.models.users import User, UserRole, UserStatus
from app.models.workflows import WorkflowDefinition, WorkflowRun
from app.schemas.workflows import WorkflowRunCreate
from app.services.campaigns import runtime as runtime_service
from app.services.campaigns.bridge import (
    CancelJobResult,
    ExecutionBridge,
    REASON_PROJECT_MISMATCH,
    accept_command,
    bind_intent,
    dispatch_after_commit,
    request_job_cancel,
    settle_intent,
)
from app.services.workflow_runs import (
    cancel_workflow_run,
    create_workflow_run,
    prepare_workflow_run,
    sync_workflow_run,
)

OWNER_TOKEN = "owner-token"
VIEWER_TOKEN = "viewer-token"
EDITOR_TOKEN = "editor-token"
OUTSIDER_TOKEN = "outsider-token"


# ---------------------------------------------------------------------------
# 通用夹具（SQLite 内存库 + ASGI 客户端）
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        await session.execute(text("PRAGMA foreign_keys=ON"))
        yield session
    await engine.dispose()


async def _create_user(db: AsyncSession, email: str, username: str) -> User:
    user = User(
        email=email,
        username=username,
        display_name=username,
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest_asyncio.fixture
async def users(db_session: AsyncSession) -> dict[str, User]:
    return {
        "owner": await _create_user(db_session, "dev07-owner@example.com", "owner"),
        "viewer": await _create_user(db_session, "dev07-viewer@example.com", "viewer"),
        "editor": await _create_user(db_session, "dev07-editor@example.com", "editor"),
        "outsider": await _create_user(db_session, "dev07-outsider@example.com", "outsider"),
    }


@pytest_asyncio.fixture
async def project_env(
    db_session: AsyncSession, users: dict[str, User]
) -> SimpleNamespace:
    organization = Organization(name="DEV07 Org", slug="dev07-org")
    db_session.add(organization)
    await db_session.flush()
    project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="DEV07 研究项目",
        goal="Validate workflow binding",
    )
    other_project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="DEV07 隔离项目",
        goal="Other project",
    )
    db_session.add_all([project, other_project])
    await db_session.flush()
    db_session.add_all(
        [
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["owner"].id),
                role="owner",
            ),
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["viewer"].id),
                role="viewer",
            ),
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["editor"].id),
                role="editor",
            ),
        ]
    )
    await db_session.commit()
    return SimpleNamespace(
        project_id=str(project.id),
        other_project_id=str(other_project.id),
        users=users,
    )


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    token_to_user = {
        OWNER_TOKEN: "owner",
        VIEWER_TOKEN: "viewer",
        EDITOR_TOKEN: "editor",
        OUTSIDER_TOKEN: "outsider",
    }

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        key = token_to_user.get(token)
        if key is None:
            raise HTTPException(status_code=401, detail="未提供认证凭证")
        return users[key]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def research_mode_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", True, raising=False)


def _headers(token: str = OWNER_TOKEN, *, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["X-Idempotency-Key"] = key
    return headers


# ---------------------------------------------------------------------------
# 研究任务 / 工作流夹具
# ---------------------------------------------------------------------------


async def _seed_campaign(
    db: AsyncSession,
    *,
    project_id: str,
    owner_id: str,
    goal: str = "Validate DEV07 workflow",
    snapshot_ref: str = "snap-dev07",
) -> SimpleNamespace:
    campaign = Campaign(
        project_id=project_id,
        owner_id=owner_id,
        status="draft",
        current_revision=1,
        event_seq=0,
    )
    db.add(campaign)
    await db.flush()
    revision = CampaignRevision(
        campaign_id=str(campaign.id),
        revision=1,
        parent_rev=None,
        goal=goal,
        snapshot_ref=snapshot_ref,
        hard={},
        preferences={},
        digest="0" * 64,
        actor_id=owner_id,
    )
    db.add(revision)
    await db.commit()
    digest = runtime_service.campaign_plan_digest(campaign, revision)
    return SimpleNamespace(campaign_id=str(campaign.id), plan_digest=digest)


async def _authorize_campaign(
    db: AsyncSession,
    campaign_seed: SimpleNamespace,
    owner: User,
    *,
    budget_limit: int = 10,
) -> SimpleNamespace:
    result = await runtime_service.authorize_campaign(
        db,
        campaign_id=campaign_seed.campaign_id,
        actor_id=str(owner.id),
        expected_revision=1,
        plan_digest=campaign_seed.plan_digest,
        scope_ref=f"scope:{campaign_seed.campaign_id}:1",
        budget_limit=budget_limit,
        correlation_id="dev07-authorize",
    )
    await db.commit()
    return SimpleNamespace(
        campaign_id=campaign_seed.campaign_id,
        grant_id=result.grant_id,
        initial_intent_id=result.intent_id,
        plan_digest=campaign_seed.plan_digest,
    )


async def _create_tool(db: AsyncSession, owner: User, slug: str = "dev07-screen-tool") -> Tool:
    tool = Tool(
        owner_id=owner.id,
        name="DEV07 Screen Tool",
        slug=slug,
        status=ToolStatus.PUBLISHED.value,
        is_public=True,
    )
    db.add(tool)
    await db.flush()
    version = ToolVersion(
        tool_id=tool.id,
        version="1.0.0",
        config={"type": "ssh_job"},
        is_active=True,
    )
    db.add(version)
    await db.flush()
    tool.current_version_id = version.id
    await db.commit()
    await db.refresh(tool)
    return tool


def _workflow_nodes(tool: Tool) -> list[dict]:
    return [
        {
            "id": "protein_input",
            "kind": "input",
            "semantic_type": "protein_pdb",
        },
        {
            "id": "screen",
            "kind": "tool",
            "tool_id": tool.id,
            "tool_slug": tool.slug,
            "tool_version": {"id": tool.current_version_id, "version": "1.0.0"},
            "semantic_inputs": {"protein_pdb": "workflow_input:protein_pdb"},
            "params": {"device": "cpu"},
        },
    ]


def _workflow_edges() -> list[dict]:
    return [
        {
            "source": "protein_input",
            "target": "screen",
            "source_output": "protein_pdb",
            "target_input": "protein_pdb",
        }
    ]


def _two_tool_nodes(tool: Tool) -> list[dict]:
    """两个互相独立、都依赖输入节点的工具节点，用于并发竞态测试。"""
    return [
        {
            "id": "protein_input",
            "kind": "input",
            "semantic_type": "protein_pdb",
        },
        {
            "id": "screen",
            "kind": "tool",
            "tool_id": tool.id,
            "tool_slug": tool.slug,
            "tool_version": {"id": tool.current_version_id, "version": "1.0.0"},
            "semantic_inputs": {"protein_pdb": "workflow_input:protein_pdb"},
            "params": {"device": "cpu"},
        },
        {
            "id": "dock",
            "kind": "tool",
            "tool_id": tool.id,
            "tool_slug": tool.slug,
            "tool_version": {"id": tool.current_version_id, "version": "1.0.0"},
            "semantic_inputs": {"protein_pdb": "workflow_input:protein_pdb"},
            "params": {"device": "cpu"},
        },
    ]


def _two_tool_edges() -> list[dict]:
    return [
        {
            "source": "protein_input",
            "target": "screen",
            "source_output": "protein_pdb",
            "target_input": "protein_pdb",
        },
        {
            "source": "protein_input",
            "target": "dock",
            "source_output": "protein_pdb",
            "target_input": "protein_pdb",
        },
    ]


def _map_nodes_factory(tool: Tool) -> list[dict]:
    return [
        {
            "id": "protein_input",
            "kind": "input",
            "semantic_type": "protein_pdb",
        },
        {
            "id": "dock_map",
            "kind": "map",
            "over": "workflow_input:protein_pdb",
            "max_parallelism": 10,
            "tool_id": tool.id,
            "tool_slug": tool.slug,
            "tool_version": {"id": tool.current_version_id, "version": "1.0.0"},
            "semantic_inputs": {"protein_pdb": "workflow_input:protein_pdb"},
            "params": {"device": "cpu"},
        },
    ]


def _map_edges_factory(tool: Tool) -> list[dict]:
    return [
        {
            "source": "protein_input",
            "target": "dock_map",
            "source_output": "protein_pdb",
            "target_input": "protein_pdb",
        }
    ]


def _loop_nodes_factory(tool: Tool) -> list[dict]:
    body = [
        {
            "id": body_id,
            "kind": "tool",
            "tool_id": tool.id,
            "tool_slug": tool.slug,
            "tool_version": {"id": tool.current_version_id, "version": "1.0.0"},
            "params": {"device": "cpu"},
        }
        for body_id in ("step_a", "step_b")
    ]
    return [
        {
            "id": "protein_input",
            "kind": "input",
            "semantic_type": "protein_pdb",
        },
        {
            "id": "md_loop",
            "kind": "loop",
            "max_iterations": 1,
            "semantic_inputs": {"protein_pdb": "workflow_input:protein_pdb"},
            "body": body,
        },
    ]


def _loop_edges_factory(tool: Tool) -> list[dict]:
    return [
        {
            "source": "protein_input",
            "target": "md_loop",
            "source_output": "protein_pdb",
            "target_input": "protein_pdb",
        }
    ]


async def _create_workflow_definition(
    db: AsyncSession,
    *,
    owner: User,
    project_id: str,
    tool: Tool,
    name: str = "DEV07 Workflow",
    nodes: list[dict] | None = None,
    edges: list[dict] | None = None,
) -> WorkflowDefinition:
    resolved_nodes = _workflow_nodes(tool) if nodes is None else nodes
    if edges is not None:
        resolved_edges = edges
    elif nodes is None:
        resolved_edges = _workflow_edges()
    else:
        resolved_edges = []
    definition = WorkflowDefinition(
        project_id=project_id,
        user_id=str(owner.id),
        name=name,
        description="DEV07 test workflow",
        canvas_preset_id="free-canvas",
        nodes=resolved_nodes,
        edges=resolved_edges,
        selected_tool_by_node={},
        artifact_bindings_by_node={},
        task_bindings_by_node={},
        status="active",
    )
    db.add(definition)
    await db.commit()
    await db.refresh(definition)
    return definition


async def _create_input_file(db: AsyncSession, owner: User, filename: str = "protein.pdb") -> FileModel:
    file_record = FileModel(
        owner_id=str(owner.id),
        filename=filename,
        content_type="chemical/x-pdb",
        size_bytes=64,
        sha256="a" * 64,
        source_type=FileSourceType.UPLOAD.value,
        storage_path=f"/tmp/{filename}",
        is_public=False,
    )
    db.add(file_record)
    await db.commit()
    await db.refresh(file_record)
    return file_record


async def _count(db: AsyncSession, model, *conditions) -> int:
    statement = select(func.count()).select_from(model)
    if conditions:
        statement = statement.where(*conditions)
    return int((await db.execute(statement)).scalar_one())


async def _reload_intent(db: AsyncSession, intent_id: str) -> ExecutionIntent:
    return (
        await db.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == intent_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _reload_account(db: AsyncSession, grant_id: str) -> BudgetAccount:
    return (
        await db.execute(
            select(BudgetAccount)
            .where(BudgetAccount.grant_id == grant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _events(db: AsyncSession, campaign_id: str) -> list[CampaignEvent]:
    return list(
        (
            await db.execute(
                select(CampaignEvent)
                .where(CampaignEvent.campaign_id == campaign_id)
                .order_by(CampaignEvent.seq.asc())
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
    )


def _make_fake_scheduler():
    calls: list[dict] = []

    async def fake_schedule_task(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id=f"task-{len(calls)}")

    return calls, fake_schedule_task


async def _prepare_bound_job(
    db: AsyncSession,
    project_env: SimpleNamespace,
    *,
    slug: str = "dev07-screen-tool",
    budget_limit: int = 10,
    units: int = 3,
    business_key: str = "dev07-job-1",
    project_id: str | None = None,
    extra_definition_project_id: str | None = None,
    nodes: list[dict] | None = None,
    edges: list[dict] | None = None,
    nodes_factory=None,
    edges_factory=None,
    two_tool_nodes: bool = False,
):
    owner = project_env.users["owner"]
    campaign_seed = await _seed_campaign(
        db,
        project_id=project_id or project_env.project_id,
        owner_id=str(owner.id),
    )
    authorized = await _authorize_campaign(
        db, campaign_seed, owner, budget_limit=budget_limit
    )
    tool = await _create_tool(db, owner, slug=slug)
    if nodes_factory is not None:
        nodes = nodes_factory(tool)
        edges = edges_factory(tool) if edges_factory is not None else []
    if nodes is None and edges is None and two_tool_nodes:
        nodes = _two_tool_nodes(tool)
        edges = _two_tool_edges()
    definition = await _create_workflow_definition(
        db,
        owner=owner,
        project_id=definition_project_for(project_env, extra_definition_project_id),
        tool=tool,
        nodes=nodes,
        edges=edges,
    )
    input_file = await _create_input_file(db, owner)
    reserved = await runtime_service.reserve_intent(
        db,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key=business_key,
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=units,
        correlation_id="dev07-reserve",
    )
    return SimpleNamespace(
        owner=owner,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        plan_digest=authorized.plan_digest,
        intent_id=reserved.intent_id,
        tool=tool,
        definition_id=str(definition.id),
        input_file=input_file,
        reserved=reserved,
    )


def definition_project_for(
    project_env: SimpleNamespace, override: str | None
) -> str:
    return override if override is not None else project_env.project_id


@pytest_asyncio.fixture
async def file_sessions(tmp_path):
    """文件型 SQLite 双会话夹具：用于模拟另一事务在调度过程中提交。"""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'dev07-race.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as primary, factory() as concurrent:
        await primary.execute(text("PRAGMA foreign_keys=ON"))
        await concurrent.execute(text("PRAGMA foreign_keys=ON"))
        yield SimpleNamespace(
            primary=primary, concurrent=concurrent, factory=factory
        )
    await engine.dispose()


async def _seed_file_project_env(db: AsyncSession) -> SimpleNamespace:
    users = {
        "owner": await _create_user(db, "race-owner@example.com", "race-owner"),
        "viewer": await _create_user(db, "race-viewer@example.com", "race-viewer"),
    }
    organization = Organization(name="DEV07 Race Org", slug="dev07-race-org")
    db.add(organization)
    await db.flush()
    project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="DEV07 Race Project",
        goal="Race admission",
    )
    other_project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="DEV07 Race Other",
        goal="Other",
    )
    db.add_all([project, other_project])
    await db.flush()
    db.add_all(
        [
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["owner"].id),
                role="owner",
            ),
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["viewer"].id),
                role="viewer",
            ),
        ]
    )
    await db.commit()
    return SimpleNamespace(
        project_id=str(project.id),
        other_project_id=str(other_project.id),
        users=users,
    )


def _make_committing_scheduler(on_first_commit=None):
    """模拟真实 ``schedule_task_fn``：落一条 Task 并 commit（释放行锁边界）。

    ``on_first_commit`` 在首条任务提交后、返回前执行，用于注入另一事务的
    取消/撤权/暂停提交，模拟并发窗口。
    """
    calls: list[object] = []

    async def schedule_task(*, db, current_user, task_data):
        calls.append(task_data)
        task = Task(
            user_id=str(current_user.id),
            project_id=task_data.project_id,
            tool_id=str(task_data.tool_id),
            tool_version_id=str(task_data.tool_version_id),
            name=task_data.name,
            status="PENDING",
            priority="NORMAL",
            progress=0.0,
            workflow_run_id=str(task_data.params.get("workflow_run_id")),
            workflow_node_id=str(task_data.params.get("workflow_node_id")),
            workflow_node_attempt=int(
                task_data.params.get("workflow_node_attempt") or 1
            ),
        )
        db.add(task)
        await db.commit()
        if on_first_commit is not None and len(calls) == 1:
            await on_first_commit()
        return task

    return calls, schedule_task


async def _commit_concurrent_action(
    concurrent: AsyncSession,
    *,
    action: str,
    job: SimpleNamespace,
    workflow_run_id: str,
) -> None:
    """在另一事务中提交 cancel / revoke / pause（模拟并发写者）。"""
    if action == "cancel":
        await request_job_cancel(
            concurrent,
            campaign_id=job.campaign_id,
            job_ref=workflow_run_id,
            expected_revision=1,
            reason="并发取消",
            actor_id=str(job.owner.id),
        )
    elif action == "revoke":
        await runtime_service.revoke_campaign_grant(
            concurrent,
            campaign_id=job.campaign_id,
            grant_id=job.grant_id,
            expected_revision=1,
            reason="并发撤权",
            actor_id=str(job.owner.id),
        )
    elif action == "pause":
        campaign = (
            await concurrent.execute(
                select(Campaign)
                .where(Campaign.id == job.campaign_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        campaign.status = "paused"
    else:  # pragma: no cover - 测试仅用上述动作
        raise AssertionError(f"unknown action: {action}")
    await concurrent.commit()


# ---------------------------------------------------------------------------
# 核心：一次授权只走工作流；重放只有一个运行与一笔费用
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prepare_workflow_run_only_flushes_and_legacy_create_still_schedules(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    tool = await _create_tool(db_session, owner)
    definition = await _create_workflow_definition(
        db_session, owner=owner, project_id=project_env.project_id, tool=tool
    )
    input_file = await _create_input_file(db_session, owner)
    definition_id = str(definition.id)
    input_file_id = input_file.id
    data = WorkflowRunCreate(input_files={"protein_pdb": input_file_id})

    prepared = await prepare_workflow_run(
        db_session,
        current_user=owner,
        workflow_definition_id=definition_id,
        data=data,
    )
    assert prepared.status == "pending"
    assert prepared.node_states["screen"]["status"] == "pending"
    assert await _count(db_session, WorkflowRun) == 1
    # 未提交：回滚后不留下半成品运行记录。
    await db_session.rollback()
    assert await _count(db_session, WorkflowRun) == 0
    await db_session.refresh(owner)

    calls, fake_schedule = _make_fake_scheduler()
    run = await create_workflow_run(
        db_session,
        current_user=owner,
        workflow_definition_id=definition_id,
        data=data,
        schedule_task_fn=fake_schedule,
    )
    assert len(calls) == 1
    assert run.status == "waiting_task"
    assert run.node_states["screen"]["status"] == "waiting_task"
    assert run.node_states["screen"]["task_id"] == "task-1"
    assert await _count(db_session, WorkflowRun) == 1


@pytest.mark.asyncio
async def test_bind_intent_only_flushes_until_caller_commits(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, business_key="dev07-bind-flush"
    )
    binding = await bind_intent(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        workflow_definition_id=job.definition_id,
        data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
    )
    assert binding.metadata["replayed"] is False
    assert await _count(db_session, WorkflowRun) == 1
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.workflow_run_id == binding.workflow_run_id
    assert intent.state == "bound"

    # bind 未 commit：调用方回滚后运行与绑定都消失，租约预留仍由已提交事务保留。
    await db_session.rollback()
    assert await _count(db_session, WorkflowRun) == 0
    intent_after = await _reload_intent(db_session, job.intent_id)
    assert intent_after.workflow_run_id is None
    assert intent_after.state == "reserved"
    events = await _events(db_session, job.campaign_id)
    assert [event.type for event in events] == [
        "campaign.grant_accepted",
        "intent.reserved",
    ]


@pytest.mark.asyncio
async def test_single_authorization_binds_and_dispatches_only_once(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-once-tool", business_key="dev07-once"
    )
    owner = job.owner

    # 同一业务键重放两次：仅 1 个意图、1 条 reserve 流水、账户只预留一次。
    replay_reserve = await runtime_service.reserve_intent(
        db_session,
        campaign_id=job.campaign_id,
        grant_id=job.grant_id,
        business_key="dev07-once",
        plan_digest=job.plan_digest,
        step_key="screen",
        units=3,
        correlation_id="dev07-reserve",
    )
    assert replay_reserve.replayed is True
    assert replay_reserve.intent_id == job.intent_id
    account = await _reload_account(db_session, job.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    entries = (
        await db_session.execute(
            select(BudgetEntry)
            .where(BudgetEntry.account_id == str(account.id))
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(entries) == 1
    assert entries[0].kind == "reserve" and entries[0].units == 3
    assert await _count(
        db_session,
        ExecutionIntent,
        ExecutionIntent.business_key == "dev07-once",
    ) == 1

    # bind 期间绝不允许触发调度；两次 bind 只产生一个 WorkflowRun。
    async def _forbidden_schedule(*args, **kwargs):
        raise AssertionError("bind_intent must not schedule tasks")

    data = WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id})
    with monkeypatch.context() as patch:
        patch.setattr(bridge, "start_ready_workflow_nodes", _forbidden_schedule)
        first_binding = await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=job.definition_id,
            data=data,
        )
        second_binding = await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=job.definition_id,
            data=data,
        )

    assert first_binding.metadata["replayed"] is False
    assert second_binding.metadata["replayed"] is True
    assert second_binding.workflow_run_id == first_binding.workflow_run_id
    assert first_binding.intent_id == job.intent_id
    assert first_binding.plan_digest == job.plan_digest
    assert first_binding.step_key == "screen"
    assert first_binding.attempt == 1
    assert await _count(db_session, WorkflowRun) == 1
    run = (
        await db_session.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == first_binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert run.status == "pending"
    assert run.project_id == project_env.project_id

    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.workflow_run_id == first_binding.workflow_run_id
    assert intent.state == "bound"
    account = await _reload_account(db_session, job.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    assert await _count(
        db_session,
        BudgetEntry,
        BudgetEntry.account_id == str(account.id),
    ) == 1

    # T2 提交之后才进入 T3 派发；重放 dispatch 不再次调度。
    await db_session.commit()
    calls, fake_schedule = _make_fake_scheduler()
    dispatched = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=owner,
        schedule_task_fn=fake_schedule,
    )
    assert len(calls) == 1
    assert dispatched.status == "waiting_task"
    assert dispatched.node_states["screen"]["task_id"] == "task-1"

    replayed_dispatch = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=owner,
        schedule_task_fn=fake_schedule,
    )
    assert len(calls) == 1
    assert replayed_dispatch.id == dispatched.id
    assert replayed_dispatch.status == "waiting_task"

    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.state == "submitted"
    assert intent.cancel_state is None
    account = await _reload_account(db_session, job.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    assert await _count(
        db_session,
        BudgetEntry,
        BudgetEntry.account_id == str(account.id),
    ) == 1
    assert await _count(db_session, WorkflowRun) == 1

    events = await _events(db_session, job.campaign_id)
    assert [event.type for event in events] == [
        "campaign.grant_accepted",
        "intent.reserved",
        "workflow.bound",
        "workflow.dispatched",
    ]
    assert [event.seq for event in events] == [1, 2, 3, 4]
    assert events[2].data["intent_id"] == job.intent_id
    assert events[2].data["workflow_run_id"] == first_binding.workflow_run_id
    assert events[3].data["workflow_run_id"] == first_binding.workflow_run_id
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == job.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign.event_seq == 4


# ---------------------------------------------------------------------------
# 绑定失败回滚 / 项目归属 / 计划漂移
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_failures_rollback_without_residue(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    campaign_seed = await _seed_campaign(
        db_session, project_id=project_env.project_id, owner_id=str(owner.id)
    )
    authorized = await _authorize_campaign(db_session, campaign_seed, owner)
    tool = await _create_tool(db_session, owner, slug="dev07-fail-tool")
    valid_definition = await _create_workflow_definition(
        db_session, owner=owner, project_id=project_env.project_id, tool=tool
    )
    invalid_definition = await _create_workflow_definition(
        db_session,
        owner=owner,
        project_id=project_env.project_id,
        tool=tool,
        name="Invalid Flow",
        nodes=[],
    )
    other_project_definition = await _create_workflow_definition(
        db_session,
        owner=owner,
        project_id=project_env.other_project_id,
        tool=tool,
        name="Other Project Flow",
    )
    input_file = await _create_input_file(db_session, owner)
    reserved = await runtime_service.reserve_intent(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-fail",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=2,
    )
    data = WorkflowRunCreate(input_files={"protein_pdb": input_file.id})
    intent_id = reserved.intent_id
    valid_definition_id = str(valid_definition.id)
    invalid_definition_id = str(invalid_definition.id)
    other_definition_id = str(other_project_definition.id)

    async def _assert_unbound():
        assert await _count(db_session, WorkflowRun) == 0
        intent = await _reload_intent(db_session, intent_id)
        assert intent.workflow_run_id is None
        assert intent.state == "reserved"
        events = await _events(db_session, authorized.campaign_id)
        assert [event.type for event in events] == [
            "campaign.grant_accepted",
            "intent.reserved",
        ]
        assert events[-1].seq == 2
        campaign = (
            await db_session.execute(
                select(Campaign)
                .where(Campaign.id == authorized.campaign_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert campaign.event_seq == 2

    # 无效工作流定义（空节点）。
    with pytest.raises(ValidationException):
        await bind_intent(
            db_session,
            intent_id=intent_id,
            current_user=owner,
            workflow_definition_id=invalid_definition_id,
            data=data,
        )
    await _assert_unbound()
    await db_session.refresh(owner)

    # 缺少必填输入。
    with pytest.raises(ValidationException):
        await bind_intent(
            db_session,
            intent_id=intent_id,
            current_user=owner,
            workflow_definition_id=valid_definition_id,
            data=WorkflowRunCreate(input_files={}),
        )
    await _assert_unbound()
    await db_session.refresh(owner)

    # workflow 定义所属项目与 Campaign 项目不一致。
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as mismatch:
        await bind_intent(
            db_session,
            intent_id=intent_id,
            current_user=owner,
            workflow_definition_id=other_definition_id,
            data=data,
        )
    assert mismatch.value.reason == REASON_PROJECT_MISMATCH
    await _assert_unbound()
    await db_session.refresh(owner)

    # 版本漂移：Campaign 推进到 revision=2 后视为计划已漂移，拒绝绑定。
    revision_two = CampaignRevision(
        campaign_id=authorized.campaign_id,
        revision=2,
        parent_rev=1,
        goal="Changed goal",
        snapshot_ref="snap-dev07",
        hard={},
        preferences={},
        digest="1" * 64,
        actor_id=str(owner.id),
    )
    db_session.add(revision_two)
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == authorized.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    campaign.current_revision = 2
    await db_session.commit()
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as drift:
        await bind_intent(
            db_session,
            intent_id=intent_id,
            current_user=owner,
            workflow_definition_id=valid_definition_id,
            data=data,
        )
    assert drift.value.reason == runtime_service.REASON_PLAN_DRIFT
    assert await _count(db_session, WorkflowRun) == 0
    intent = await _reload_intent(db_session, intent_id)
    assert intent.workflow_run_id is None
    assert intent.state == "reserved"


# ---------------------------------------------------------------------------
# 取消：服务语义
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_job_cancel_preserves_budget_blocks_dispatch_and_is_idempotent(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-cancel-tool", business_key="dev07-cancel"
    )
    binding = await bind_intent(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        workflow_definition_id=job.definition_id,
        data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
    )
    await db_session.commit()
    job_ref = binding.workflow_run_id

    result = await request_job_cancel(
        db_session,
        campaign_id=job.campaign_id,
        job_ref=job_ref,
        expected_revision=1,
        reason="研究员停止本次计算",
        actor_id=str(job.owner.id),
        correlation_id="dev07-cancel-corr",
    )
    assert result == CancelJobResult(job_id=job_ref, state="requested")

    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.cancel_state == "requested"
    assert intent.state == "bound"
    account = await _reload_account(db_session, job.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    assert await _count(
        db_session,
        BudgetEntry,
        BudgetEntry.account_id == str(account.id),
    ) == 1

    events = await _events(db_session, job.campaign_id)
    assert [event.type for event in events] == [
        "campaign.grant_accepted",
        "intent.reserved",
        "workflow.bound",
        "job.cancel_requested",
    ]
    assert events[-1].seq == 4
    assert events[-1].data["reason"] == "研究员停止本次计算"
    assert events[-1].data["job_ref"] == job_ref
    assert events[-1].data["intent_id"] == job.intent_id

    # 重复取消（按 workflow_run_id 或 intent_id）：幂等返回当前状态，不重复事件。
    repeat = await request_job_cancel(
        db_session,
        campaign_id=job.campaign_id,
        job_ref=job_ref,
        expected_revision=1,
        reason="重复请求",
        actor_id=str(job.owner.id),
    )
    assert repeat == CancelJobResult(job_id=job_ref, state="requested")
    by_intent = await request_job_cancel(
        db_session,
        campaign_id=job.campaign_id,
        job_ref=job.intent_id,
        expected_revision=1,
        reason="按意图引用取消",
        actor_id=str(job.owner.id),
    )
    assert by_intent == CancelJobResult(job_id=job.intent_id, state="requested")
    assert len(await _events(db_session, job.campaign_id)) == 4
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == job.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign.event_seq == 4

    # 取消后 T3 不再创建新派发。
    calls, fake_schedule = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert calls == []
    assert run.status == "pending"
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.state == "bound"
    assert intent.cancel_state == "requested"
    assert len(await _events(db_session, job.campaign_id)) == 4

    # 已终态意图取消返回当前终态，不追加事件。
    terminal_job = await _prepare_bound_job(
        db_session,
        project_env,
        slug="dev07-terminal-tool",
        business_key="dev07-terminal",
    )
    settled = await settle_intent(
        db_session,
        intent_id=terminal_job.intent_id,
        result={"state": "success", "actual_units": 1},
        actor_id=str(terminal_job.owner.id),
    )
    assert settled.state == "settled"
    terminal_events_before = len(await _events(db_session, terminal_job.campaign_id))
    terminal_result = await request_job_cancel(
        db_session,
        campaign_id=terminal_job.campaign_id,
        job_ref=terminal_job.intent_id,
        expected_revision=1,
        reason="已终态",
    )
    assert terminal_result.state == "settled"
    assert len(await _events(db_session, terminal_job.campaign_id)) == terminal_events_before


# ---------------------------------------------------------------------------
# 取消：HTTP 接口（幂等、权限、版本、跨 Campaign）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_job_api_idempotency_permissions_revision_and_isolation(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-api-tool", business_key="dev07-api"
    )
    owner = job.owner
    binding = await bind_intent(
        db_session,
        intent_id=job.intent_id,
        current_user=owner,
        workflow_definition_id=job.definition_id,
        data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
    )
    await db_session.commit()
    job_ref = binding.workflow_run_id
    cancel_url = f"/api/v1/campaigns/{job.campaign_id}/jobs/{job_ref}/cancel"
    body = {"expected_revision": 1, "reason": "研究员停止本次计算"}

    # viewer 无写权限 403；外部成员不可见 404。
    viewer = await api_client.post(
        cancel_url, headers=_headers(VIEWER_TOKEN, key="api-viewer"), json=body
    )
    assert viewer.status_code == 403, viewer.text
    outsider = await api_client.post(
        cancel_url, headers=_headers(OUTSIDER_TOKEN, key="api-outsider"), json=body
    )
    assert outsider.status_code in {403, 404}
    assert outsider.status_code == 404

    # 缺 X-Idempotency-Key：422。
    missing_key = await api_client.post(
        cancel_url, headers=_headers(OWNER_TOKEN), json=body
    )
    assert missing_key.status_code == 422
    assert (await _reload_intent(db_session, job.intent_id)).cancel_state is None

    # 版本不匹配：409 STALE_REVISION。
    stale = await api_client.post(
        cancel_url,
        headers=_headers(OWNER_TOKEN, key="api-stale"),
        json={"expected_revision": 2, "reason": "过期版本"},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["code"] == 409
    assert stale.json()["data"]["reason"] == "STALE_REVISION"
    assert stale.json()["data"]["fields"] == ["expected_revision"]

    # 不存在的作业：404。
    missing = await api_client.post(
        f"/api/v1/campaigns/{job.campaign_id}/jobs/no-such-job/cancel",
        headers=_headers(OWNER_TOKEN, key="api-missing"),
        json=body,
    )
    assert missing.status_code == 404

    # 跨 Campaign 的作业引用：404，且对方意图不受影响。
    other_job = await _prepare_bound_job(
        db_session,
        project_env,
        slug="dev07-cross-tool",
        business_key="dev07-cross",
    )
    other_binding = await bind_intent(
        db_session,
        intent_id=other_job.intent_id,
        current_user=other_job.owner,
        workflow_definition_id=other_job.definition_id,
        data=WorkflowRunCreate(input_files={"protein_pdb": other_job.input_file.id}),
    )
    await db_session.commit()
    cross = await api_client.post(
        f"/api/v1/campaigns/{job.campaign_id}/jobs/{other_binding.workflow_run_id}/cancel",
        headers=_headers(OWNER_TOKEN, key="api-cross"),
        json=body,
    )
    assert cross.status_code == 404
    assert (await _reload_intent(db_session, other_job.intent_id)).cancel_state is None

    # 首次取消：202 + 契约 data。
    first = await api_client.post(
        cancel_url, headers=_headers(OWNER_TOKEN, key="api-cancel-1"), json=body
    )
    assert first.status_code == 202, first.text
    first_payload = first.json()
    assert first_payload["code"] == 202
    assert first_payload["data"] == {"job_id": job_ref, "state": "requested"}
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.cancel_state == "requested"
    account = await _reload_account(db_session, job.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    events_after_cancel = await _events(db_session, job.campaign_id)
    assert events_after_cancel[-1].type == "job.cancel_requested"
    assert events_after_cancel[-1].data["reason"] == "研究员停止本次计算"
    event_count = len(events_after_cancel)

    # 同键同文重放：同 202 / 同 body，不重复事件。
    replay = await api_client.post(
        cancel_url, headers=_headers(OWNER_TOKEN, key="api-cancel-1"), json=body
    )
    assert replay.status_code == 202, replay.text
    assert replay.json() == first_payload
    assert len(await _events(db_session, job.campaign_id)) == event_count

    # 同键异文：40905。
    conflict = await api_client.post(
        cancel_url,
        headers=_headers(OWNER_TOKEN, key="api-cancel-1"),
        json={"expected_revision": 1, "reason": "另一个理由"},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == 40905
    assert len(await _events(db_session, job.campaign_id)) == event_count

    # 新幂等键重复取消：仍 202 requested，不重复事件。
    repeat = await api_client.post(
        cancel_url, headers=_headers(OWNER_TOKEN, key="api-cancel-2"), json=body
    )
    assert repeat.status_code == 202, repeat.text
    assert repeat.json()["data"] == {"job_id": job_ref, "state": "requested"}
    assert len(await _events(db_session, job.campaign_id)) == event_count

    # 撤权后同键重放被实时权限拒绝；恢复成员后可重放原快照。
    await db_session.execute(
        delete(ProjectMember).where(
            ProjectMember.project_id == project_env.project_id,
            ProjectMember.user_id == str(owner.id),
        )
    )
    await db_session.commit()
    denied = await api_client.post(
        cancel_url, headers=_headers(OWNER_TOKEN, key="api-cancel-1"), json=body
    )
    assert denied.status_code in {403, 404}, denied.text
    assert denied.status_code != 202
    assert len(await _events(db_session, job.campaign_id)) == event_count

    db_session.add(
        ProjectMember(
            project_id=project_env.project_id,
            user_id=str(owner.id),
            role="owner",
        )
    )
    await db_session.commit()
    restored = await api_client.post(
        cancel_url, headers=_headers(OWNER_TOKEN, key="api-cancel-1"), json=body
    )
    assert restored.status_code == 202, restored.text
    assert restored.json() == first_payload
    assert len(await _events(db_session, job.campaign_id)) == event_count


# ---------------------------------------------------------------------------
# 收口（settle_intent）与接单（accept_command）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_settle_intent_is_idempotent_and_unknown_keeps_reservation(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    campaign_seed = await _seed_campaign(
        db_session, project_id=project_env.project_id, owner_id=str(owner.id)
    )
    authorized = await _authorize_campaign(db_session, campaign_seed, owner, budget_limit=10)
    reserved = await runtime_service.reserve_intent(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-settle",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=3,
    )
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)

    # 未知后端状态：不释放预留，标记 reconciling；重复调用不重复事件。
    unknown = await settle_intent(
        db_session,
        intent_id=reserved.intent_id,
        result={"state": "running"},
    )
    assert unknown.state == "reconciling"
    assert unknown.replayed is False
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    assert await _count(
        db_session,
        BudgetEntry,
        BudgetEntry.account_id == str(account.id),
    ) == 1
    intent = await _reload_intent(db_session, reserved.intent_id)
    assert intent.state == "reconciling"
    events_after_unknown = await _events(db_session, authorized.campaign_id)
    assert events_after_unknown[-1].type == "intent.reconciling"

    unknown_replay = await settle_intent(
        db_session,
        intent_id=reserved.intent_id,
        result={"state": "unknown"},
    )
    assert unknown_replay.state == "reconciling"
    assert unknown_replay.replayed is True
    assert len(await _events(db_session, authorized.campaign_id)) == len(events_after_unknown)

    # 终态结算：预留 3、实际 2 → 结算 2 + 释放 1；重复结算不再扣费。
    settled = await settle_intent(
        db_session,
        intent_id=reserved.intent_id,
        result={"state": "success", "actual_units": 2},
        correlation_id="dev07-settle-corr",
    )
    assert settled.state == "settled"
    assert settled.replayed is False
    assert (settled.settled_units, settled.released_units, settled.adjusted_units) == (2, 1, 0)
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 2)
    entries = (
        await db_session.execute(
            select(BudgetEntry)
            .where(BudgetEntry.intent_id == reserved.intent_id)
            .order_by(BudgetEntry.kind.asc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert {(entry.kind, entry.units) for entry in entries} == {
        ("reserve", 3),
        ("settle", 2),
        ("release", 1),
    }
    intent = await _reload_intent(db_session, reserved.intent_id)
    assert intent.state == "settled"
    events_after_settle = await _events(db_session, authorized.campaign_id)
    assert events_after_settle[-1].type == "intent.settled"
    assert events_after_settle[-1].data["settled_units"] == 2
    assert events_after_settle[-1].data["released_units"] == 1
    settle_events = [
        event for event in events_after_settle if event.type == "intent.settled"
    ]
    assert len(settle_events) == 1

    replay_settle = await settle_intent(
        db_session,
        intent_id=reserved.intent_id,
        result={"state": "success", "actual_units": 2},
    )
    assert replay_settle.replayed is True
    assert replay_settle.settled_units == 2
    assert replay_settle.released_units == 1
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 2)
    assert await _count(
        db_session,
        BudgetEntry,
        BudgetEntry.intent_id == reserved.intent_id,
    ) == 3
    assert len(
        [
            event
            for event in await _events(db_session, authorized.campaign_id)
            if event.type == "intent.settled"
        ]
    ) == 1

    # 失败终态且无实际计量：释放预留且不计支出。
    failed_reserve = await runtime_service.reserve_intent(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-settle-failed",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=2,
    )
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.reserved, account.spent) == (2, 2)
    failed = await settle_intent(
        db_session,
        intent_id=failed_reserve.intent_id,
        result={"state": "failed"},
    )
    assert failed.state == "settled"
    assert (failed.settled_units, failed.released_units) == (0, 2)
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 2)


@pytest.mark.asyncio
async def test_accept_command_reuses_reserve_intent_idempotently_and_bridge_ports(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    campaign_seed = await _seed_campaign(
        db_session, project_id=project_env.project_id, owner_id=str(owner.id)
    )
    authorized = await _authorize_campaign(db_session, campaign_seed, owner, budget_limit=10)

    first = await accept_command(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-accept",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=3,
    )
    replay = await accept_command(
        db_session,
        command={
            "campaign_id": authorized.campaign_id,
            "grant_id": authorized.grant_id,
            "business_key": "dev07-accept",
            "plan_digest": authorized.plan_digest,
            "step_key": "screen",
            "units": 3,
        },
    )
    assert first.replayed is False
    assert replay.replayed is True
    assert replay.intent_id == first.intent_id
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    assert await _count(
        db_session,
        BudgetEntry,
        BudgetEntry.intent_id == first.intent_id,
    ) == 1

    # 桥接端口对象与模块函数等价（T1/T4）。
    port = ExecutionBridge()
    port_replay = await port.accept_command(
        db=db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-accept",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=3,
    )
    assert port_replay.replayed is True
    settled = await port.settle_intent(
        db=db_session,
        intent_id=first.intent_id,
        result={"state": "success", "actual_units": 3},
    )
    assert settled.state == "settled"
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 3)


# ---------------------------------------------------------------------------
# 评审修复：绑定鉴权、准入、绑定摘要、结算与取消接口
# ---------------------------------------------------------------------------


async def _bind_and_commit(
    db: AsyncSession,
    job: SimpleNamespace,
    *,
    current_user: User | None = None,
    input_file_id: str | None = None,
):
    binding = await bind_intent(
        db,
        intent_id=job.intent_id,
        current_user=current_user or job.owner,
        workflow_definition_id=job.definition_id,
        data=WorkflowRunCreate(
            input_files={"protein_pdb": input_file_id or job.input_file.id}
        ),
    )
    await db.commit()
    return binding


@pytest.mark.asyncio
async def test_bind_intent_requires_write_role_for_new_and_replay(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-auth-tool", business_key="dev07-auth"
    )
    owner = project_env.users["owner"]
    viewer = project_env.users["viewer"]
    input_id = job.input_file.id
    data = WorkflowRunCreate(input_files={"protein_pdb": input_id})

    # viewer 新绑定被拒（403），不创建运行记录。
    with pytest.raises(HTTPException) as viewer_exc:
        await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=viewer,
            workflow_definition_id=job.definition_id,
            data=data,
        )
    assert viewer_exc.value.status_code == 403
    assert await _count(db_session, WorkflowRun) == 0
    await db_session.refresh(owner)

    binding = await _bind_and_commit(
        db_session, job, current_user=owner, input_file_id=input_id
    )
    assert binding.metadata["replayed"] is False

    # 成员降权为 viewer 后重放被拒，不返回缓存绑定。
    member = (
        await db_session.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_env.project_id,
                ProjectMember.user_id == str(owner.id),
            )
        )
    ).scalar_one()
    member.role = "viewer"
    await db_session.commit()
    with pytest.raises(HTTPException) as downgraded:
        await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=job.definition_id,
            data=data,
        )
    assert downgraded.value.status_code == 403
    await db_session.refresh(owner)

    # 成员被移出项目后重放被拒（404）。
    await db_session.execute(
        delete(ProjectMember).where(
            ProjectMember.project_id == project_env.project_id,
            ProjectMember.user_id == str(owner.id),
        )
    )
    await db_session.commit()
    with pytest.raises(HTTPException) as removed:
        await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=job.definition_id,
            data=data,
        )
    assert removed.value.status_code == 404


@pytest.mark.asyncio
async def test_dispatch_before_binding_commit_does_not_schedule(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-uncommitted", business_key="dev07-uncommitted"
    )
    binding = await bind_intent(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        workflow_definition_id=job.definition_id,
        data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
    )
    assert binding.metadata["replayed"] is False

    # bind 只 flush 未 commit：dispatch 必须拒绝调度。
    calls, fake_schedule = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert calls == []
    assert run.status == "pending"

    # 提交后正常派发一次。
    await db_session.commit()
    dispatched = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert len(calls) == 1
    assert dispatched.status == "waiting_task"


@pytest.mark.asyncio
async def test_cancel_blocks_dispatch_and_sync_but_sync_still_backfills(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-cancel-sync", business_key="dev07-cancel-sync"
    )
    binding = await _bind_and_commit(db_session, job)
    calls, fake_schedule = _make_fake_scheduler()
    dispatched = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert len(calls) == 1
    assert dispatched.status == "waiting_task"

    await request_job_cancel(
        db_session,
        campaign_id=job.campaign_id,
        job_ref=binding.workflow_run_id,
        expected_revision=1,
        reason="停止研究",
        actor_id=str(job.owner.id),
    )
    await db_session.commit()

    # 取消后 dispatch 不新调度。
    calls_after_cancel, fake_after_cancel = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=fake_after_cancel,
    )
    assert calls_after_cancel == []
    assert run.status == "waiting_task"

    # sync：允许已完成任务回填，但禁止新派发。
    backfilled: list[str] = []

    async def fake_load_finished(db, *, run, node_states, node_id, state):
        return SimpleNamespace(id=state.get("task_id"))

    async def fake_apply(
        db, *, run, node_states, artifact_lineage, node_id, state, task
    ):
        backfilled.append(node_id)
        state["status"] = "success"
        state["semantic_outputs"] = {"protein_pdb": {"file_id": "out-1"}}
        node_states[node_id] = state

    monkeypatch.setattr(
        workflow_runs_module, "load_finished_workflow_node_task", fake_load_finished
    )
    monkeypatch.setattr(
        workflow_runs_module, "apply_successful_task_outputs", fake_apply
    )
    sync_calls, fake_sync_schedule = _make_fake_scheduler()
    synced = await sync_workflow_run(
        db_session,
        current_user=job.owner,
        run_id=binding.workflow_run_id,
        schedule_task_fn=fake_sync_schedule,
    )
    assert backfilled == ["screen"]
    assert sync_calls == []
    assert synced.node_states["screen"]["status"] == "success"


@pytest.mark.asyncio
async def test_revoked_or_expired_grant_and_paused_campaign_block_dispatch(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    # 撤销授权后 T3 不调度。
    revoked_job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-revoked", business_key="dev07-revoked"
    )
    await _bind_and_commit(db_session, revoked_job)
    grant = (
        await db_session.execute(
            select(CampaignGrant)
            .where(CampaignGrant.id == revoked_job.grant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    grant.revoked_at = datetime(2025, 1, 1)
    await db_session.commit()
    calls, fake_schedule = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=revoked_job.intent_id,
        current_user=revoked_job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert calls == []
    assert run.status == "pending"

    # 授权过期后 T3 不调度。
    expired_job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-expired", business_key="dev07-expired"
    )
    await _bind_and_commit(db_session, expired_job)
    grant = (
        await db_session.execute(
            select(CampaignGrant)
            .where(CampaignGrant.id == expired_job.grant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    grant.expires_at = datetime(2020, 1, 1)
    await db_session.commit()
    calls, fake_schedule = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=expired_job.intent_id,
        current_user=expired_job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert calls == []
    assert run.status == "pending"

    # Campaign 暂停后不调度。
    paused_job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-paused", business_key="dev07-paused"
    )
    await _bind_and_commit(db_session, paused_job)
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == paused_job.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    campaign.status = "paused"
    await db_session.commit()
    calls, fake_schedule = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=paused_job.intent_id,
        current_user=paused_job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert calls == []
    assert run.status == "pending"


@pytest.mark.asyncio
async def test_binding_digest_recorded_and_tool_version_drift_rejected(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-digest", business_key="dev07-digest"
    )
    binding = await _bind_and_commit(db_session, job)
    digest = binding.metadata["binding_digest"]
    assert isinstance(digest, str) and len(digest) == 64
    events = await _events(db_session, job.campaign_id)
    bound_events = [event for event in events if event.type == "workflow.bound"]
    assert bound_events[-1].data["binding_digest"] == digest

    # 定义与工具版本未变：重放一致成功并返回同一摘要。
    replay = await bind_intent(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        workflow_definition_id=job.definition_id,
        data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
    )
    assert replay.metadata["replayed"] is True
    assert replay.metadata["binding_digest"] == digest

    # 工具当前版本漂移：重放与派发都被拒。
    new_version = ToolVersion(
        tool_id=job.tool.id,
        version="2.0.0",
        config={"type": "ssh_job"},
        is_active=True,
        deprecated=False,
    )
    db_session.add(new_version)
    await db_session.flush()
    job.tool.current_version_id = new_version.id
    job.tool.current_version = new_version
    await db_session.commit()

    owner = project_env.users["owner"]
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as drift:
        await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=job.definition_id,
            data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
        )
    assert drift.value.reason == bridge.REASON_BINDING_DRIFT
    await db_session.refresh(owner)
    calls, fake_schedule = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=owner,
        schedule_task_fn=fake_schedule,
    )
    assert calls == []
    assert run.status == "pending"


@pytest.mark.asyncio
async def test_bind_rejects_mismatched_tool_pin_definition_drift_and_invalid_status(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-pin", business_key="dev07-pin"
    )
    owner = project_env.users["owner"]
    input_id = job.input_file.id
    data = WorkflowRunCreate(input_files={"protein_pdb": input_id})

    mismatched_nodes = _workflow_nodes(job.tool)
    mismatched_nodes[1]["tool_version"] = {
        "id": "00000000-0000-0000-0000-000000000000",
        "version": "0.1.0",
    }
    mismatch_definition = await _create_workflow_definition(
        db_session,
        owner=owner,
        project_id=project_env.project_id,
        tool=job.tool,
        name="Mismatch Pin",
        nodes=mismatched_nodes,
    )
    draft_definition = await _create_workflow_definition(
        db_session,
        owner=owner,
        project_id=project_env.project_id,
        tool=job.tool,
        name="Draft Flow",
    )
    draft_definition.status = "draft"
    await db_session.commit()
    mismatch_definition_id = str(mismatch_definition.id)
    draft_definition_id = str(draft_definition.id)

    with pytest.raises(runtime_service.CampaignRuntimeConflict) as pin_exc:
        await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=mismatch_definition_id,
            data=data,
        )
    assert pin_exc.value.reason == bridge.REASON_TOOL_VERSION_DRIFT
    assert await _count(db_session, WorkflowRun) == 0
    await db_session.refresh(owner)

    with pytest.raises(runtime_service.CampaignRuntimeConflict) as status_exc:
        await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=draft_definition_id,
            data=data,
        )
    assert status_exc.value.reason == bridge.REASON_DEFINITION_STATUS
    assert await _count(db_session, WorkflowRun) == 0
    await db_session.refresh(owner)

    # 定义内容在绑定后变化：重放被拒。
    binding = await bind_intent(
        db_session,
        intent_id=job.intent_id,
        current_user=owner,
        workflow_definition_id=job.definition_id,
        data=data,
    )
    await db_session.commit()
    assert binding.metadata["replayed"] is False
    definition_record = (
        await db_session.execute(
            select(WorkflowDefinition)
            .where(WorkflowDefinition.id == job.definition_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    changed_nodes = [dict(node) for node in definition_record.nodes]
    changed_nodes[1] = {**changed_nodes[1], "params": {"device": "gpu"}}
    definition_record.nodes = changed_nodes
    await db_session.commit()
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as drift:
        await bind_intent(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            workflow_definition_id=job.definition_id,
            data=WorkflowRunCreate(input_files={"protein_pdb": input_id}),
        )
    assert drift.value.reason == bridge.REASON_BINDING_DRIFT


@pytest.mark.asyncio
async def test_settle_success_without_metering_keeps_reservation(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    campaign_seed = await _seed_campaign(
        db_session, project_id=project_env.project_id, owner_id=str(owner.id)
    )
    authorized = await _authorize_campaign(db_session, campaign_seed, owner, budget_limit=10)
    reserved = await runtime_service.reserve_intent(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-no-metering",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=3,
    )

    unknown = await settle_intent(
        db_session,
        intent_id=reserved.intent_id,
        result={"state": "success"},
    )
    assert unknown.state == "reconciling"
    assert unknown.replayed is False
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    assert await _count(
        db_session,
        BudgetEntry,
        BudgetEntry.account_id == str(account.id),
        BudgetEntry.kind == "settle",
    ) == 0
    intent = await _reload_intent(db_session, reserved.intent_id)
    assert intent.state == "reconciling"
    events = await _events(db_session, authorized.campaign_id)
    assert events[-1].type == "intent.reconciling"
    assert events[-1].data["reason"] == "METERING_MISSING"

    replay = await settle_intent(
        db_session,
        intent_id=reserved.intent_id,
        result={"state": "success"},
    )
    assert replay.state == "reconciling"
    assert replay.replayed is True
    assert len(await _events(db_session, authorized.campaign_id)) == len(events)

    # 补齐计量后可正常结算。
    settled = await settle_intent(
        db_session,
        intent_id=reserved.intent_id,
        result={"state": "success", "actual_units": 2},
    )
    assert settled.state == "settled"
    assert (settled.settled_units, settled.released_units, settled.adjusted_units) == (2, 1, 0)
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 2)


@pytest.mark.asyncio
async def test_settle_without_reserve_entry_books_actual_cost_and_over_reserve_blocks_new_reserve(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    campaign_seed = await _seed_campaign(
        db_session, project_id=project_env.project_id, owner_id=str(owner.id)
    )
    authorized = await _authorize_campaign(db_session, campaign_seed, owner, budget_limit=10)

    # 没有 reserve 流水但给出实际费用：spent 必须记入且可追溯。
    no_reserve_intent = ExecutionIntent(
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        plan_digest=authorized.plan_digest,
        step_key="screen",
        attempt=1,
        business_key="dev07-no-reserve",
        state="bound",
        resource="compute_units",
        reserved_units=0,
    )
    db_session.add(no_reserve_intent)
    await db_session.commit()
    no_reserve_id = str(no_reserve_intent.id)
    settled = await settle_intent(
        db_session,
        intent_id=no_reserve_id,
        result={"state": "success", "actual_units": 4},
    )
    assert settled.state == "settled"
    assert (settled.settled_units, settled.released_units, settled.adjusted_units) == (0, 0, 4)
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 4)
    entries = (
        await db_session.execute(
            select(BudgetEntry)
            .where(BudgetEntry.intent_id == no_reserve_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert {(entry.kind, entry.units) for entry in entries} == {
        ("settle", 0),
        ("adjust", 4),
    }
    replay = await settle_intent(
        db_session,
        intent_id=no_reserve_id,
        result={"state": "success", "actual_units": 4},
    )
    assert replay.replayed is True
    assert replay.adjusted_units == 4
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 4)
    assert await _count(
        db_session, BudgetEntry, BudgetEntry.intent_id == no_reserve_id
    ) == 2

    # 超预留：仍按实际费用入账，且阻止新预留。
    over_reserve = await runtime_service.reserve_intent(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-over-reserve",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=3,
    )
    over = await settle_intent(
        db_session,
        intent_id=over_reserve.intent_id,
        result={"state": "success", "actual_units": 5},
    )
    assert over.state == "settled"
    assert (over.settled_units, over.released_units, over.adjusted_units) == (3, 0, 2)
    account = await _reload_account(db_session, authorized.grant_id)
    assert (account.limit, account.reserved, account.spent) == (10, 0, 9)
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as blocked:
        await runtime_service.reserve_intent(
            db_session,
            campaign_id=authorized.campaign_id,
            grant_id=authorized.grant_id,
            business_key="dev07-over-reserve-new",
            plan_digest=authorized.plan_digest,
            step_key="screen",
            units=2,
        )
    assert blocked.value.reason == runtime_service.REASON_BUDGET_CONFLICT


@pytest.mark.asyncio
async def test_accept_command_rejects_reused_business_key_with_different_attempt(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    campaign_seed = await _seed_campaign(
        db_session, project_id=project_env.project_id, owner_id=str(owner.id)
    )
    authorized = await _authorize_campaign(db_session, campaign_seed, owner, budget_limit=10)
    first = await accept_command(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-attempt",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=3,
        attempt=1,
    )
    same_attempt = await accept_command(
        db_session,
        campaign_id=authorized.campaign_id,
        grant_id=authorized.grant_id,
        business_key="dev07-attempt",
        plan_digest=authorized.plan_digest,
        step_key="screen",
        units=3,
        attempt=1,
    )
    assert same_attempt.replayed is True
    assert same_attempt.intent_id == first.intent_id

    with pytest.raises(runtime_service.CampaignRuntimeConflict) as reused:
        await accept_command(
            db_session,
            campaign_id=authorized.campaign_id,
            grant_id=authorized.grant_id,
            business_key="dev07-attempt",
            plan_digest=authorized.plan_digest,
            step_key="screen",
            units=3,
            attempt=2,
        )
    assert reused.value.reason == runtime_service.REASON_KEY_REUSED
    assert await _count(
        db_session, ExecutionIntent, ExecutionIntent.business_key == "dev07-attempt"
    ) == 1


@pytest.mark.asyncio
async def test_cancel_api_rejects_extra_fields_and_blank_idempotency_key(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-strict", business_key="dev07-strict"
    )
    binding = await _bind_and_commit(db_session, job)
    cancel_url = f"/api/v1/campaigns/{job.campaign_id}/jobs/{binding.workflow_run_id}/cancel"
    body = {"expected_revision": 1, "reason": "停止"}

    extra = await api_client.post(
        cancel_url,
        headers=_headers(OWNER_TOKEN, key="api-extra"),
        json={**body, "unexpected": "field"},
    )
    assert extra.status_code == 422, extra.text
    blank = await api_client.post(
        cancel_url,
        headers={
            "Authorization": f"Bearer {OWNER_TOKEN}",
            "X-Idempotency-Key": "   ",
        },
        json=body,
    )
    assert blank.status_code == 422, blank.text
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.cancel_state is None


@pytest.mark.asyncio
async def test_cancel_api_complete_failure_rolls_back_business_and_releases_key(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-rollback", business_key="dev07-rollback"
    )
    binding = await _bind_and_commit(db_session, job)
    cancel_url = f"/api/v1/campaigns/{job.campaign_id}/jobs/{binding.workflow_run_id}/cancel"
    body = {"expected_revision": 1, "reason": "首次请求"}

    async def boom(*args, **kwargs):
        raise RuntimeError("幂等快照写入失败")

    with monkeypatch.context() as patch:
        patch.setattr("app.middleware.idempotency.complete_request", boom)
        with pytest.raises(RuntimeError, match="幂等快照写入失败"):
            await api_client.post(
                cancel_url,
                headers=_headers(OWNER_TOKEN, key="api-complete-fail"),
                json=body,
            )

    # 业务写入随事务回滚，且幂等键已释放，同键异文可成功。
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.cancel_state is None
    await db_session.refresh(project_env.users["owner"])
    retried = await api_client.post(
        cancel_url,
        headers=_headers(OWNER_TOKEN, key="api-complete-fail"),
        json={"expected_revision": 1, "reason": "重试理由"},
    )
    assert retried.status_code == 202, retried.text
    assert retried.json()["data"] == {
        "job_id": binding.workflow_run_id,
        "state": "requested",
    }
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.cancel_state == "requested"


# ---------------------------------------------------------------------------
# 并发准入竞态回归：节点派发前持锁复验 + 派发后完整复核
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pre_dispatch_cancel_revoke_pause_create_no_tasks(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    scenarios = (
        ("cancel", "dev07-pre-cancel"),
        ("revoke", "dev07-pre-revoke"),
        ("pause", "dev07-pre-pause"),
    )
    for action, key in scenarios:
        job = await _prepare_bound_job(
            db_session,
            project_env,
            slug=f"{key}-tool",
            business_key=key,
            two_tool_nodes=True,
        )
        binding = await _bind_and_commit(db_session, job)

        if action == "cancel":
            await request_job_cancel(
                db_session,
                campaign_id=job.campaign_id,
                job_ref=binding.workflow_run_id,
                expected_revision=1,
                reason="调度前取消",
                actor_id=str(owner.id),
            )
            await db_session.commit()
        elif action == "revoke":
            await runtime_service.revoke_campaign_grant(
                db_session,
                campaign_id=job.campaign_id,
                grant_id=job.grant_id,
                expected_revision=1,
                reason="调度前撤权",
                actor_id=str(owner.id),
            )
            await db_session.commit()
        else:
            campaign = (
                await db_session.execute(
                    select(Campaign)
                    .where(Campaign.id == job.campaign_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            campaign.status = "paused"
            await db_session.commit()

        calls, fake_schedule = _make_fake_scheduler()
        run = await dispatch_after_commit(
            db_session,
            intent_id=job.intent_id,
            current_user=owner,
            schedule_task_fn=fake_schedule,
        )

        assert calls == []
        assert (
            await _count(
                db_session,
                Task,
                Task.workflow_run_id == binding.workflow_run_id,
            )
            == 0
        )
        assert run.status == "pending"
        intent = await _reload_intent(db_session, job.intent_id)
        assert intent.state == "bound"
        if action == "cancel":
            assert intent.cancel_state == "requested"
        else:
            assert intent.cancel_state is None
        events = await _events(db_session, job.campaign_id)
        types = [event.type for event in events]
        assert "workflow.dispatched" not in types
        await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "revoke", "pause"])
async def test_mid_dispatch_concurrent_action_stops_remaining_nodes(
    action: str,
    file_sessions: SimpleNamespace,
) -> None:
    primary = file_sessions.primary
    concurrent = file_sessions.concurrent
    project_env = await _seed_file_project_env(primary)
    job = await _prepare_bound_job(
        primary,
        project_env,
        slug=f"dev07-mid-{action}",
        business_key=f"dev07-mid-{action}",
        two_tool_nodes=True,
    )
    binding = await _bind_and_commit(primary, job)

    async def on_first_commit() -> None:
        await _commit_concurrent_action(
            concurrent,
            action=action,
            job=job,
            workflow_run_id=binding.workflow_run_id,
        )

    calls, scheduler = _make_committing_scheduler(on_first_commit=on_first_commit)
    run = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    # 仅首节点在竞态提交前落了一条任务（按在途处理），后续节点不得再创建。
    assert len(calls) == 1
    assert calls[0].params["workflow_node_id"] == "screen"
    tasks = (
        await primary.execute(
            select(Task)
            .where(Task.workflow_run_id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert [task.workflow_node_id for task in tasks] == ["screen"]

    stored_run = (
        await primary.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored_run.node_states["screen"]["status"] == "waiting_task"
    assert stored_run.node_states["screen"]["task_id"] == tasks[0].id
    assert stored_run.node_states["dock"]["status"] == "pending"
    assert stored_run.status == "waiting_task"
    assert run.id == binding.workflow_run_id

    # intent 未被误标 submitted；未写 workflow.dispatched 事件。
    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    if action == "cancel":
        assert intent.cancel_state == "requested"
    else:
        assert intent.cancel_state is None
    events = await _events(primary, job.campaign_id)
    types = [event.type for event in events]
    assert "workflow.bound" in types
    assert "workflow.dispatched" not in types
    if action == "cancel":
        assert "job.cancel_requested" in types
    if action == "revoke":
        assert "grant.revoked" in types


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "revoke", "pause"])
async def test_post_dispatch_admission_failure_does_not_mark_submitted(
    action: str,
    file_sessions: SimpleNamespace,
) -> None:
    primary = file_sessions.primary
    concurrent = file_sessions.concurrent
    project_env = await _seed_file_project_env(primary)
    job = await _prepare_bound_job(
        primary,
        project_env,
        slug=f"dev07-post-{action}",
        business_key=f"dev07-post-{action}",
    )
    binding = await _bind_and_commit(primary, job)

    async def on_first_commit() -> None:
        await _commit_concurrent_action(
            concurrent,
            action=action,
            job=job,
            workflow_run_id=binding.workflow_run_id,
        )

    calls, scheduler = _make_committing_scheduler(on_first_commit=on_first_commit)
    run = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    assert len(calls) == 1
    tasks = (
        await primary.execute(
            select(Task)
            .where(Task.workflow_run_id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(tasks) == 1
    assert run.status == "waiting_task"
    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    events = await _events(primary, job.campaign_id)
    types = [event.type for event in events]
    assert "workflow.bound" in types
    assert "workflow.dispatched" not in types


@pytest.mark.asyncio
async def test_two_node_research_dispatch_creates_tasks_once_and_single_event(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session,
        project_env,
        slug="dev07-two-node",
        business_key="dev07-two-node",
        two_tool_nodes=True,
    )
    binding = await _bind_and_commit(db_session, job)
    calls, scheduler = _make_committing_scheduler()

    dispatched = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    assert [call.params["workflow_node_id"] for call in calls] == ["screen", "dock"]
    assert (
        await _count(
            db_session,
            Task,
            Task.workflow_run_id == binding.workflow_run_id,
        )
        == 2
    )
    assert dispatched.status == "waiting_task"
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.state == "submitted"
    events = await _events(db_session, job.campaign_id)
    dispatched_events = [
        event for event in events if event.type == "workflow.dispatched"
    ]
    assert len(dispatched_events) == 1
    assert dispatched_events[0].data["scheduled_count"] == 2

    # 重放 dispatch：不重复建任务、不重复事件。
    replayed = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )
    assert len(calls) == 2
    assert (
        await _count(
            db_session,
            Task,
            Task.workflow_run_id == binding.workflow_run_id,
        )
        == 2
    )
    assert replayed.id == dispatched.id
    events = await _events(db_session, job.campaign_id)
    assert len(
        [event for event in events if event.type == "workflow.dispatched"]
    ) == 1


@pytest.mark.asyncio
async def test_legacy_workflow_run_without_intent_still_dispatches(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    tool = await _create_tool(db_session, owner, slug="dev07-legacy-tool")
    definition = await _create_workflow_definition(
        db_session,
        owner=owner,
        project_id=project_env.project_id,
        tool=tool,
    )
    input_file = await _create_input_file(db_session, owner)
    calls, fake_schedule = _make_fake_scheduler()
    run = await create_workflow_run(
        db_session,
        current_user=owner,
        workflow_definition_id=str(definition.id),
        data=WorkflowRunCreate(input_files={"protein_pdb": input_file.id}),
        schedule_task_fn=fake_schedule,
    )
    # 无 ExecutionIntent 的旧快捷 run 原路调度，不经过研究准入。
    assert len(calls) == 1
    assert run.status == "waiting_task"
    assert run.node_states["screen"]["status"] == "waiting_task"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "revoke", "pause"])
async def test_concurrent_action_before_first_node_creates_no_task(
    action: str,
    file_sessions: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟派发前准入通过后、首节点建任务前另一事务提交取消/撤权/暂停。"""
    primary = file_sessions.primary
    concurrent = file_sessions.concurrent
    project_env = await _seed_file_project_env(primary)
    job = await _prepare_bound_job(
        primary,
        project_env,
        slug=f"dev07-pre-node-{action}",
        business_key=f"dev07-pre-node-{action}",
        two_tool_nodes=True,
    )
    binding = await _bind_and_commit(primary, job)

    original_admission = bridge.research_dispatch_admission
    calls = {"admission": 0}

    async def racing_admission(db, **kwargs):
        calls["admission"] += 1
        result = await original_admission(db, **kwargs)
        if calls["admission"] == 1 and result is not None and result.allowed:
            # 预检通过后、首节点建任务前，另一事务提交状态变化。
            await db.commit()
            await _commit_concurrent_action(
                concurrent,
                action=action,
                job=job,
                workflow_run_id=binding.workflow_run_id,
            )
        return result

    monkeypatch.setattr(bridge, "research_dispatch_admission", racing_admission)
    scheduler_calls, scheduler = _make_committing_scheduler()
    run = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    assert calls["admission"] >= 2
    assert scheduler_calls == []
    assert (
        await _count(
            primary,
            Task,
            Task.workflow_run_id == binding.workflow_run_id,
        )
        == 0
    )
    assert run.status == "pending"
    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    if action == "cancel":
        assert intent.cancel_state == "requested"
    else:
        assert intent.cancel_state is None
    events = await _events(primary, job.campaign_id)
    types = [event.type for event in events]
    assert "workflow.bound" in types
    assert "workflow.dispatched" not in types

# ---------------------------------------------------------------------------
# 第三轮评审修复：map/loop 部分派发对账、定义行锁、工作流取消协同
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_map_partial_dispatch_parent_waiting_task_reconcilable_not_submitted(
    file_sessions: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = file_sessions.primary
    concurrent = file_sessions.concurrent
    project_env = await _seed_file_project_env(primary)

    async def fake_resolve_map_items(db, *, over, run, node_states):
        return [{"ligand": "a"}, {"ligand": "b"}]

    monkeypatch.setattr(
        map_scheduler_module, "resolve_map_items", fake_resolve_map_items
    )
    job = await _prepare_bound_job(
        primary,
        project_env,
        slug="dev07-map-partial",
        business_key="dev07-map-partial",
        nodes_factory=_map_nodes_factory,
        edges_factory=_map_edges_factory,
    )
    binding = await _bind_and_commit(primary, job)

    async def on_first_commit() -> None:
        await _commit_concurrent_action(
            concurrent,
            action="cancel",
            job=job,
            workflow_run_id=binding.workflow_run_id,
        )

    calls, scheduler = _make_committing_scheduler(on_first_commit=on_first_commit)
    run = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    assert len(calls) == 1
    assert calls[0].params["workflow_node_id"] == "dock_map[0]"
    stored_run = (
        await primary.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    map_state = stored_run.node_states["dock_map"]
    # 部分派发后父节点必须可对账（waiting_task），不能回落 pending。
    assert map_state["status"] == "waiting_task"
    assert "dock_map[0]" in map_state["sub_tasks"]
    created_sub = map_state["sub_tasks"]["dock_map[0]"]
    assert created_sub["task_id"]
    assert stored_run.status == "waiting_task"
    tasks = (
        await primary.execute(
            select(Task)
            .where(Task.workflow_run_id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(tasks) == 1
    assert tasks[0].workflow_node_id == "dock_map[0]"

    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    assert intent.cancel_state == "requested"
    types = [event.type for event in await _events(primary, job.campaign_id)]
    assert "workflow.dispatched" not in types
    assert run.id == binding.workflow_run_id

    # 已派发子任务成功 + 剩余项被准入阻止：sync 能识别在途/成功子任务，
    # 但不会新派发，也不会把父节点改回 pending 或误标 intent submitted。
    tasks[0].status = TaskStatus.SUCCESS.value
    await primary.commit()
    sync_calls, fake_sync_schedule = _make_fake_scheduler()
    synced = await sync_workflow_run(
        primary,
        current_user=job.owner,
        run_id=binding.workflow_run_id,
        schedule_task_fn=fake_sync_schedule,
    )
    assert sync_calls == []
    assert synced.status == "waiting_task"
    synced_map = synced.node_states["dock_map"]
    assert synced_map["status"] == "waiting_task"
    assert synced_map["sub_tasks"]["dock_map[0]"]["status"] == "success"
    assert synced_map["map_completed"] == 1
    assert (
        await _count(
            primary, Task, Task.workflow_run_id == binding.workflow_run_id
        )
        == 1
    )
    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    assert intent.cancel_state == "requested"
    types = [event.type for event in await _events(primary, job.campaign_id)]
    assert "workflow.dispatched" not in types

    again_calls, fake_again = _make_fake_scheduler()
    again = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=fake_again,
    )
    assert again_calls == []
    assert again.status == "waiting_task"


@pytest.mark.asyncio
async def test_loop_partial_dispatch_parent_waiting_task_not_submitted(
    file_sessions: SimpleNamespace,
) -> None:
    primary = file_sessions.primary
    concurrent = file_sessions.concurrent
    project_env = await _seed_file_project_env(primary)
    job = await _prepare_bound_job(
        primary,
        project_env,
        slug="dev07-loop-partial",
        business_key="dev07-loop-partial",
        nodes_factory=_loop_nodes_factory,
        edges_factory=_loop_edges_factory,
    )
    binding = await _bind_and_commit(primary, job)

    async def on_first_commit() -> None:
        await _commit_concurrent_action(
            concurrent,
            action="cancel",
            job=job,
            workflow_run_id=binding.workflow_run_id,
        )

    calls, scheduler = _make_committing_scheduler(on_first_commit=on_first_commit)
    run = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    assert len(calls) == 1
    assert calls[0].params["workflow_node_id"] == "md_loop/step_a[1]"
    stored_run = (
        await primary.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    loop_state = stored_run.node_states["md_loop"]
    assert loop_state["status"] == "waiting_task"
    assert "step_a" in loop_state["loop_body_states"]
    assert loop_state["loop_body_states"]["step_a"]["task_id"]
    assert stored_run.status == "waiting_task"
    assert (
        await _count(
            primary, Task, Task.workflow_run_id == binding.workflow_run_id
        )
        == 1
    )
    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    assert intent.cancel_state == "requested"
    types = [event.type for event in await _events(primary, job.campaign_id)]
    assert "workflow.dispatched" not in types
    assert run.id == binding.workflow_run_id


@pytest.mark.asyncio
async def test_definition_lock_order_covers_bind_and_dispatch_admission(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-lock-order", business_key="dev07-lock-order"
    )
    order: list[str] = []
    original_campaign = bridge._lock_campaign
    original_grant = bridge._lock_grant
    original_intent = bridge._lock_intent
    original_definition = bridge._lock_definition_record

    async def record_campaign(db, campaign_id):
        order.append("campaign")
        return await original_campaign(db, campaign_id)

    async def record_grant(db, *, grant_id, campaign_id):
        order.append("grant")
        return await original_grant(db, grant_id=grant_id, campaign_id=campaign_id)

    async def record_intent(db, intent_id):
        order.append("intent")
        return await original_intent(db, intent_id)

    async def record_definition(db, definition_id):
        order.append("definition")
        return await original_definition(db, definition_id)

    monkeypatch.setattr(bridge, "_lock_campaign", record_campaign)
    monkeypatch.setattr(bridge, "_lock_grant", record_grant)
    monkeypatch.setattr(bridge, "_lock_intent", record_intent)
    monkeypatch.setattr(bridge, "_lock_definition_record", record_definition)

    binding = await bind_intent(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        workflow_definition_id=job.definition_id,
        data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
    )
    assert binding.metadata["replayed"] is False
    assert order == ["campaign", "grant", "intent", "definition"]
    await db_session.commit()

    order.clear()
    admission = await bridge.research_dispatch_admission(
        db_session, intent_id=job.intent_id, lock=True
    )
    assert admission is not None and admission.allowed is True
    assert order == ["campaign", "grant", "intent", "definition"]


@pytest.mark.asyncio
async def test_definition_update_mid_dispatch_rejects_remaining_nodes(
    file_sessions: SimpleNamespace,
) -> None:
    primary = file_sessions.primary
    concurrent = file_sessions.concurrent
    project_env = await _seed_file_project_env(primary)
    job = await _prepare_bound_job(
        primary,
        project_env,
        slug="dev07-def-race",
        business_key="dev07-def-race",
        two_tool_nodes=True,
    )
    binding = await _bind_and_commit(primary, job)

    async def on_first_commit() -> None:
        definition = (
            await concurrent.execute(
                select(WorkflowDefinition)
                .where(WorkflowDefinition.id == job.definition_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        changed_nodes = [dict(node) for node in definition.nodes]
        changed_nodes[1] = {**changed_nodes[1], "params": {"device": "gpu"}}
        definition.nodes = changed_nodes
        await concurrent.commit()

    calls, scheduler = _make_committing_scheduler(on_first_commit=on_first_commit)
    run = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    assert len(calls) == 1
    assert calls[0].params["workflow_node_id"] == "screen"
    stored_run = (
        await primary.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored_run.status == "waiting_task"
    assert stored_run.node_states["screen"]["status"] == "waiting_task"
    assert stored_run.node_states["dock"]["status"] == "pending"
    assert (
        await _count(
            primary, Task, Task.workflow_run_id == binding.workflow_run_id
        )
        == 1
    )
    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    types = [event.type for event in await _events(primary, job.campaign_id)]
    assert "workflow.bound" in types
    assert "workflow.dispatched" not in types
    assert run.status == "waiting_task"

    # 定义已更新导致摘要漂移：重放绑定必须拒绝并提示重新预演。
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as drift:
        await bind_intent(
            primary,
            intent_id=job.intent_id,
            current_user=job.owner,
            workflow_definition_id=job.definition_id,
            data=WorkflowRunCreate(input_files={"protein_pdb": job.input_file.id}),
        )
    assert drift.value.reason == bridge.REASON_BINDING_DRIFT


@pytest.mark.asyncio
async def test_workflow_cancel_api_coordinates_research_intent_and_is_idempotent(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    job = await _prepare_bound_job(
        db_session, project_env, slug="dev07-wf-cancel", business_key="dev07-wf-cancel"
    )
    binding = await _bind_and_commit(db_session, job)
    run_id = binding.workflow_run_id
    cancel_url = f"/api/v1/workflows/runs/{run_id}/cancel"

    first = await api_client.post(cancel_url, headers=_headers(OWNER_TOKEN))
    assert first.status_code == 200, first.text
    canceled = first.json()["data"]
    assert canceled["status"] == "canceled"
    assert canceled["node_states"]["screen"]["status"] == "canceled"

    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.cancel_state == "requested"
    assert intent.state == "bound"
    events = await _events(db_session, job.campaign_id)
    assert events[-1].type == "job.cancel_requested"
    assert events[-1].data["job_ref"] == run_id
    assert events[-1].data["intent_id"] == job.intent_id
    event_count = len(events)

    # 重复取消幂等：不改状态、不重复事件。
    repeat = await api_client.post(cancel_url, headers=_headers(OWNER_TOKEN))
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["data"]["status"] == "canceled"
    assert len(await _events(db_session, job.campaign_id)) == event_count

    # 取消后 dispatch 不新调度、不覆盖 canceled、不误标 submitted。
    calls, fake_schedule = _make_fake_scheduler()
    run = await dispatch_after_commit(
        db_session,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=fake_schedule,
    )
    assert calls == []
    assert run.status == "canceled"
    assert run.node_states["screen"]["status"] == "canceled"
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.state == "bound"
    assert intent.cancel_state == "requested"
    types = [event.type for event in await _events(db_session, job.campaign_id)]
    assert "workflow.dispatched" not in types
    assert len(await _events(db_session, job.campaign_id)) == event_count

    # 取消后 sync 不把 canceled 节点覆盖回 waiting_task，也不新派发。
    sync_calls, fake_sync_schedule = _make_fake_scheduler()
    synced = await sync_workflow_run(
        db_session,
        current_user=job.owner,
        run_id=run_id,
        schedule_task_fn=fake_sync_schedule,
    )
    assert sync_calls == []
    assert synced.status == "canceled"
    assert synced.node_states["screen"]["status"] == "canceled"
    intent = await _reload_intent(db_session, job.intent_id)
    assert intent.state == "bound"
    assert intent.cancel_state == "requested"
    types = [event.type for event in await _events(db_session, job.campaign_id)]
    assert "workflow.dispatched" not in types


@pytest.mark.asyncio
async def test_workflow_cancel_race_with_dispatch_keeps_canceled_and_not_submitted(
    file_sessions: SimpleNamespace,
) -> None:
    primary = file_sessions.primary
    concurrent = file_sessions.concurrent
    project_env = await _seed_file_project_env(primary)
    job = await _prepare_bound_job(
        primary,
        project_env,
        slug="dev07-wf-cancel-race",
        business_key="dev07-wf-cancel-race",
        two_tool_nodes=True,
    )
    binding = await _bind_and_commit(primary, job)

    async def on_first_commit() -> None:
        await cancel_workflow_run(
            concurrent,
            current_user=job.owner,
            run_id=binding.workflow_run_id,
        )

    calls, scheduler = _make_committing_scheduler(on_first_commit=on_first_commit)
    run = await dispatch_after_commit(
        primary,
        intent_id=job.intent_id,
        current_user=job.owner,
        schedule_task_fn=scheduler,
    )

    assert len(calls) == 1
    stored_run = (
        await primary.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored_run.status == "canceled"
    assert stored_run.node_states["screen"]["status"] == "canceled"
    assert stored_run.node_states["dock"]["status"] == "canceled"
    assert run.status == "canceled"
    intent = await _reload_intent(primary, job.intent_id)
    assert intent.state == "bound"
    assert intent.cancel_state == "requested"
    types = [event.type for event in await _events(primary, job.campaign_id)]
    assert "job.cancel_requested" in types
    assert "workflow.dispatched" not in types
    tasks = (
        await primary.execute(
            select(Task)
            .where(Task.workflow_run_id == binding.workflow_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(tasks) == 1
    assert tasks[0].status == TaskStatus.CANCELED.value


@pytest.mark.asyncio
async def test_legacy_workflow_cancel_unaffected_by_research_coordination(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    owner = project_env.users["owner"]
    tool = await _create_tool(db_session, owner, slug="dev07-legacy-cancel")
    definition = await _create_workflow_definition(
        db_session, owner=owner, project_id=project_env.project_id, tool=tool
    )
    input_file = await _create_input_file(db_session, owner)
    calls, fake_schedule = _make_fake_scheduler()
    run = await create_workflow_run(
        db_session,
        current_user=owner,
        workflow_definition_id=str(definition.id),
        data=WorkflowRunCreate(input_files={"protein_pdb": input_file.id}),
        schedule_task_fn=fake_schedule,
    )
    assert len(calls) == 1
    canceled = await cancel_workflow_run(
        db_session, current_user=owner, run_id=str(run.id)
    )
    assert canceled.status == "canceled"
    assert canceled.node_states["screen"]["status"] == "canceled"
    assert await _count(db_session, ExecutionIntent) == 0
    assert await _count(db_session, CampaignEvent) == 0
