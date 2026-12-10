"""预测结果与审计项目归属（PR-2D / ADMET-05 / G3 / D-05 / D-08）。

覆盖四类契约：

1. **写入**：批量登记一次任务运行的指标集；跨项目的 ``task_id`` /
   ``candidate_id`` / ``target_id`` 必须 422，不能把 A 项目的结果挂到 B 项目；
2. **查询**：分页 + 任务 / 候选物 / 靶点 / 指标分组 / 指标编码 / 结论过滤；
3. **筛查**：血脑屏障（``BBB``）快捷过滤 + 任意指标区间 / 结论过滤 + 多键
   排序，每个候选物只取各指标的**最新**值；同项目里别人的 ``PRIVATE``
   分子不能被借预测结果带出来；
4. **清理与方言**：项目删除清掉预测结果；审计日志落 ``project_id`` 并可按
   其过滤；达梦 8 异步会话适配器上的完整往返；Alembic 升级 / 回滚 / 离线
   ``--sql``。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import create_engine, select, text, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.auth.dependencies import get_admin_user, get_current_user  # noqa: E402
from app.common.time import utcnow  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.dm8_async import (  # noqa: E402
    Dm8AsyncEngineAdapter,
    Dm8AsyncSessionAdapter,
)
from app.database.session import get_db  # noqa: E402
from app.logging.audit import AuditAction, AuditEvent, ResourceType  # noqa: E402
from app.main import app  # noqa: E402
from app.models.compounds import Candidate, Compound  # noqa: E402
from app.models.prediction_results import PredictionResult  # noqa: E402
from app.models.project_data_grants import CompoundProjectRef  # noqa: E402
from app.models.projects import Organization, Project, ProjectMember  # noqa: E402
from app.models.targets import Target  # noqa: E402
from app.models.tasks import Task, TaskStatus  # noqa: E402
from app.models.tools import Tool, ToolStatus, ToolVersion  # noqa: E402
from app.models.traceability import AuditLog  # noqa: E402
from app.models.users import User, UserRole, UserStatus  # noqa: E402
from app.services import prediction_results as prediction_service  # noqa: E402
from app.services.audit_sink import event_to_row  # noqa: E402

OWNER = "owner"
VIEWER = "viewer"
OUTSIDER = "outsider"
ADMIN = "admin"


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


async def _create_user(db: AsyncSession, email: str, role: str = UserRole.USER.value) -> User:
    user = User(
        email=email,
        password_hash="hashed-password",
        display_name=email.split("@")[0],
        role=role,
        status=UserStatus.ACTIVE.value,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest_asyncio.fixture
async def users(db_session: AsyncSession) -> dict[str, User]:
    return {
        OWNER: await _create_user(db_session, "owner@example.com"),
        VIEWER: await _create_user(db_session, "viewer@example.com"),
        OUTSIDER: await _create_user(db_session, "outsider@example.com"),
        ADMIN: await _create_user(db_session, "admin@example.com", UserRole.ADMIN.value),
    }


async def _create_project(
    db: AsyncSession,
    owner: User,
    *,
    name: str,
    slug: str,
    members: tuple[User, ...] = (),
) -> Project:
    organization = Organization(name=f"{name} org", slug=f"{slug}-org")
    db.add(organization)
    await db.flush()
    project = Project(
        organization_id=organization.id, created_by=owner.id, name=name, status="active"
    )
    db.add(project)
    await db.flush()
    db.add(ProjectMember(project_id=project.id, user_id=owner.id, role="owner"))
    for member in members:
        db.add(ProjectMember(project_id=project.id, user_id=member.id, role="viewer"))
    await db.commit()
    await db.refresh(project)
    return project


@pytest_asyncio.fixture
async def project(db_session: AsyncSession, users: dict[str, User]) -> Project:
    return await _create_project(
        db_session,
        users[OWNER],
        name="EGFR",
        slug="egfr",
        members=(users[VIEWER],),
    )


@pytest_asyncio.fixture
async def other_project(db_session: AsyncSession, users: dict[str, User]) -> Project:
    return await _create_project(
        db_session, users[OWNER], name="KRAS", slug="kras"
    )


@pytest_asyncio.fixture
async def tool(db_session: AsyncSession, users: dict[str, User]) -> Tool:
    tool = Tool(
        owner_id=users[OWNER].id,
        name="Prediction Tool",
        slug="prediction-tool",
        category="admet",
        status=ToolStatus.PUBLISHED.value,
        is_public=True,
        gpu_required=False,
    )
    db_session.add(tool)
    await db_session.flush()
    version = ToolVersion(
        tool_id=tool.id, version="1.0.0", config={"type": "python_script"}, is_active=True
    )
    db_session.add(version)
    await db_session.flush()
    tool.current_version_id = version.id
    await db_session.commit()
    await db_session.refresh(tool)
    return tool


async def _create_task(
    db: AsyncSession, *, owner: User, project: Project, tool: Tool, name: str = "task"
) -> Task:
    task = Task(
        user_id=owner.id,
        project_id=project.id,
        tool_id=tool.id,
        tool_version_id=tool.current_version_id,
        status=TaskStatus.SUCCESS.value,
        priority="normal",
        progress=1.0,
        name=name,
        extra_data={},
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


@pytest_asyncio.fixture
async def task(
    db_session: AsyncSession, users: dict[str, User], project: Project, tool: Tool
) -> Task:
    return await _create_task(
        db_session, owner=users[OWNER], project=project, tool=tool, name="egfr-predict"
    )


@pytest_asyncio.fixture
async def other_task(
    db_session: AsyncSession,
    users: dict[str, User],
    other_project: Project,
    tool: Tool,
) -> Task:
    return await _create_task(
        db_session,
        owner=users[OWNER],
        project=other_project,
        tool=tool,
        name="kras-predict",
    )


async def _create_target(db: AsyncSession, *, owner: User, project: Project, name: str) -> Target:
    target = Target(project_id=project.id, created_by=owner.id, name=name)
    db.add(target)
    await db.commit()
    await db.refresh(target)
    return target


@pytest_asyncio.fixture
async def target(db_session: AsyncSession, users: dict[str, User], project: Project) -> Target:
    return await _create_target(
        db_session, owner=users[OWNER], project=project, name="EGFR kinase"
    )


@pytest_asyncio.fixture
async def other_target(
    db_session: AsyncSession, users: dict[str, User], other_project: Project
) -> Target:
    return await _create_target(
        db_session, owner=users[OWNER], project=other_project, name="KRAS G12C"
    )


async def _create_candidate(
    db: AsyncSession,
    *,
    owner: User,
    project: Project,
    smiles: str,
    inchikey: str,
    name: str,
) -> Candidate:
    compound = Compound(
        created_by=owner.id,
        name=name,
        inchikey=inchikey,
        canonical_smiles=smiles,
        props={},
    )
    db.add(compound)
    await db.flush()
    candidate = Candidate(
        project_id=project.id,
        created_by=owner.id,
        candidate_type="SMALL_MOLECULE",
        compound_id=compound.id,
        name=name,
    )
    db.add(candidate)
    await db.commit()
    await db.refresh(candidate)
    return candidate


@pytest_asyncio.fixture
async def candidates(
    db_session: AsyncSession, users: dict[str, User], project: Project
) -> list[Candidate]:
    return [
        await _create_candidate(
            db_session,
            owner=users[OWNER],
            project=project,
            smiles="CCO",
            inchikey="LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
            name="ethanol",
        ),
        await _create_candidate(
            db_session,
            owner=users[OWNER],
            project=project,
            smiles="c1ccccc1",
            inchikey="UHOVQNZJYSORNB-UHFFFAOYSA-N",
            name="benzene",
        ),
        await _create_candidate(
            db_session,
            owner=users[OWNER],
            project=project,
            smiles="CCN",
            inchikey="QUSNBJAOOMFDIB-UHFFFAOYSA-N",
            name="ethylamine",
        ),
    ]


@pytest_asyncio.fixture
async def other_candidate(
    db_session: AsyncSession, users: dict[str, User], other_project: Project
) -> Candidate:
    return await _create_candidate(
        db_session,
        owner=users[OWNER],
        project=other_project,
        smiles="CCCl",
        inchikey="HRYZWHHZPQKTII-UHFFFAOYSA-N",
        name="ethyl-chloride",
    )


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        if token in users:
            return users[token]
        raise HTTPException(status_code=401, detail="未提供认证凭证")

    async def override_get_admin_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        if token == ADMIN:
            return users[ADMIN]
        raise HTTPException(status_code=403, detail="需要管理员权限")

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_admin_user] = override_get_admin_user
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.clear()


def _headers(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user}"}


def _metric(
    group: str,
    code: str,
    value: float | None = None,
    *,
    verdict: str | None = None,
    text: str | None = None,
    unit: str | None = None,
) -> dict:
    payload: dict = {"metric_group": group, "metric_code": code}
    if value is not None:
        payload["metric_value"] = value
    if text is not None:
        payload["value_text"] = text
    if verdict is not None:
        payload["verdict"] = verdict
    if unit is not None:
        payload["unit"] = unit
    return payload


async def _post_batch(
    client: httpx.AsyncClient,
    project_id: str,
    *,
    task_id: str,
    metrics: list[dict],
    candidate_id: str | None = None,
    target_id: str | None = None,
    user: str = OWNER,
) -> httpx.Response:
    payload: dict = {"task_id": task_id, "metrics": metrics}
    if candidate_id:
        payload["candidate_id"] = candidate_id
    if target_id:
        payload["target_id"] = target_id
    return await client.post(
        f"/api/v1/projects/{project_id}/prediction-results:batch",
        headers=_headers(user),
        json=payload,
    )


# ---------------------------------------------------------------------------
# 写入 + 查询
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_and_list_prediction_results(
    api_client: httpx.AsyncClient,
    project: Project,
    task: Task,
    target: Target,
    candidates: list[Candidate],
) -> None:
    response = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=candidates[0].id,
        target_id=target.id,
        metrics=[
            _metric("ADMET", "BBB", 0.91, verdict="GOOD", unit="probability"),
            _metric("PHYSICOCHEMICAL", "LOGP", 2.3),
            _metric("PHYSICOCHEMICAL", "TPSA", 61.2, unit="Å²"),
            _metric("AFFINITY", "BINDING_AFFINITY", -8.5, unit="kcal/mol"),
        ],
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["recorded_count"] == 4
    assert {item["metric_code"] for item in data["items"]} == {
        "BBB",
        "LOGP",
        "TPSA",
        "BINDING_AFFINITY",
    }
    assert data["items"][0]["metric_value"] is not None

    # 指标分组过滤
    admets = await api_client.get(
        f"/api/v1/projects/{project.id}/prediction-results",
        headers=_headers(VIEWER),
        params={"metric_group": "admet"},
    )
    assert admets.status_code == 200, admets.text
    body = admets.json()["data"]
    assert body["total"] == 1
    assert body["items"][0]["metric_code"] == "BBB"
    assert body["items"][0]["project_id"] == project.id

    # 结论过滤
    good = await api_client.get(
        f"/api/v1/projects/{project.id}/prediction-results",
        headers=_headers(OWNER),
        params={"verdict": "good"},
    )
    assert good.json()["data"]["total"] == 1

    # 指标编码过滤
    physchem = await api_client.get(
        f"/api/v1/projects/{project.id}/prediction-results",
        headers=_headers(OWNER),
        params={"metric_code": "logp"},
    )
    assert physchem.json()["data"]["total"] == 1

    # 非项目成员看不到
    denied = await api_client.get(
        f"/api/v1/projects/{project.id}/prediction-results",
        headers=_headers(OUTSIDER),
    )
    assert denied.status_code == 404

    # 只读成员不能写入
    forbidden = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        metrics=[_metric("ADMET", "BBB", 0.1)],
        user=VIEWER,
    )
    assert forbidden.status_code == 403


@pytest.mark.asyncio
async def test_batch_rejects_cross_project_references(
    api_client: httpx.AsyncClient,
    project: Project,
    task: Task,
    other_task: Task,
    other_candidate: Candidate,
    other_target: Target,
) -> None:
    foreign_task = await _post_batch(
        api_client,
        project.id,
        task_id=other_task.id,
        metrics=[_metric("ADMET", "BBB", 0.5)],
    )
    assert foreign_task.status_code == 422

    foreign_candidate = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=other_candidate.id,
        metrics=[_metric("ADMET", "BBB", 0.5)],
    )
    assert foreign_candidate.status_code == 422

    foreign_target = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        target_id=other_target.id,
        metrics=[_metric("ADMET", "BBB", 0.5)],
    )
    assert foreign_target.status_code == 422

    # 校验失败不应留下半截数据
    result = await api_client.get(
        f"/api/v1/projects/{project.id}/prediction-results",
        headers=_headers(OWNER),
    )
    assert result.json()["data"]["total"] == 0


# ---------------------------------------------------------------------------
# 筛查 / 排序
# ---------------------------------------------------------------------------


async def _seed_screen_data(
    client: httpx.AsyncClient,
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    first, second, third = candidates
    for candidate, metrics in (
        (
            first,
            [
                _metric("ADMET", "BBB", 0.90, verdict="GOOD"),
                _metric("PHYSICOCHEMICAL", "LOGP", 2.0),
                _metric("PHYSICOCHEMICAL", "LOGD", 1.8),
                _metric("PHYSICOCHEMICAL", "TPSA", 60.0),
            ],
        ),
        (
            second,
            [
                _metric("ADMET", "BBB", 0.40, verdict="POOR"),
                _metric("PHYSICOCHEMICAL", "LOGP", 5.5),
                _metric("PHYSICOCHEMICAL", "LOGD", 4.9),
                _metric("PHYSICOCHEMICAL", "TPSA", 120.0),
            ],
        ),
        (
            third,
            [
                _metric("ADMET", "BBB", 0.75, verdict="MODERATE"),
                _metric("PHYSICOCHEMICAL", "LOGP", 1.0),
                _metric("PHYSICOCHEMICAL", "LOGD", 0.8),
                _metric("PHYSICOCHEMICAL", "TPSA", 80.0),
            ],
        ),
    ):
        response = await _post_batch(
            client,
            project.id,
            task_id=task.id,
            candidate_id=candidate.id,
            metrics=metrics,
        )
        assert response.status_code == 200, response.text


async def _screen(client: httpx.AsyncClient, project_id: str, payload: dict) -> dict:
    response = await client.post(
        f"/api/v1/projects/{project_id}/prediction-results:screen",
        headers=_headers(OWNER),
        json=payload,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.asyncio
async def test_screen_filters_and_ranks_multi_metric(
    api_client: httpx.AsyncClient,
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    await _seed_screen_data(api_client, project, task, candidates)
    first, second, third = candidates

    # BBB 最小值 + logP 上限 + 按 BBB 倒序：只剩 c1(0.90) 和 c3(0.75)
    screened = await _screen(
        api_client,
        project.id,
        {
            "task_id": task.id,
            "bbb_min": 0.70,
            "metric_filters": [{"metric_code": "LOGP", "max": 3.0}],
            "sort": [{"metric_code": "BBB", "direction": "desc"}],
        },
    )
    assert screened["total"] == 2
    assert [item["candidate_id"] for item in screened["items"]] == [
        first.id,
        third.id,
    ]
    assert [item["rank"] for item in screened["items"]] == [1, 2]
    assert screened["items"][0]["values"]["BBB"] == pytest.approx(0.90)
    assert screened["items"][0]["bbb"]["verdict"] == "GOOD"

    # BBB 结论快捷过滤
    good_only = await _screen(
        api_client, project.id, {"bbb_verdicts": ["GOOD"]}
    )
    assert good_only["total"] == 1
    assert good_only["items"][0]["candidate_id"] == first.id

    # 多键排序：先按 logD 升序，再按 TPSA 降序
    ranked = await _screen(
        api_client,
        project.id,
        {
            "sort": [
                {"metric_code": "LOGD", "direction": "asc"},
                {"metric_code": "TPSA", "direction": "desc"},
            ]
        },
    )
    assert [item["candidate_id"] for item in ranked["items"]] == [
        third.id,
        first.id,
        second.id,
    ]

    # 分组过滤：只让 ADMET 指标参与排序/过滤时，缺少 BBB 的候选物不出现
    admets = await _screen(
        api_client,
        project.id,
        {"metric_group": "AFFINITY", "metric_filters": [{"metric_code": "BBB", "min": 0.0}]},
    )
    assert admets["total"] == 0

    # 分页窗口仍返回全局排名
    window = await _screen(
        api_client,
        project.id,
        {
            "sort": [{"metric_code": "LOGP", "direction": "asc"}],
            "limit": 1,
            "offset": 1,
        },
    )
    assert window["total"] == 3
    assert len(window["items"]) == 1
    assert window["items"][0]["candidate_id"] == first.id
    assert window["items"][0]["rank"] == 2
    assert second.id not in [item["candidate_id"] for item in window["items"]]


@pytest.mark.asyncio
async def test_screen_uses_latest_metric_per_candidate(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    await _seed_screen_data(api_client, project, task, candidates)
    first = candidates[0]

    # 把首批数据压到一天前，确保「最新」由时间而不是随机 result_id 决定
    await db_session.execute(
        sa_update(PredictionResult)
        .where(PredictionResult.project_id == project.id)
        .values(created_at=utcnow() - timedelta(days=1))
    )
    await db_session.commit()

    # 重跑任务：c1 的 BBB 降到 0.10，logP 升到 4.0
    rerun = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=first.id,
        metrics=[
            _metric("ADMET", "BBB", 0.10, verdict="POOR"),
            _metric("PHYSICOCHEMICAL", "LOGP", 4.0),
        ],
    )
    assert rerun.status_code == 200, rerun.text

    screened = await _screen(
        api_client,
        project.id,
        {"bbb_min": 0.70, "sort": [{"metric_code": "LOGP", "direction": "asc"}]},
    )
    # c1 不再满足 BBB 门槛（旧值 0.90 不能把它捞回来）
    assert [item["candidate_id"] for item in screened["items"]] == [candidates[2].id]
    assert screened["total"] == 1

    ranked = await _screen(
        api_client,
        project.id,
        {"sort": [{"metric_code": "LOGP", "direction": "desc"}]},
    )
    # 最新 logP 覆盖旧值：c1 从 2.0 变成 4.0，排在 c2(5.5) 之后、c3(1.0) 之前
    assert [item["candidate_id"] for item in ranked["items"]] == [
        candidates[1].id,
        first.id,
        candidates[2].id,
    ]


@pytest.mark.asyncio
async def test_screen_window_dedup_across_multiple_versions(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    """库内 ROW_NUMBER() 取最新：多版本按 created_at DESC 取第一条，
    created_at 相同时按 result_id DESC 决胜；历史行仍完整保留。"""
    await _seed_screen_data(api_client, project, task, candidates)
    first, _second, third = candidates

    # v1：全部基线数据压到三天前
    await db_session.execute(
        sa_update(PredictionResult)
        .where(PredictionResult.project_id == project.id)
        .values(created_at=utcnow() - timedelta(days=3))
    )
    await db_session.commit()

    # v2：c1 BBB 降到 0.20，压到两天前
    v2 = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=first.id,
        metrics=[_metric("ADMET", "BBB", 0.20, verdict="POOR")],
    )
    assert v2.status_code == 200, v2.text
    await db_session.execute(
        sa_update(PredictionResult)
        .where(
            PredictionResult.project_id == project.id,
            PredictionResult.created_at > utcnow() - timedelta(hours=1),
        )
        .values(created_at=utcnow() - timedelta(days=2))
    )
    await db_session.commit()

    # v3：c1 BBB 回升到 0.85（最新）
    v3 = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=first.id,
        metrics=[_metric("ADMET", "BBB", 0.85, verdict="GOOD")],
    )
    assert v3.status_code == 200, v3.text

    history = (
        await db_session.execute(
            select(PredictionResult.result_id).where(
                PredictionResult.candidate_id == first.id,
                PredictionResult.metric_code == "BBB",
            )
        )
    ).all()
    assert len(history) == 3  # 取最新只影响查询，不删历史

    screened = await _screen(
        api_client,
        project.id,
        {"bbb_min": 0.80, "sort": [{"metric_code": "LOGP", "direction": "asc"}]},
    )
    # c1 最新 0.85 命中；v1 的 0.90、v2 的 0.20 都不参与判定；c2(0.40)、c3(0.75) 不满足
    assert [item["candidate_id"] for item in screened["items"]] == [first.id]
    assert screened["total"] == 1

    # created_at 并列：c3 连写两版 BBB，强制同一时间戳，由 result_id DESC 决胜
    for value in (0.95, 0.10):
        response = await _post_batch(
            api_client,
            project.id,
            task_id=task.id,
            candidate_id=third.id,
            metrics=[_metric("ADMET", "BBB", value)],
        )
        assert response.status_code == 200, response.text
    tie_filter = (
        PredictionResult.candidate_id == third.id,
        PredictionResult.metric_code == "BBB",
        PredictionResult.created_at > utcnow() - timedelta(hours=1),
    )
    await db_session.execute(
        sa_update(PredictionResult)
        .where(*tie_filter)
        .values(created_at=utcnow() + timedelta(minutes=1))
    )
    await db_session.commit()
    tied = (
        await db_session.execute(
            select(PredictionResult.result_id, PredictionResult.metric_value).where(
                PredictionResult.candidate_id == third.id,
                PredictionResult.metric_code == "BBB",
                PredictionResult.created_at > utcnow(),
            )
        )
    ).all()
    assert len(tied) == 2
    winner = max(tied, key=lambda row: str(row.result_id))

    tie_screen = await _screen(
        api_client,
        project.id,
        {"bbb_min": 0.92, "sort": [{"metric_code": "LOGP", "direction": "asc"}]},
    )
    expected = [third.id] if Decimal(str(winner.metric_value)) >= Decimal("0.92") else []
    assert [item["candidate_id"] for item in tie_screen["items"]] == expected
    assert tie_screen["total"] == len(expected)


@pytest.mark.asyncio
async def test_screen_hides_foreign_private_compounds(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    users: dict[str, User],
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    secret = candidates[0]
    db_session.add(
        CompoundProjectRef(
            project_id=project.id,
            compound_id=secret.compound_id,
            owner_user_id=users[OWNER].id,
            visibility="PRIVATE",
        )
    )
    await db_session.commit()

    await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=secret.id,
        metrics=[_metric("ADMET", "BBB", 0.95, verdict="GOOD")],
    )

    # 非管理员、且不是 PRIVATE 引用所有者：看不到这个候选物
    viewer_response = await api_client.post(
        f"/api/v1/projects/{project.id}/prediction-results:screen",
        headers=_headers(VIEWER),
        json={"bbb_min": 0.5},
    )
    assert viewer_response.status_code == 200, viewer_response.text
    assert viewer_response.json()["data"]["total"] == 0

    # 引用所有者本人仍然可见
    owner_response = await api_client.post(
        f"/api/v1/projects/{project.id}/prediction-results:screen",
        headers=_headers(OWNER),
        json={"bbb_min": 0.5},
    )
    assert owner_response.json()["data"]["total"] == 1
    assert (
        owner_response.json()["data"]["items"][0]["candidate_id"] == secret.id
    )

    # 平台管理员不受 PRIVATE 遮挡
    admin_response = await api_client.post(
        f"/api/v1/projects/{project.id}/prediction-results:screen",
        headers=_headers(ADMIN),
        json={"bbb_min": 0.5},
    )
    assert admin_response.json()["data"]["total"] == 1


# ---------------------------------------------------------------------------
# 审计日志项目归属
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_log_project_id_persisted_and_filtered(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    other_project: Project,
) -> None:
    event = AuditEvent(
        action=AuditAction.CREATE,
        resource_type=ResourceType.PROJECT,
        resource_id=project.id,
        resource_name="EGFR",
        extra={"project_id": project.id},
    )
    row = event_to_row(event)
    assert row["project_id"] == project.id

    no_project = event_to_row(
        AuditEvent(action=AuditAction.READ, resource_type=ResourceType.SYSTEM)
    )
    assert no_project["project_id"] is None

    # 项目自身的事件没有单独传 project_id 时，用 resource_id 兜底；
    # 上下文里显式给了 project_id（changes / extra）则以显式值为准。
    inferred = event_to_row(
        AuditEvent(
            action=AuditAction.UPDATE,
            resource_type=ResourceType.PROJECT,
            resource_id=project.id,
            resource_name="EGFR",
        )
    )
    assert inferred["project_id"] == project.id
    explicit = event_to_row(
        AuditEvent(
            action=AuditAction.UPDATE,
            resource_type=ResourceType.PROJECT,
            resource_id=project.id,
            changes={"project_id": other_project.id},
        )
    )
    assert explicit["project_id"] == other_project.id

    db_session.add(AuditLog(**row))
    db_session.add(
        AuditLog(
            **event_to_row(
                AuditEvent(
                    action=AuditAction.CREATE,
                    resource_type=ResourceType.PROJECT,
                    resource_id=other_project.id,
                    resource_name="KRAS",
                    extra={"project_id": other_project.id},
                )
            )
        )
    )
    await db_session.commit()

    response = await api_client.get(
        "/api/v1/admin/audit-logs",
        headers=_headers(ADMIN),
        params={"project_id": project.id},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["project_id"] == project.id
    assert data["items"][0]["resource_id"] == project.id


# ---------------------------------------------------------------------------
# 项目删除清理
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_project_cleans_prediction_results(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    response = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=candidates[0].id,
        metrics=[
            _metric("ADMET", "BBB", 0.8, verdict="GOOD"),
            _metric("PHYSICOCHEMICAL", "LOGP", 1.2),
        ],
    )
    assert response.status_code == 200, response.text

    deleted = await api_client.delete(
        f"/api/v1/projects/{project.id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200, deleted.text

    remaining = (
        await db_session.execute(
            select(PredictionResult).where(PredictionResult.project_id == project.id)
        )
    ).scalars().all()
    assert remaining == []
    # 任务存活（tasks.project_id 是 SET NULL），预测结果先于候选物清理
    tasks = (await db_session.execute(select(Task).where(Task.id == task.id))).scalars().all()
    assert len(tasks) == 1
    await db_session.refresh(tasks[0])
    assert tasks[0].project_id is None


@pytest.mark.asyncio
async def test_delete_task_cleans_prediction_results(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    """删任务前先清掉按 ``task_id`` 引用的预测结果（FK 无 ON DELETE CASCADE）。"""
    response = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=candidates[0].id,
        metrics=[
            _metric("ADMET", "BBB", 0.8, verdict="GOOD"),
            _metric("PHYSICOCHEMICAL", "LOGP", 1.2),
        ],
    )
    assert response.status_code == 200, response.text

    deleted = await api_client.delete(
        f"/api/v1/tasks/{task.id}", headers=_headers(ADMIN)
    )
    assert deleted.status_code == 200, deleted.text

    remaining = (
        await db_session.execute(
            select(PredictionResult).where(PredictionResult.task_id == task.id)
        )
    ).scalars().all()
    assert remaining == []
    tasks = (await db_session.execute(select(Task).where(Task.id == task.id))).scalars().all()
    assert tasks == []


@pytest.mark.asyncio
async def test_delete_target_cleans_prediction_results(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    task: Task,
    target: Target,
    candidates: list[Candidate],
) -> None:
    """删靶点前先清掉按 ``target_id`` 引用的预测结果。"""
    response = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=candidates[0].id,
        target_id=target.id,
        metrics=[_metric("AFFINITY", "BINDING_AFFINITY", -8.5, unit="kcal/mol")],
    )
    assert response.status_code == 200, response.text

    deleted = await api_client.delete(
        f"/api/v1/targets/{target.id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200, deleted.text

    remaining = (
        await db_session.execute(
            select(PredictionResult).where(PredictionResult.target_id == target.id)
        )
    ).scalars().all()
    assert remaining == []
    targets = (
        await db_session.execute(select(Target).where(Target.id == target.id))
    ).scalars().all()
    assert targets == []


@pytest.mark.asyncio
async def test_list_hides_foreign_private_compound_metrics(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    users: dict[str, User],
    project: Project,
    task: Task,
    candidates: list[Candidate],
) -> None:
    """列表与筛查同口径：别人的 PRIVATE 分子对应指标不出现，任务级指标保留。"""
    secret = candidates[0]
    db_session.add(
        CompoundProjectRef(
            project_id=project.id,
            compound_id=secret.compound_id,
            owner_user_id=users[OWNER].id,
            visibility="PRIVATE",
        )
    )
    await db_session.commit()

    secret_post = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=secret.id,
        metrics=[_metric("ADMET", "BBB", 0.95, verdict="GOOD")],
    )
    assert secret_post.status_code == 200, secret_post.text
    public_post = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        candidate_id=candidates[1].id,
        metrics=[_metric("ADMET", "BBB", 0.60, verdict="MODERATE")],
    )
    assert public_post.status_code == 200, public_post.text
    # 任务级指标（无 candidate_id）不涉及分子结构，非管理员也应看到。
    task_post = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        metrics=[_metric("ADMET", "RUN_TIME", 12.5, unit="min")],
    )
    assert task_post.status_code == 200, task_post.text

    async def _list(user: str) -> list[dict]:
        response = await api_client.get(
            f"/api/v1/projects/{project.id}/prediction-results",
            headers=_headers(user),
            params={"page_size": 50},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    viewer_data = await _list(VIEWER)
    viewer_candidates = {
        item["candidate_id"] for item in viewer_data["items"] if item["candidate_id"]
    }
    assert viewer_data["total"] == 2
    assert secret.id not in viewer_candidates
    assert candidates[1].id in viewer_candidates
    assert any(item["candidate_id"] is None for item in viewer_data["items"])

    owner_data = await _list(OWNER)
    assert owner_data["total"] == 3
    assert secret.id in {item["candidate_id"] for item in owner_data["items"]}

    admin_data = await _list(ADMIN)
    assert admin_data["total"] == 3


# ---------------------------------------------------------------------------
# 入参校验：非有限值 / 越界 / 空 ID / 重复指标
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_rejects_non_finite_and_out_of_range_metric(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    task: Task,
) -> None:
    """NaN / Inf / 超出 ``DECIMAL(18, 6)`` 的指标值必须 422，不能落库。"""
    # httpx 的 json= 会拒绝 NaN，用原始 body 直接送到 Starlette 的 json.loads。
    nan_body = (
        '{"task_id": "%s", "metrics": [{"metric_group": "ADMET", '
        '"metric_code": "BBB", "metric_value": NaN}]}' % task.id
    )
    nan_response = await api_client.post(
        f"/api/v1/projects/{project.id}/prediction-results:batch",
        headers={**_headers(OWNER), "Content-Type": "application/json"},
        content=nan_body,
    )
    assert nan_response.status_code == 422, nan_response.text

    inf_response = await api_client.post(
        f"/api/v1/projects/{project.id}/prediction-results:batch",
        headers={**_headers(OWNER), "Content-Type": "application/json"},
        content=nan_body.replace("NaN", "Infinity"),
    )
    assert inf_response.status_code == 422, inf_response.text

    too_large = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        metrics=[_metric("ADMET", "BBB", 1e12)],
    )
    assert too_large.status_code == 422, too_large.text

    too_small = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        metrics=[_metric("ADMET", "BBB", -1e12)],
    )
    assert too_small.status_code == 422, too_small.text

    # 指数极端大的 Decimal 不能让 ``decimal.Overflow`` 逃出校验器变成 500。
    extreme_exponent = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        metrics=[_metric("ADMET", "BBB", "1e9999999999")],
    )
    assert extreme_exponent.status_code == 422, extreme_exponent.text

    bad_confidence = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        metrics=[
            {
                "metric_group": "ADMET",
                "metric_code": "BBB",
                "metric_value": 0.5,
                "confidence": 1.5,
            }
        ],
    )
    assert bad_confidence.status_code == 422, bad_confidence.text

    # 筛查过滤区间同样拒绝非有限值
    screen_response = await api_client.post(
        f"/api/v1/projects/{project.id}/prediction-results:screen",
        headers={**_headers(OWNER), "Content-Type": "application/json"},
        content='{"bbb_min": Infinity}',
    )
    assert screen_response.status_code == 422, screen_response.text

    stored = (
        await db_session.execute(
            select(PredictionResult).where(PredictionResult.task_id == task.id)
        )
    ).scalars().all()
    assert stored == []


def test_metric_value_serialization_keeps_boundary_precision() -> None:
    """``Numeric(18, 6)`` 边界值不能被 ``float`` 舍入成 ``1e12``。"""
    record = PredictionResult(
        result_id="prd_number_precision",
        task_id="task-1",
        project_id="project-1",
        metric_group="ADMET",
        metric_code="BBB",
        metric_value=Decimal("999999999999.999999"),
    )
    data = prediction_service.serialize_prediction_result(record)
    assert data["metric_value"] == "999999999999.999999"

    # 普通值仍输出 JSON number，保持既有接口兼容。
    record.metric_value = Decimal("12.5")
    data = prediction_service.serialize_prediction_result(record)
    assert data["metric_value"] == 12.5
    assert isinstance(data["metric_value"], float)


def test_screen_schema_preserves_decimal_filter_bounds() -> None:
    """筛查阈值用 ``Decimal`` 承接，不能先经过 float 丢掉末位差异。"""
    from app.schemas.prediction_results import PredictionScreenRequest

    request = PredictionScreenRequest(
        bbb_min="999999999999.999997",
        bbb_max="999999999999.999999",
        metric_filters=[
            {"metric_code": "LOGP", "min": "0.1", "max": "3.0"}
        ],
    )
    assert request.bbb_min == Decimal("999999999999.999997")
    assert request.bbb_max == Decimal("999999999999.999999")
    assert request.metric_filters[0].min == Decimal("0.1")
    assert request.metric_filters[0].max == Decimal("3.0")


def test_screen_filters_and_sort_compare_decimals_exactly() -> None:
    """``_metric_passes`` / ``_metric_sort_value`` 不得把 Decimal 转成 float。

    ``999999999999.999997/8/9`` 在 float64 下全部变成 ``1e12``；若用 float
    比较，边界过滤会放行本该拒绝的值，排序也会退化成按候选物 ID 的伪顺序。
    """
    from app.services.prediction_results import (
        _metric_passes,
        _metric_sort_value,
    )

    lower = SimpleNamespace(metric_value=Decimal("999999999999.999998"), verdict=None)
    higher = SimpleNamespace(metric_value=Decimal("999999999999.999999"), verdict=None)

    assert (
        _metric_passes(
            lower,
            minimum=Decimal("999999999999.999999"),
            maximum=None,
            verdicts=set(),
        )
        is False
    )
    assert (
        _metric_passes(
            lower,
            minimum=Decimal("999999999999.999997"),
            maximum=None,
            verdicts=set(),
        )
        is True
    )
    assert (
        _metric_passes(
            higher,
            minimum=None,
            maximum=Decimal("999999999999.999998"),
            verdicts=set(),
        )
        is False
    )

    # 升序 lower < higher；降序取负后 lower > higher。
    assert _metric_sort_value(lower, descending=False) < _metric_sort_value(
        higher, descending=False
    )
    assert _metric_sort_value(lower, descending=True) > _metric_sort_value(
        higher, descending=True
    )
    assert _metric_sort_value(None, descending=False) == (1, Decimal(0))


@pytest.mark.asyncio
async def test_batch_normalizes_blank_ids_and_rejects_duplicate_metrics(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    task: Task,
) -> None:
    normalized = await api_client.post(
        f"/api/v1/projects/{project.id}/prediction-results:batch",
        headers=_headers(OWNER),
        json={
            "task_id": task.id,
            "candidate_id": "",
            "target_id": "   ",
            "metrics": [
                {
                    "metric_group": "ADMET",
                    "metric_code": "BBB",
                    "metric_value": 0.7,
                    "model_id": "",
                }
            ],
        },
    )
    assert normalized.status_code == 200, normalized.text
    rows = (
        await db_session.execute(
            select(PredictionResult).where(PredictionResult.task_id == task.id)
        )
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].candidate_id is None
    assert rows[0].target_id is None
    assert rows[0].model_id is None

    duplicate = await _post_batch(
        api_client,
        project.id,
        task_id=task.id,
        metrics=[
            _metric("ADMET", "logp", 1.0),
            _metric("PHYSICOCHEMICAL", "LOGP", 2.0),
        ],
    )
    assert duplicate.status_code == 422, duplicate.text


# ---------------------------------------------------------------------------
# 达梦 8 异步会话适配器往返
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dm8_async_session_adapter_prediction_round_trip(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dm8_prediction.db"
    sync_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": True},
        poolclass=NullPool,
    )
    Base.metadata.create_all(
        sync_engine,
        tables=[
            Organization.__table__,
            User.__table__,
            Project.__table__,
            ProjectMember.__table__,
            Tool.__table__,
            ToolVersion.__table__,
            Task.__table__,
            Target.__table__,
            Compound.__table__,
            Candidate.__table__,
            CompoundProjectRef.__table__,
            PredictionResult.__table__,
        ],
    )
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    session_factory = async_sessionmaker(
        adapter,
        class_=Dm8AsyncSessionAdapter,
        expire_on_commit=False,
        autoflush=False,
    )
    owner = SimpleNamespace(id=OWNER, role=UserRole.USER.value)
    try:
        async with session_factory() as session:
            session.add(
                User(
                    id=OWNER,
                    email="owner@example.com",
                    username="owner",
                    role=UserRole.USER.value,
                    status=UserStatus.ACTIVE.value,
                )
            )
            organization = Organization(name="DM8 Prediction Lab", slug="dm8-prediction")
            session.add(organization)
            await session.flush()
            project = Project(
                organization_id=organization.id,
                created_by=OWNER,
                name="DM8 prediction program",
                status="active",
            )
            session.add(project)
            await session.flush()
            session.add(
                ProjectMember(project_id=project.id, user_id=OWNER, role="owner")
            )
            tool = Tool(
                owner_id=OWNER,
                name="DM8 Predict",
                slug="dm8-predict",
                category="admet",
                status=ToolStatus.PUBLISHED.value,
                is_public=True,
                gpu_required=False,
            )
            session.add(tool)
            await session.flush()
            version = ToolVersion(
                tool_id=tool.id,
                version="1.0.0",
                config={"type": "python_script"},
                is_active=True,
            )
            session.add(version)
            await session.flush()
            tool.current_version_id = version.id
            task = Task(
                user_id=OWNER,
                project_id=project.id,
                tool_id=tool.id,
                tool_version_id=version.id,
                status=TaskStatus.SUCCESS.value,
                priority="normal",
                progress=1.0,
                name="dm8-task",
                extra_data={},
            )
            compound = Compound(
                created_by=OWNER,
                name="dm8-ethanol",
                inchikey="LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
                canonical_smiles="CCO",
                props={},
            )
            session.add_all([task, compound])
            await session.flush()
            candidate = Candidate(
                project_id=project.id,
                created_by=OWNER,
                candidate_type="SMALL_MOLECULE",
                compound_id=compound.id,
                name="dm8-candidate",
            )
            session.add(candidate)
            await session.commit()

            data = _batch_schema(
                task_id=task.id,
                candidate_id=candidate.id,
                metrics=[
                    _metric("ADMET", "BBB", 0.88, verdict="GOOD"),
                    _metric("PHYSICOCHEMICAL", "LOGP", 1.9),
                ],
            )
            records = await prediction_service.record_prediction_results(
                session, project_id=project.id, data=data, user=owner
            )
            assert len(records) == 2

            listed, total = await prediction_service.list_prediction_results(
                session, project_id=project.id, user=owner
            )
            assert total == 2
            assert {item.metric_code for item in listed} == {"BBB", "LOGP"}

            items, matched = await prediction_service.screen_prediction_results(
                session,
                project_id=project.id,
                data=_screen_schema(bbb_min=0.5),
                user=owner,
            )
            assert matched == 1
            assert items[0]["values"]["BBB"] == pytest.approx(0.88)

            await session.execute(
                text("DELETE FROM prediction_result WHERE project_id = :pid"),
                {"pid": project.id},
            )
            await session.commit()
            _, remaining = await prediction_service.list_prediction_results(
                session, project_id=project.id, user=owner
            )
            assert remaining == 0
    finally:
        sync_engine.dispose()


def _batch_schema(**kwargs):
    from app.schemas.prediction_results import PredictionResultBatchCreate

    return PredictionResultBatchCreate(**kwargs)


def _screen_schema(**kwargs):
    from app.schemas.prediction_results import PredictionScreenRequest

    return PredictionScreenRequest(**kwargs)


# ---------------------------------------------------------------------------
# Alembic：升级 / 回滚 / 离线 --sql
# ---------------------------------------------------------------------------


def _run_alembic(
    *args: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )


def test_alembic_prediction_results_upgrade_downgrade_and_sql(tmp_path: Path) -> None:
    db_path = tmp_path / "prediction_migration.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "prediction_result" in tables
        audit_columns = {
            row[1]: row for row in conn.execute("PRAGMA table_info(audit_logs)")
        }
        assert "project_id" in audit_columns
        indexes = {
            row[1] for row in conn.execute("PRAGMA index_list('audit_logs')")
        }
        assert "ix_audit_logs_project_created" in indexes
        prediction_indexes = {
            row[1] for row in conn.execute("PRAGMA index_list('prediction_result')")
        }
        assert {
            "ix_prediction_result_project_created",
            "ix_prediction_result_task_created",
            "ix_prediction_result_project_metric",
            "ix_prediction_result_candidate_created",
        }.issubset(prediction_indexes)

    downgrade = _run_alembic("downgrade", "20261207_03", env=env)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout

    with sqlite3.connect(db_path) as conn:
        tables_after = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "prediction_result" not in tables_after
        audit_columns_after = {
            row[1] for row in conn.execute("PRAGMA table_info(audit_logs)")
        }
        assert "project_id" not in audit_columns_after

    offline = _run_alembic(
        "upgrade", "20261207_03:20261207_04", "--sql", env=env
    )
    assert offline.returncode == 0, offline.stderr or offline.stdout
    generated = offline.stdout
    assert "CREATE TABLE prediction_result" in generated
    assert "ALTER TABLE audit_logs ADD COLUMN project_id" in generated
    assert "ix_prediction_result_project_metric" in generated


def test_alembic_prediction_results_skips_missing_audit_logs_table(
    tmp_path: Path,
) -> None:
    """最小历史 schema 不含 audit_logs 时，upgrade/downgrade 应只处理 prediction_result 并安全跳过 audit_logs。"""
    db_path = tmp_path / "prediction_minimal_schema.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);
            INSERT INTO alembic_version (version_num) VALUES ('20261207_03');
            CREATE TABLE projects (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE tasks (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE candidates (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE targets (id VARCHAR(36) PRIMARY KEY);
            """
        )

    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "prediction_result" in tables
        assert "audit_logs" not in tables

    downgrade = _run_alembic("downgrade", "20261207_03", env=env)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout

    with sqlite3.connect(db_path) as conn:
        tables_after = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "prediction_result" not in tables_after
        assert "audit_logs" not in tables_after


def test_alembic_prediction_result_latest_index_upgrade_downgrade_and_sql(
    tmp_path: Path,
) -> None:
    """20261209_01：复合索引升级 / 回滚 / 幂等 / 离线 --sql。"""
    db_path = tmp_path / "prediction_latest_index.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    index_name = "ix_prediction_result_proj_cand_metric_created"
    index_columns = ["project_id", "candidate_id", "metric_code", "created_at"]
    legacy_indexes = {
        "ix_prediction_result_project_created",
        "ix_prediction_result_task_created",
        "ix_prediction_result_project_metric",
        "ix_prediction_result_candidate_created",
    }

    def _indexes() -> set[str]:
        with sqlite3.connect(db_path) as conn:
            return {
                row[1]
                for row in conn.execute("PRAGMA index_list('prediction_result')")
            }

    def _version() -> str | None:
        with sqlite3.connect(db_path) as conn:
            row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return row[0] if row else None

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert _version() == "20261210_01"
    assert index_name in _indexes()
    assert legacy_indexes.issubset(_indexes())
    with sqlite3.connect(db_path) as conn:
        columns = [
            row[2] for row in conn.execute(f"PRAGMA index_info('{index_name}')")
        ]
    assert columns == index_columns

    downgrade = _run_alembic("downgrade", "20261207_05", env=env)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert _version() == "20261207_05"
    assert index_name not in _indexes()
    assert legacy_indexes.issubset(_indexes())  # 回滚只删本迁移的索引

    # 幂等：索引已被人工建好时，在线 upgrade 应跳过而不是报错
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            f"CREATE INDEX {index_name} ON prediction_result "
            f"({', '.join(index_columns)})"
        )
    reupgrade = _run_alembic("upgrade", "head", env=env)
    assert reupgrade.returncode == 0, reupgrade.stderr or reupgrade.stdout
    assert _version() == "20261210_01"
    assert index_name in _indexes()

    offline_up = _run_alembic("upgrade", "20261207_05:20261209_01", "--sql", env=env)
    assert offline_up.returncode == 0, offline_up.stderr or offline_up.stdout
    assert (
        f"CREATE INDEX {index_name} ON prediction_result "
        f"({', '.join(index_columns)})"
    ) in offline_up.stdout

    offline_down = _run_alembic(
        "downgrade", "20261209_01:20261207_05", "--sql", env=env
    )
    assert offline_down.returncode == 0, offline_down.stderr or offline_down.stdout
    assert f"DROP INDEX {index_name}" in offline_down.stdout
