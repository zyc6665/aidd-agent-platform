"""智能体工作台后端测试。

覆盖：
- StreamModeParser 的 CHAT / PLAN / 裸 JSON 与分块边界；
- LLM 原生 reasoning_content 与内联 think 标签拆分；
- 老会话状态（RIPK1 黄金会话）规范化；
- 执行引擎的跳过、里程碑幂等、单步重跑与表格摘要；
- 工作台 API 的模型/工具、重命名、非阻塞消息、计划编辑、审批、停止与 SSE。
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent import context as context_mod
from app.agent import engine as engine_mod
from app.agent import llm as llm_mod
from app.agent import plan as plan_mod
from app.agent.models import AgentMessage, AgentSession
from app.api.v1 import agent as agent_api
from app.auth.dependencies import get_current_user, get_current_user_optional
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models import files as _files_models  # noqa: F401
from app.models import statistics as _statistics_models  # noqa: F401
from app.models.artifacts import Artifact, ArtifactVersion, ArtifactVersionFile
from app.models.files import File as FileModel
from app.models.projects import Organization, Project, ProjectMember
from app.models.tasks import Task
from app.models.targets import Protein, ProteinStructure, Target
from app.models.tools import Tool, ToolVersion
from app.models.users import User


# ---------------------------------------------------------------------------
# 测试数据库与 API 夹具
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db_env():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield SimpleNamespace(engine=engine, factory=session_factory)
    finally:
        await engine.dispose()


TOOL_SPECS = (
    {
        "slug": "boltz2-structure-prediction",
        "name": "Boltz2 结构预测",
        "category": "structure",
        "properties": {
            "sampling_steps": {
                "type": "integer",
                "title": "采样步数",
                "default": 50,
                "minimum": 1,
                "maximum": 1000,
            },
            "seed": {"type": "integer", "title": "随机种子", "default": 42},
        },
        "inputs": [],
        "outputs": [{"name": "structure", "type": "protein_structure@1"}],
    },
    {
        "slug": "pocket2mol-pocket-ligand-generation",
        "name": "Pocket2Mol",
        "category": "generation",
        "properties": {
            "n_samples": {
                "type": "integer",
                "title": "采样数量",
                "default": 20,
                "minimum": 1,
                "maximum": 500,
            },
            "temperature": {"type": "number", "title": "采样温度", "default": 1.0},
        },
        "inputs": [{"name": "pocket", "type": "binding_pocket@1"}],
        "outputs": [{"name": "molecules", "type": "molecule_table@1"}],
    },
    {
        "slug": "lddm-pocket-ligand-generation",
        "name": "LDDM",
        "category": "generation",
        "properties": {"n_samples": {"type": "integer", "default": 50}},
        "inputs": [{"name": "pocket", "type": "binding_pocket@1"}],
        "outputs": [{"name": "molecules", "type": "molecule_table@1"}],
    },
    {
        "slug": "molp-pc-admet-prediction",
        "name": "MolP ADMET",
        "category": "admet",
        "properties": {"threshold": {"type": "number", "default": 0.5}},
        "inputs": [{"name": "molecules", "type": "molecule_table@1"}],
        "outputs": [{"name": "properties", "type": "molecule_table@1"}],
    },
    {
        # 用于校验「必填参数 / enum / 范围」的服务端防线。
        "slug": "demo-required-params",
        "name": "必填参数演示工具",
        "category": "generation",
        "properties": {
            "mode": {"type": "string", "enum": ["fast", "accurate"], "title": "模式"},
            "count": {
                "type": "integer",
                "title": "数量",
                "minimum": 1,
                "maximum": 8,
            },
        },
        "required": ["mode"],
        "inputs": [],
        "outputs": [{"name": "molecules", "type": "molecule_table@1"}],
    },
)


async def _add_tool(db: AsyncSession, spec: dict) -> tuple[Tool, ToolVersion]:
    tool = Tool(
        owner_id="user-1",
        name=spec["name"],
        slug=spec["slug"],
        description=f"{spec['name']} 测试工具",
        category=spec["category"],
        status="published",
        is_public=True,
        provider_type="platform",
        review_status="not_required",
    )
    db.add(tool)
    await db.flush()
    version = ToolVersion(
        tool_id=tool.id,
        version="1.0.0",
        config={
            "type": "k8s_job",
            "tool_package_manifest": {
                "artifacts": {
                    "inputs": spec.get("inputs") or [],
                    "outputs": spec.get("outputs") or [],
                },
                "parameters_schema": {
                    "type": "object",
                    "properties": spec.get("properties") or {},
                    "required": list(spec.get("required") or []),
                },
            },
        },
        is_active=True,
        deprecated=False,
    )
    db.add(version)
    await db.flush()
    tool.current_version_id = version.id
    await db.flush()
    return tool, version


@pytest_asyncio.fixture
async def seed_base(db_env):
    async with db_env.factory() as db:
        user = User(
            id="user-1",
            email="tester@example.com",
            password_hash="x",
            username="tester",
            display_name="Tester",
            role="admin",
            status="active",
        )
        org = Organization(id="org-1", name="测试组织", slug="test-org")
        project = Project(
            id="project-1",
            organization_id="org-1",
            created_by="user-1",
            name="测试项目",
            goal="验证智能体工作台",
            status="active",
        )
        db.add_all([user, org, project])
        await db.flush()
        tools = {}
        for spec in TOOL_SPECS:
            tool, version = await _add_tool(db, spec)
            tools[spec["slug"]] = {"tool_id": tool.id, "version_id": version.id}
        await db.commit()
    return SimpleNamespace(user_id="user-1", project_id="project-1", tools=tools)


@pytest_asyncio.fixture
async def api_client(db_env, seed_base, monkeypatch):
    async def override_get_db():
        async with db_env.factory() as session:
            yield session

    async def override_user():
        return User(
            id="user-1",
            email="tester@example.com",
            password_hash="x",
            username="tester",
            role="admin",
            status="active",
        )

    async def override_optional_user():
        return await override_user()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_current_user_optional] = override_optional_user
    # 后台管线（_process_message_turn / _attach_plan / _finalize_chat）使用模块级工厂，
    # 测试里替换成同一个内存库，避免连到真实数据库。
    monkeypatch.setattr(agent_api, "async_session_factory", db_env.factory)
    monkeypatch.setattr(agent_api, "_cancel_events", {})
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


async def _add_session(
    db_env,
    *,
    session_id: str,
    status: str = "idle",
    state: dict | None = None,
    title: str = "测试会话",
    project_id: str = "project-1",
    user_id: str = "user-1",
) -> None:
    async with db_env.factory() as db:
        db.add(
            AgentSession(
                id=session_id,
                project_id=project_id,
                user_id=user_id,
                title=title,
                status=status,
                state=state or {},
            )
        )
        await db.commit()


def _user(user_id: str, role: str = "user") -> User:
    return User(
        id=user_id,
        email=f"{user_id}@example.com",
        password_hash="x",
        username=user_id,
        display_name=user_id,
        role=role,
        status="active",
    )


async def _add_user(db_env, user_id: str, role: str = "user") -> User:
    async with db_env.factory() as db:
        user = _user(user_id, role)
        db.add(user)
        await db.commit()
    return user


async def _add_member(db_env, project_id: str, user_id: str, role: str) -> None:
    async with db_env.factory() as db:
        db.add(ProjectMember(project_id=project_id, user_id=user_id, role=role))
        await db.commit()


async def _set_current_user(user: User) -> None:
    """在 api_client 夹具之外临时切换请求身份（夹具 teardown 会清理覆盖）。"""

    async def override_user():
        return user

    app.dependency_overrides[get_current_user] = override_user


async def _read_session(db_env, session_id: str) -> AgentSession:
    async with db_env.factory() as db:
        row = await db.get(AgentSession, session_id)
        assert row is not None
        return row


async def _read_messages(db_env, session_id: str) -> list[AgentMessage]:
    async with db_env.factory() as db:
        rows = await db.execute(
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id)
            .order_by(AgentMessage.created_at, AgentMessage.id)
        )
        return list(rows.scalars().all())


def _plan(
    *,
    plan_id: str = "plan_1",
    status: str = "awaiting_approval",
    steps: list[dict] | None = None,
    approved: bool = False,
) -> dict:
    return {
        "id": plan_id,
        "version": 1,
        "intent": "测试计划",
        "narrative": "先预测结构，再做分子生成。",
        "protein_id": None,
        "status": status,
        "approved": approved,
        "rejected": False,
        "issues": [],
        "created_at": None,
        "steps": steps or [],
    }


def _step(
    key: str,
    *,
    tool_slug: str = "pocket2mol-pocket-ligand-generation",
    status: str = "pending",
    enabled: bool = True,
    **extra,
) -> dict:
    step = {
        "key": key,
        "title": f"步骤 {key}",
        "tool_slug": tool_slug,
        "tool_name": tool_slug,
        "stage": "generation",
        "status": status,
        "enabled": enabled,
        "detail": "",
        "params": {},
        "task_id": None,
        "progress": 0,
        "message": "",
        "error": None,
        "inputs_types": [],
        "outputs_types": [],
        "outputs": None,
        "started_at": None,
        "finished_at": None,
        "duration_sec": None,
    }
    step.update(extra)
    return step


# ---------------------------------------------------------------------------
# StreamModeParser
# ---------------------------------------------------------------------------


def test_parser_chat_with_suggestions_across_chunks():
    parser = plan_mod.StreamModeParser()
    chunks = [
        "[MOD",
        "E:CHAT] 你可以先",
        "看靶点。\n[SUGG",
        'ESTIONS]\n["查看靶点", "生成方案"]',
    ]
    visible = "".join(parser.feed(chunk) for chunk in chunks)
    visible += parser.finish()
    assert parser.mode == "chat"
    assert visible.strip() == "你可以先看靶点。"
    assert "SUGGESTIONS" not in visible
    assert parser.suggestions == ["查看靶点", "生成方案"]


def test_parser_plan_never_leaks_json_into_content():
    parser = plan_mod.StreamModeParser()
    chunks = [
        "[MODE:PLAN] 我先分析靶点情况。\n```pl",
        'an_json\n{"mode":"plan","reply":"方案已生成",',
        '"steps":[{"tool_slug":"boltz2-structure-prediction"}]}\n```',
    ]
    visible = "".join(parser.feed(chunk) for chunk in chunks)
    visible += parser.finish()
    assert parser.mode == "plan"
    assert "{" not in visible and "plan_json" not in visible
    assert visible.strip() == "我先分析靶点情况。"
    payload = json.loads(parser.plan_json)
    assert payload["mode"] == "plan"
    assert payload["reply"] == "方案已生成"


def test_parser_bare_json_fallback():
    parser = plan_mod.StreamModeParser()
    chunks = ['{"mode":"plan","reply":"', '裸 JSON","steps":[]}']
    visible = "".join(parser.feed(chunk) for chunk in chunks)
    visible += parser.finish()
    assert parser.mode == "plan"
    assert visible == ""
    assert json.loads(parser.plan_json)["reply"] == "裸 JSON"


def test_parser_chunk_boundary_does_not_leak_fence_or_marker():
    parser = plan_mod.StreamModeParser()
    visible = ""
    for chunk in ["[MODE:PLAN] 说明", "```", "plan_json\n", '{"mode":"plan"', ',"steps":[]}', "\n```"]:
        visible += parser.feed(chunk)
    visible += parser.finish()
    assert "```" not in visible
    assert '"mode"' not in visible
    assert json.loads(parser.plan_json) == {"mode": "plan", "steps": []}


# ---------------------------------------------------------------------------
# LLM 流式事件
# ---------------------------------------------------------------------------


class _FakeSSEResponse:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def raise_for_status(self) -> None:
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamContext:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    async def __aenter__(self):
        return _FakeSSEResponse(self._lines)

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAsyncClient:
    def __init__(self, *args, **kwargs) -> None:
        self._lines = kwargs.pop("_lines", [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def stream(self, *args, **kwargs):
        return _FakeStreamContext(self._lines)


def _patch_llm_lines(monkeypatch, lines: list[str]) -> None:
    class _Client(_FakeAsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._lines = lines

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", _Client)


@pytest.mark.asyncio
async def test_chat_stream_events_reasoning_content(monkeypatch):
    _patch_llm_lines(
        monkeypatch,
        [
            'data: {"choices":[{"delta":{"reasoning_content":"先思考"}}]}',
            'data: {"choices":[{"delta":{"content":"再回答"}}]}',
            "data: [DONE]",
        ],
    )
    events = [
        event
        async for event in llm_mod.chat_stream_events(
            [{"role": "user", "content": "你好"}], model="group/workbuddy"
        )
    ]
    assert events == [
        {"type": "reasoning", "text": "先思考"},
        {"type": "content", "text": "再回答"},
    ]


@pytest.mark.asyncio
async def test_chat_stream_events_inline_think_tags_across_chunks(monkeypatch):
    _patch_llm_lines(
        monkeypatch,
        [
            'data: {"choices":[{"delta":{"content":"<thi"}}]}',
            'data: {"choices":[{"delta":{"content":"nk>推理"}}]}',
            'data: {"choices":[{"delta":{"content":"过程</thi"}}]}',
            'data: {"choices":[{"delta":{"content":"nk>答案"}}]}',
            "data: [DONE]",
        ],
    )
    events = [
        event
        async for event in llm_mod.chat_stream_events(
            [{"role": "user", "content": "你好"}], model="group/workbuddy"
        )
    ]
    reasoning = "".join(e["text"] for e in events if e["type"] == "reasoning")
    content = "".join(e["text"] for e in events if e["type"] == "content")
    assert reasoning == "推理过程"
    assert content == "答案"
    assert llm_mod.DEFAULT_MAX_TOKENS >= 4096


# ---------------------------------------------------------------------------
# 老会话规范化
# ---------------------------------------------------------------------------


def test_normalize_session_state_ripk1_legacy():
    legacy = {
        "intent": "RIPK1 抑制剂设计",
        "narrative": "先预测结构，再做口袋与分子生成。",
        "protein_id": "protein-ripk1",
        "approved": True,
        "steps": [
            {
                "key": "step_1",
                "title": "Boltz2 结构预测",
                "tool_slug": "boltz2-structure-prediction",
                "status": "success",
                "enabled": True,
                "task_id": "task-ripk1-1",
                "params": {"seed": 42},
                "progress": 100,
                "outputs": {"metrics": [{"label": "置信度", "value": "0.91"}]},
            }
        ],
    }
    original = copy.deepcopy(legacy)
    normalized = plan_mod.normalize_session_state(legacy, "success")
    assert legacy == original  # 绝不原地修改历史状态
    assert normalized["active_plan_id"] == "plan_legacy_1"
    assert len(normalized["plans"]) == 1
    plan = normalized["plans"][0]
    assert plan["id"] == "plan_legacy_1"
    assert plan["version"] == 1
    assert plan["status"] == "success"
    assert plan["steps"][0]["task_id"] == "task-ripk1-1"
    assert plan["steps"][0]["outputs"]["metrics"][0]["value"] == "0.91"
    assert normalized["steps"][0]["key"] == "step_1"


# ---------------------------------------------------------------------------
# 执行引擎
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_advance_once_skips_disabled_step(db_env, seed_base, monkeypatch):
    async def fake_summary(session_id, plan_id, summary_message_id, run_generation, model_id):
        return None

    monkeypatch.setattr(engine_mod, "generate_plan_summary", fake_summary)
    state = {
        "plans": [
            _plan(
                status="running",
                approved=True,
                steps=[
                    _step("s1", tool_slug="boltz2-structure-prediction", status="success"),
                    _step("s2", status="pending", enabled=False),
                ],
            )
        ],
        "active_plan_id": "plan_1",
    }
    await _add_session(db_env, session_id="sess-skip", status="running", state=state)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-skip")
    assert running is False
    row = await _read_session(db_env, "sess-skip")
    plan = row.state["plans"][0]
    assert plan["status"] == "success"
    assert plan["steps"][1]["status"] == "skipped"
    assert plan["steps"][1]["message"] == "用户跳过此步骤"
    messages = await _read_messages(db_env, "sess-skip")
    assert [m.meta.get("kind") for m in messages].count("step_event") == 1


@pytest.mark.asyncio
async def test_emit_milestones_is_idempotent(db_env, seed_base):
    state = {
        "plans": [
            _plan(
                status="success",
                approved=True,
                steps=[_step("s1", status="success", outputs={"metrics": [{"label": "分子数", "value": "10"}]})],
            )
        ],
        "active_plan_id": "plan_1",
    }
    await _add_session(db_env, session_id="sess-ms", status="success", state=state)
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-ms")
        plan = row.state["plans"][0]
        engine_mod._emit_milestones(db, row, plan)
        await db.commit()
        engine_mod._emit_milestones(db, row, plan)
        await db.commit()
        row.state = row.state
        assert plan["steps"][0]["milestone_emitted"] is True
    messages = await _read_messages(db_env, "sess-ms")
    milestone_messages = [m for m in messages if m.meta.get("kind") == "step_event"]
    assert len(milestone_messages) == 1
    assert milestone_messages[0].meta["step_event"]["step_key"] == "s1"


@pytest.mark.asyncio
async def test_retry_step_preserves_upstream_and_resets_downstream(db_env, seed_base):
    upstream_outputs = {"metrics": [{"label": "置信度", "value": "0.9"}]}
    state = {
        "plans": [
            _plan(
                status="success",
                approved=True,
                steps=[
                    _step("s1", status="success", task_id="task-old-1", outputs=upstream_outputs),
                    _step("s2", status="success", task_id="task-old-2", outputs={"kind": "molecules"}),
                    _step("s3", status="failed", task_id="task-old-3", error="boom"),
                ],
            )
        ],
        "active_plan_id": "plan_1",
    }
    await _add_session(db_env, session_id="sess-retry", status="success", state=state)

    async with db_env.factory() as db:
        result = await engine_mod.retry_step_from(
            db,
            "sess-retry",
            "plan_1",
            "s2",
            tool_slug="boltz2-structure-prediction",
            params={"sampling_steps": 100},
        )
        assert result["step_key"] == "s2"

    row = await _read_session(db_env, "sess-retry")
    plan = row.state["plans"][0]
    first, second, third = plan["steps"]
    assert row.status == "running"
    assert plan["status"] == "running"
    assert plan["approved"] is True
    assert plan["summary_generated"] is False
    assert first["status"] == "success"
    assert first["task_id"] == "task-old-1"
    assert first["outputs"] == upstream_outputs
    assert second["status"] == "pending"
    assert second["task_id"] is None
    assert second["outputs"] is None
    assert second["tool_slug"] == "boltz2-structure-prediction"
    assert second["params"] == {"sampling_steps": 100}
    assert third["status"] == "pending"
    assert third["task_id"] is None
    assert third["error"] is None


def test_molecule_table_only_smiles_keeps_two_columns():
    columns, rows = engine_mod._molecule_table(["SMILES", "unrelated"], [["CCO", "x"]])
    assert columns == ["#", "SMILES"]
    assert rows == [["1", "CCO"]]


@pytest.mark.asyncio
async def test_summarize_molecule_table_limits(db_env, seed_base, monkeypatch):
    async def fake_outputs(db, task_id):
        return [
            SimpleNamespace(
                standard_type="molecule_table",
                version_id="av-mol",
                metrics_json={},
                summary_json={},
            )
        ]

    async def fake_read_table(db, version_id, max_rows=50):
        header = ["SMILES", "Score", "QED", "SA", "MW", "LogP", "Extra1", "Extra2", "Extra3", "Extra4"]
        body = [
            [f"C{i}", "0.9", "0.8", "2.1", "350", "1.2", "x", "y", "z", "w"]
            for i in range(60)
        ]
        return header, body[:max_rows]

    monkeypatch.setattr(engine_mod, "artifact_outputs_for_task", fake_outputs)
    monkeypatch.setattr(engine_mod, "_read_table", fake_read_table)
    task = SimpleNamespace(
        id="task-mol",
        outputs=SimpleNamespace(result={"result": {"metrics": {"generated_count": 42}}}),
    )
    step = {"key": "s1", "tool_slug": "lddm-pocket-ligand-generation", "stage": "generation"}
    summary = await engine_mod.summarize_step_outputs(None, task, step)
    assert summary["kind"] == "molecules"
    assert len(summary["columns"]) <= 8
    assert summary["columns"][0] == "#"
    assert "SMILES" in summary["columns"]
    assert len(summary["rows"]) == 50
    assert summary["rows"][0][1] == "C0"
    assert {"label": "分子数", "value": "50"} in summary["metrics"]


@pytest.mark.asyncio
async def test_summarize_properties_table_limits(db_env, seed_base, monkeypatch):
    async def fake_outputs(db, task_id):
        return [
            SimpleNamespace(
                standard_type="molecule_table",
                version_id="av-admet",
                metrics_json={},
                summary_json={},
            )
        ]

    async def fake_read_table(db, version_id, max_rows=50):
        header = [f"col{i}" for i in range(15)]
        body = [[str(i)] * 15 for i in range(60)]
        return header, body[:max_rows]

    monkeypatch.setattr(engine_mod, "artifact_outputs_for_task", fake_outputs)
    monkeypatch.setattr(engine_mod, "_read_table", fake_read_table)
    task = SimpleNamespace(id="task-admet", outputs=SimpleNamespace(result={"result": {"metrics": {}}}))
    step = {"key": "s1", "tool_slug": "molp-pc-admet-prediction", "stage": "admet"}
    summary = await engine_mod.summarize_step_outputs(None, task, step)
    assert summary["kind"] == "properties"
    assert len(summary["columns"]) == 12
    assert len(summary["rows"]) == 50
    assert {"label": "预测分子数", "value": "50"} in summary["metrics"]


@pytest.mark.asyncio
async def test_summarize_pocket_download_url(db_env, seed_base, monkeypatch):
    async def fake_outputs(db, task_id):
        return [
            SimpleNamespace(
                standard_type="binding_pocket",
                version_id="av-pocket",
                metrics_json={"pocket_count": 3},
                summary_json={},
            )
        ]

    monkeypatch.setattr(engine_mod, "artifact_outputs_for_task", fake_outputs)
    task = SimpleNamespace(id="task-pocket", outputs=SimpleNamespace(result=None))
    step = {"key": "s1", "tool_slug": "pocket-detection", "stage": "pocket"}
    summary = await engine_mod.summarize_step_outputs(None, task, step)
    assert summary["kind"] == "pocket"
    assert summary["download_url"] == "/api/v1/artifacts/versions/av-pocket/download"
    assert {"label": "口袋数", "value": "3"} in summary["metrics"]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_models(api_client):
    response = await api_client.get("/api/v1/agent/models")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["default_model"]
    assert {item["id"] for item in data["items"]} == {
        "group/workbuddy",
        "group/hy4",
        "group/opus",
    }


@pytest.mark.asyncio
async def test_list_tools_includes_stage_and_params_schema(api_client):
    response = await api_client.get("/api/v1/agent/tools")
    assert response.status_code == 200
    items = {item["slug"]: item for item in response.json()["data"]["items"]}
    boltz = items["boltz2-structure-prediction"]
    assert boltz["stage"] == "structure"
    assert boltz["params_schema"]["sampling_steps"]["type"] == "integer"
    assert boltz["params_schema"]["sampling_steps"]["minimum"] == 1
    assert items["pocket2mol-pocket-ligand-generation"]["stage"] == "generation"


@pytest.mark.asyncio
async def test_get_legacy_session_binds_plan_id_to_historical_message(api_client, db_env):
    legacy_state = {
        "intent": "RIPK1 抑制剂设计",
        "narrative": "先做结构预测，再做分子生成。",
        "approved": True,
        "steps": [
            _step("s1", tool_slug="boltz2-structure-prediction", status="success"),
            _step("s2", status="success"),
        ],
    }
    await _add_session(db_env, session_id="sess-legacy", status="success", state=legacy_state)
    async with db_env.factory() as db:
        db.add(
            AgentMessage(
                session_id="sess-legacy",
                role="assistant",
                content="方案已确认，开始提交平台任务。",
                meta={"kind": "text"},
            )
        )
        await db.commit()

    response = await api_client.get("/api/v1/agent/sessions/sess-legacy")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["active_plan_id"] == "plan_legacy_1"
    assert data["plans"][0]["id"] == "plan_legacy_1"
    assert data["messages"][-1]["plan_id"] == "plan_legacy_1"


@pytest.mark.asyncio
async def test_rename_session(api_client, db_env):
    await _add_session(db_env, session_id="sess-rename", status="idle", title="新会话")
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-rename", json={"title": "RIPK1 分子设计"}
    )
    assert response.status_code == 200
    assert response.json()["data"]["title"] == "RIPK1 分子设计"
    row = await _read_session(db_env, "sess-rename")
    assert row.title == "RIPK1 分子设计"


@pytest.mark.asyncio
async def test_post_message_is_non_blocking_and_preserves_previous_status(
    api_client, db_env, monkeypatch
):
    state = {
        "steps": [
            _step("s1", tool_slug="boltz2-structure-prediction", status="success"),
        ],
        "approved": True,
    }
    await _add_session(db_env, session_id="sess-chat", status="success", state=state)

    release = asyncio.Event()
    finished = asyncio.Event()

    async def fake_stream(messages, *, model=None, max_tokens=4096, cancel_event=None):
        # 后台流被 release 挡住：接口若同步等待流结束，请求就永远回不来。
        await release.wait()
        yield {"type": "content", "text": "[MODE:CHAT] 你好，" }
        yield {"type": "content", "text": "历史结果我已读过。\n[SUGGESTIONS]\n[\"继续分析\"]"}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_stream)
    original_finalize = agent_api._finalize_chat

    async def wrapped_finalize(*args, **kwargs):
        await original_finalize(*args, **kwargs)
        finished.set()

    monkeypatch.setattr(agent_api, "_finalize_chat", wrapped_finalize)
    # 事件同步而非墙钟断言：非阻塞时请求先返回；若接口等流结束，这里超时失败。
    response = await asyncio.wait_for(
        api_client.post(
            "/api/v1/agent/sessions/sess-chat/messages",
            json={"content": "请分析一下上一步结果"},
        ),
        timeout=5.0,
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["mode"] == "pending"
    assert body["message_id"]
    assert not finished.is_set()  # 后台流仍被挡住 → 接口确实没有等待它
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=5.0)
    row = await _read_session(db_env, "sess-chat")
    messages = await _read_messages(db_env, "sess-chat")
    assistant = [m for m in messages if m.role == "assistant"][-1]
    assert row.status == "success"  # previous_status 被恢复，不会卡在 planning
    assert "你好" in assistant.content
    assert assistant.meta["suggestions"] == ["继续分析"]
    assert assistant.meta["streaming"] is False


@pytest.mark.asyncio
async def test_post_message_plan_mode_creates_plan_without_json_leak(api_client, db_env, monkeypatch):
    await _add_session(db_env, session_id="sess-plan", status="idle", state={})

    async def fake_stream(messages, *, model=None, max_tokens=4096, cancel_event=None):
        yield {"type": "content", "text": "[MODE:PLAN] 我先给出一个三步方案。\n```plan_json\n"}
        yield {
            "type": "content",
            "text": json.dumps(
                {
                    "mode": "plan",
                    "reply": "方案如下",
                    "intent": "RIPK1 设计",
                    "steps": [
                        {
                            "tool_slug": "boltz2-structure-prediction",
                            "title": "结构预测",
                            "params": {"sampling_steps": 100},
                        },
                        {
                            "tool_slug": "pocket2mol-pocket-ligand-generation",
                            "title": "分子生成",
                            "params": {"n_samples": 20},
                        },
                    ],
                },
                ensure_ascii=False,
            ),
        }
        yield {"type": "content", "text": "\n```"}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_stream)
    attached = asyncio.Event()
    original_attach = agent_api._attach_plan

    async def wrapped_attach(*args, **kwargs):
        await original_attach(*args, **kwargs)
        attached.set()

    monkeypatch.setattr(agent_api, "_attach_plan", wrapped_attach)
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-plan/messages",
        json={"content": "帮我设计 RIPK1 抑制剂"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["mode"] == "pending"

    await asyncio.wait_for(attached.wait(), timeout=5.0)
    row = await _read_session(db_env, "sess-plan")
    assert row.status == "awaiting_approval"
    plan = row.state["plans"][0]
    assert plan["id"] == row.state["active_plan_id"]
    assert plan["status"] == "awaiting_approval"
    assert len(plan["steps"]) == 2
    messages = await _read_messages(db_env, "sess-plan")
    assistant = [m for m in messages if m.role == "assistant"][-1]
    assert assistant.meta["kind"] == "plan"
    assert '"mode": "plan"' not in assistant.content
    assert "plan_json" not in assistant.content


@pytest.mark.asyncio
async def test_patch_plan_disable_all_returns_400(api_client, db_env):
    plan = _plan(steps=[_step("s1"), _step("s2")])
    await _add_session(
        db_env,
        session_id="sess-patch1",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-patch1/plans/plan_1",
        json={"steps": [{"key": "s1", "enabled": False}, {"key": "s2", "enabled": False}]},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_patch_plan_switch_tool_and_params(api_client, db_env):
    plan = _plan(steps=[_step("s1"), _step("s2")])
    await _add_session(
        db_env,
        session_id="sess-patch2",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-patch2/plans/plan_1",
        json={
            "steps": [
                {
                    "key": "s1",
                    "tool_slug": "boltz2-structure-prediction",
                    "params": {"sampling_steps": 200},
                }
            ]
        },
    )
    assert response.status_code == 200
    data = response.json()["data"]["session"]
    step = data["plans"][0]["steps"][0]
    assert step["tool_slug"] == "boltz2-structure-prediction"
    assert step["stage"] == "structure"
    assert step["params"] == {"sampling_steps": 200}


@pytest.mark.asyncio
async def test_patch_plan_non_awaiting_returns_409(api_client, db_env):
    plan = _plan(status="success", approved=True, steps=[_step("s1", status="success")])
    await _add_session(
        db_env,
        session_id="sess-patch3",
        status="success",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-patch3/plans/plan_1",
        json={"steps": [{"key": "s1", "title": "改名"}]},
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_approve_returns_data_session(api_client, db_env, monkeypatch):
    plan = _plan(steps=[_step("s1"), _step("s2")])
    await _add_session(
        db_env,
        session_id="sess-approve",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )

    async def noop_advance(db, session_id):
        return False

    async def noop_run(session_id, **kwargs):
        return None

    monkeypatch.setattr(engine_mod, "advance_once", noop_advance)
    monkeypatch.setattr(engine_mod, "run_until_done", noop_run)
    response = await api_client.post("/api/v1/agent/sessions/sess-approve/approve", json={})
    assert response.status_code == 200
    body = response.json()["data"]
    assert "session" in body
    session = body["session"]
    assert session["status"] == "running"
    assert session["plans"][0]["approved"] is True
    assert session["plans"][0]["status"] == "running"


@pytest.mark.asyncio
async def test_stop_clears_streaming_and_restores_status(api_client, db_env):
    state = {"previous_status": "success", "steps": []}
    await _add_session(db_env, session_id="sess-stop", status="planning", state=state)
    async with db_env.factory() as db:
        message = AgentMessage(
            session_id="sess-stop",
            role="assistant",
            content="半截回复",
            meta={
                "kind": "chat",
                "streaming": True,
                "stopped": False,
                "thinking": {
                    "status": "thinking",
                    "steps": [{"id": "reasoning", "label": "推理", "status": "running"}],
                },
            },
        )
        db.add(message)
        await db.commit()
    response = await api_client.post("/api/v1/agent/sessions/sess-stop/stop")
    assert response.status_code == 200
    data = response.json()["data"]["session"]
    assert data["status"] == "success"
    assistant = [m for m in data["messages"] if m["role"] == "assistant"][-1]
    assert assistant["streaming"] is False
    assert assistant["stopped"] is True
    assert assistant["thinking"]["status"] == "done"


@pytest.mark.asyncio
async def test_sse_does_not_exit_while_message_is_streaming(db_env, seed_base, monkeypatch):
    await _add_session(db_env, session_id="sess-sse", status="success", state={})
    async with db_env.factory() as db:
        db.add(
            AgentMessage(
                session_id="sess-sse",
                role="assistant",
                content="",
                meta={"kind": "summary", "streaming": True},
            )
        )
        await db.commit()

    class _FakeRequest:
        async def is_disconnected(self):
            return False

    monkeypatch.setattr(agent_api, "async_session_factory", db_env.factory)
    current_user = User(
        id="user-1",
        email="tester@example.com",
        password_hash="x",
        username="tester",
        role="admin",
        status="active",
    )

    async def fake_security(request):
        return None

    async def fake_current_user(request, credentials, db):
        return current_user

    monkeypatch.setattr(agent_api, "security", fake_security)
    monkeypatch.setattr(agent_api, "get_current_user", fake_current_user)
    response = await agent_api.stream_session_events("sess-sse", _FakeRequest())
    iterator = response.body_iterator
    first = await asyncio.wait_for(anext(iterator), timeout=2)
    assert "event: snapshot" in first
    # 状态虽为 success，但还有 streaming 消息：流不能结束，必须继续有心跳。
    second = await asyncio.wait_for(anext(iterator), timeout=2)
    assert second == ": ping\n\n"
    await iterator.aclose()


@pytest.mark.asyncio
async def test_sse_emits_done_when_session_finished(db_env, seed_base, monkeypatch):
    monkeypatch.setattr(agent_api, "async_session_factory", db_env.factory)
    await _add_session(db_env, session_id="sess-sse-done", status="success", state={})
    current_user = User(
        id="user-1",
        email="tester@example.com",
        password_hash="x",
        username="tester",
        role="admin",
        status="active",
    )

    class _FakeRequest:
        async def is_disconnected(self):
            return False

    async def fake_security(request):
        return None

    async def fake_current_user(request, credentials, db):
        return current_user

    monkeypatch.setattr(agent_api, "security", fake_security)
    monkeypatch.setattr(agent_api, "get_current_user", fake_current_user)
    response = await agent_api.stream_session_events("sess-sse-done", _FakeRequest())
    iterator = response.body_iterator
    snapshot = await asyncio.wait_for(anext(iterator), timeout=2)
    assert "event: snapshot" in snapshot
    done = await asyncio.wait_for(anext(iterator), timeout=2)
    assert done == 'event: done\ndata: {"reason":"completed"}\n\n'
    await iterator.aclose()


@pytest.mark.asyncio
async def test_sse_frame_limit_emits_timeout_reconnect(db_env, seed_base, monkeypatch):
    monkeypatch.setattr(agent_api, "async_session_factory", db_env.factory)
    monkeypatch.setattr(agent_api, "SSE_MAX_FRAMES", 1)
    await _add_session(db_env, session_id="sess-sse-limit", status="running", state={})
    current_user = _user("user-1", "admin")

    class _FakeRequest:
        async def is_disconnected(self):
            return False

    async def fake_security(request):
        return None

    async def fake_current_user(request, credentials, db):
        return current_user

    monkeypatch.setattr(agent_api, "security", fake_security)
    monkeypatch.setattr(agent_api, "get_current_user", fake_current_user)
    response = await agent_api.stream_session_events("sess-sse-limit", _FakeRequest())
    iterator = response.body_iterator
    assert "event: snapshot" in await asyncio.wait_for(anext(iterator), timeout=2)
    done = await asyncio.wait_for(anext(iterator), timeout=2)
    assert done == 'event: done\ndata: {"reason":"timeout_reconnect"}\n\n'
    await iterator.aclose()


# ---------------------------------------------------------------------------
# Blocking 1：dispatching claim / attempt / 租约回收
# ---------------------------------------------------------------------------


async def _pending_running_state(*, status: str = "pending", **extra) -> dict:
    plan = _plan(
        status="running",
        approved=True,
        steps=[
            _step(
                "s1",
                tool_slug="boltz2-structure-prediction",
                status=status,
                **extra,
            )
        ],
    )
    plan["run_generation"] = 1
    return {"plans": [plan], "active_plan_id": "plan_1", "revision": 0}


@pytest.mark.asyncio
async def test_advance_persists_dispatch_claim_and_task_id(db_env, seed_base, monkeypatch):
    await _add_session(
        db_env, session_id="sess-claim", status="running", state=await _pending_running_state()
    )
    submitted: list[str] = []
    fake_task = SimpleNamespace(id="task-claim-1")

    async def fake_submit(*args, **kwargs):
        submitted.append(kwargs["step"]["key"])
        return fake_task

    monkeypatch.setattr(engine_mod, "submit_step", fake_submit)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-claim")

    assert running is True
    assert submitted == ["s1"]
    row = await _read_session(db_env, "sess-claim")
    step = row.state["plans"][0]["steps"][0]
    assert step["status"] == "waiting"
    assert step["task_id"] == "task-claim-1"
    assert step["attempt"] == 1
    assert step["dispatch_claimed_at"]
    uuid.UUID(step["dispatch_claim_id"])


@pytest.mark.asyncio
async def test_advance_does_not_resubmit_while_dispatch_lease_is_active(
    db_env, seed_base, monkeypatch
):
    claim_id = str(uuid.uuid4())
    state = await _pending_running_state(
        status="dispatching",
        dispatch_claim_id=claim_id,
        dispatch_claimed_at=datetime.now(timezone.utc).isoformat(),
        attempt=1,
    )
    await _add_session(db_env, session_id="sess-lease", status="running", state=state)

    async def forbidden_submit(*args, **kwargs):
        raise AssertionError("租约内不得重复提交任务")

    monkeypatch.setattr(engine_mod, "submit_step", forbidden_submit)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-lease")

    assert running is True
    row = await _read_session(db_env, "sess-lease")
    step = row.state["plans"][0]["steps"][0]
    assert step["status"] == "dispatching"
    assert step["dispatch_claim_id"] == claim_id
    assert step["attempt"] == 1


@pytest.mark.asyncio
async def test_advance_reclaims_expired_dispatch_claim(db_env, seed_base, monkeypatch):
    old_claim = str(uuid.uuid4())
    expired = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    state = await _pending_running_state(
        status="dispatching",
        dispatch_claim_id=old_claim,
        dispatch_claimed_at=expired,
        attempt=1,
    )
    await _add_session(db_env, session_id="sess-expired", status="running", state=state)
    submitted: list[str] = []

    async def fake_submit(*args, **kwargs):
        submitted.append(kwargs["step"]["key"])
        return SimpleNamespace(id="task-claim-2")

    monkeypatch.setattr(engine_mod, "submit_step", fake_submit)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        await engine_mod.advance_once(db, "sess-expired")

    assert submitted == ["s1"]
    row = await _read_session(db_env, "sess-expired")
    step = row.state["plans"][0]["steps"][0]
    assert step["status"] == "waiting"
    assert step["attempt"] == 2
    assert step["task_id"] == "task-claim-2"
    assert step["dispatch_claim_id"] != old_claim


@pytest.mark.asyncio
async def test_advance_cancels_task_when_claim_is_lost_after_submit(
    db_env, seed_base, monkeypatch
):
    await _add_session(
        db_env, session_id="sess-lost-claim", status="running", state=await _pending_running_state()
    )
    fake_task = SimpleNamespace(id="task-orphan")
    canceled: list[object] = []

    async def fake_submit(*args, **kwargs):
        return fake_task

    real_load = engine_mod._load_locked_session
    calls = {"count": 0}

    async def fake_load(db, session_id):
        calls["count"] += 1
        row = await real_load(db, session_id)
        if calls["count"] == 1:
            return row
        # 模拟提交期间用户取消：第二个推进者拿到的已是 canceled 会话。
        return SimpleNamespace(
            id=row.id,
            project_id=row.project_id,
            user_id=row.user_id,
            status="canceled",
            state=copy.deepcopy(row.state),
        )

    async def fake_cancel(db, task, session_row, plan):
        canceled.append(task)

    monkeypatch.setattr(engine_mod, "submit_step", fake_submit)
    monkeypatch.setattr(engine_mod, "_load_locked_session", fake_load)
    monkeypatch.setattr(engine_mod, "_cancel_task_best_effort", fake_cancel)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-lost-claim")

    assert running is False
    assert canceled == [fake_task]


# ---------------------------------------------------------------------------
# Blocking 2：审批 / 重跑状态契约
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_rejects_invalid_action(api_client, db_env):
    await _add_session(db_env, session_id="sess-action", status="awaiting_approval")
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-action/approve", json={"action": "maybe"}
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_approve_rejects_busy_session(api_client, db_env):
    await _add_session(
        db_env,
        session_id="sess-busy",
        status="running",
        state={"plans": [_plan(steps=[_step("s1")])], "active_plan_id": "plan_1"},
    )
    response = await api_client.post("/api/v1/agent/sessions/sess-busy/approve", json={})
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_approve_rejects_when_other_plan_is_running(api_client, db_env):
    target = _plan(plan_id="plan_new", steps=[_step("s1")])
    other = _plan(plan_id="plan_old", status="running", approved=True, steps=[_step("s0")])
    await _add_session(
        db_env,
        session_id="sess-other-run",
        status="idle",
        state={"plans": [other, target], "active_plan_id": "plan_new"},
    )
    response = await api_client.post("/api/v1/agent/sessions/sess-other-run/approve", json={})
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_reject_plan_skips_schema_validation_and_does_not_start_execution(
    api_client, db_env
):
    invalid = _plan(steps=[_step("s1", tool_slug="ghost-tool")])
    await _add_session(
        db_env,
        session_id="sess-reject",
        status="awaiting_approval",
        state={"plans": [invalid], "active_plan_id": "plan_1", "revision": 2},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-reject/approve", json={"action": "reject"}
    )
    assert response.status_code == 200
    session = response.json()["data"]["session"]
    assert session["status"] == "canceled"
    assert session["plans"][0]["rejected"] is True
    assert session["plans"][0]["approved"] is False
    assert session["revision"] == 3
    row = await _read_session(db_env, "sess-reject")
    assert row.status == "canceled"


@pytest.mark.asyncio
async def test_pure_approve_still_validates_plan_schema(api_client, db_env, monkeypatch):
    async def noop_advance(db, session_id):
        return False

    async def noop_run(session_id, **kwargs):
        return None

    monkeypatch.setattr(engine_mod, "advance_once", noop_advance)
    monkeypatch.setattr(engine_mod, "run_until_done", noop_run)
    plan = _plan(
        steps=[
            _step(
                "s1",
                tool_slug="boltz2-structure-prediction",
                params={"sampling_steps": 9999},
            )
        ]
    )
    await _add_session(
        db_env,
        session_id="sess-approve-invalid",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-approve-invalid/approve", json={}
    )
    assert response.status_code == 400
    row = await _read_session(db_env, "sess-approve-invalid")
    assert row.status == "awaiting_approval"
    assert row.state["plans"][0]["approved"] is False


@pytest.mark.asyncio
async def test_approve_sets_run_generation_and_actor(api_client, db_env, monkeypatch):
    plan = _plan(steps=[_step("s1")])
    await _add_session(
        db_env,
        session_id="sess-approve-gen",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1", "revision": 7},
    )

    async def noop_advance(db, session_id):
        return False

    async def noop_run(session_id, **kwargs):
        return None

    monkeypatch.setattr(engine_mod, "advance_once", noop_advance)
    monkeypatch.setattr(engine_mod, "run_until_done", noop_run)
    response = await api_client.post("/api/v1/agent/sessions/sess-approve-gen/approve", json={})
    assert response.status_code == 200
    session = response.json()["data"]["session"]
    assert session["revision"] == 8
    row = await _read_session(db_env, "sess-approve-gen")
    stored = row.state["plans"][0]
    assert stored["approved"] is True
    assert stored["run_generation"] == 1
    assert stored["actor_user_id"] == "user-1"
    assert stored["summary_generated"] is False
    assert stored["summary_message_id"] is None


@pytest.mark.asyncio
async def test_retry_rejected_plan_returns_409(api_client, db_env):
    plan = _plan(status="success", approved=False, steps=[_step("s1", status="success")])
    plan["rejected"] = True
    await _add_session(
        db_env,
        session_id="sess-retry-rejected",
        status="canceled",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-retry-rejected/plans/plan_1/steps/s1/retry",
        json={},
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_retry_unapproved_plan_returns_409(api_client, db_env):
    plan = _plan(status="success", approved=False, steps=[_step("s1", status="success")])
    await _add_session(
        db_env,
        session_id="sess-retry-unapproved",
        status="success",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-retry-unapproved/plans/plan_1/steps/s1/retry",
        json={},
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_retry_bumps_generation_and_clears_summary(db_env, seed_base):
    plan = _plan(status="success", approved=True, steps=[_step("s1", status="success")])
    plan.update(
        run_generation=3,
        summary_generated=True,
        summary_generation=3,
        summary_message_id="msg-summary-old",
    )
    await _add_session(
        db_env,
        session_id="sess-retry-gen",
        status="success",
        state={"plans": [plan], "active_plan_id": "plan_1", "revision": 4},
    )
    async with db_env.factory() as db:
        result = await engine_mod.retry_step_from(
            db, "sess-retry-gen", "plan_1", "s1", actor_user_id="user-1"
        )
    assert result["run_generation"] == 4
    row = await _read_session(db_env, "sess-retry-gen")
    stored = row.state["plans"][0]
    assert stored["run_generation"] == 4
    assert stored["summary_generated"] is False
    assert stored["summary_generation"] is None
    assert stored["summary_message_id"] is None
    assert stored["actor_user_id"] == "user-1"
    assert row.state["revision"] == 5


# ---------------------------------------------------------------------------
# Blocking 3：读写角色与项目成员资格
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_viewer_can_read_but_not_write(api_client, db_env):
    viewer = await _add_user(db_env, "user-viewer", "researcher")
    await _add_member(db_env, "project-1", "user-viewer", "viewer")
    await _add_session(db_env, session_id="sess-rbac", status="idle")
    await _set_current_user(viewer)

    read = await api_client.get("/api/v1/agent/sessions/sess-rbac")
    assert read.status_code == 200
    write = await api_client.patch(
        "/api/v1/agent/sessions/sess-rbac", json={"title": "viewer 改标题"}
    )
    assert write.status_code == 403
    message = await api_client.post(
        "/api/v1/agent/sessions/sess-rbac/messages", json={"content": "你好"}
    )
    assert message.status_code == 403


@pytest.mark.asyncio
async def test_runner_can_write(api_client, db_env):
    runner = await _add_user(db_env, "user-runner", "researcher")
    await _add_member(db_env, "project-1", "user-runner", "runner")
    await _add_session(db_env, session_id="sess-runner", status="idle")
    await _set_current_user(runner)
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-runner", json={"title": "runner 改标题"}
    )
    assert response.status_code == 200
    assert response.json()["data"]["title"] == "runner 改标题"


@pytest.mark.asyncio
async def test_list_sessions_requires_current_membership(api_client, db_env):
    viewer = await _add_user(db_env, "user-viewer", "researcher")
    await _add_member(db_env, "project-1", "user-viewer", "viewer")
    async with db_env.factory() as db:
        db.add(
            Project(
                id="project-2",
                organization_id="org-1",
                created_by="user-1",
                name="另一个项目",
                goal="不可见",
                status="active",
            )
        )
        await db.commit()
    await _add_session(db_env, session_id="sess-visible", status="idle", project_id="project-1")
    # 会话创建者是 viewer，但 viewer 已不是 project-2 的成员，不能靠归属绕过校验。
    await _add_session(
        db_env,
        session_id="sess-hidden",
        status="idle",
        project_id="project-2",
        user_id="user-viewer",
    )

    await _set_current_user(viewer)
    visible = await api_client.get("/api/v1/agent/sessions")
    assert visible.status_code == 200
    ids = {item["id"] for item in visible.json()["data"]["items"]}
    assert ids == {"sess-visible"}

    await _set_current_user(_user("user-1", "admin"))
    all_rows = await api_client.get("/api/v1/agent/sessions")
    assert all_rows.status_code == 200
    assert {item["id"] for item in all_rows.json()["data"]["items"]} == {
        "sess-visible",
        "sess-hidden",
    }


@pytest.mark.asyncio
async def test_cancel_skips_task_from_another_project(api_client, db_env, seed_base, monkeypatch):
    tool = seed_base.tools["boltz2-structure-prediction"]
    async with db_env.factory() as db:
        db.add(
            Project(
                id="project-2",
                organization_id="org-1",
                created_by="user-1",
                name="另一个项目",
                goal="隔离任务",
                status="active",
            )
        )
        db.add(
            Task(
                id="task-foreign",
                user_id="user-1",
                project_id="project-2",
                tool_id=tool["tool_id"],
                tool_version_id=tool["version_id"],
                name="外部项目任务",
                status="RUNNING",
                priority="normal",
            )
        )
        await db.commit()
    plan = _plan(
        status="running",
        approved=True,
        steps=[_step("s1", status="waiting", task_id="task-foreign")],
    )
    await _add_session(
        db_env,
        session_id="sess-cancel-foreign",
        status="running",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    canceled: list[str] = []

    async def fake_cancel(db, *, task, current_user, direct_runner):
        canceled.append(str(task.id))

    monkeypatch.setattr(agent_api, "cancel_platform_task", fake_cancel)
    response = await api_client.post("/api/v1/agent/sessions/sess-cancel-foreign/cancel")
    assert response.status_code == 200
    assert canceled == []
    row = await _read_session(db_env, "sess-cancel-foreign")
    assert row.status == "canceled"
    assert row.state["plans"][0]["steps"][0]["status"] == "skipped"


# ---------------------------------------------------------------------------
# Blocking 4：active_turn / turn_id 轮次隔离
# ---------------------------------------------------------------------------


def _active_state(turn_id: str, *, revision: int = 3) -> dict:
    return {
        "active_turn": {
            "id": turn_id,
            "message_id": "msg-active",
            "previous_status": "success",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
        "previous_status": "success",
        "revision": revision,
    }


@pytest.mark.asyncio
async def test_post_message_rejects_non_stale_active_turn(api_client, db_env):
    await _add_session(
        db_env,
        session_id="sess-active",
        status="planning",
        state=_active_state("turn-current"),
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-active/messages", json={"content": "插一条"}
    )
    assert response.status_code == 409
    row = await _read_session(db_env, "sess-active")
    assert row.state["revision"] == 3
    assert row.state["active_turn"]["id"] == "turn-current"


@pytest.mark.asyncio
async def test_stop_clears_active_turn_and_marks_streaming(api_client, db_env):
    await _add_session(
        db_env,
        session_id="sess-stop-active",
        status="planning",
        state=_active_state("turn-stop"),
    )
    async with db_env.factory() as db:
        message = AgentMessage(
            session_id="sess-stop-active",
            role="assistant",
            content="半截",
            meta={
                "kind": "chat",
                "streaming": True,
                "stopped": False,
                "thinking": {
                    "status": "thinking",
                    "duration_ms": 1200,
                    "steps": [{"id": "reasoning", "label": "推理", "status": "running"}],
                },
            },
        )
        db.add(message)
        await db.commit()
    response = await api_client.post("/api/v1/agent/sessions/sess-stop-active/stop")
    assert response.status_code == 200
    session = response.json()["data"]["session"]
    assert session["status"] == "success"
    assert session["revision"] == 4
    row = await _read_session(db_env, "sess-stop-active")
    assert row.state["active_turn"] is None
    messages = await _read_messages(db_env, "sess-stop-active")
    meta = messages[-1].meta
    assert meta["streaming"] is False
    assert meta["stopped"] is True
    assert meta["thinking"]["status"] == "done"
    assert meta["thinking"]["duration_sec"] == 1.2


@pytest.mark.asyncio
async def test_persist_message_isolates_previous_turn(db_env, seed_base, monkeypatch):
    monkeypatch.setattr(agent_api, "async_session_factory", db_env.factory)
    await _add_session(
        db_env,
        session_id="sess-turn",
        status="planning",
        state=_active_state("turn-new", revision=3),
    )
    async with db_env.factory() as db:
        message = AgentMessage(
            session_id="sess-turn",
            role="assistant",
            content="",
            meta={"kind": "chat", "streaming": True, "stopped": False},
        )
        db.add(message)
        await db.commit()
        message_id = message.id

    stale_meta = {"kind": "chat", "streaming": True, "stopped": False}
    ok = await agent_api._persist_message(
        message_id, "旧轮次内容", stale_meta, session_id="sess-turn", turn_id="turn-old"
    )
    assert ok is False
    async with db_env.factory() as db:
        row = await db.get(AgentMessage, message_id)
        assert row.content == ""
        row.meta = {**row.meta, "stopped": True}
        await db.commit()

    ok = await agent_api._persist_message(
        message_id, "已停止内容", stale_meta, session_id="sess-turn", turn_id="turn-new"
    )
    assert ok is False

    async with db_env.factory() as db:
        row = await db.get(AgentMessage, message_id)
        row.meta = {**row.meta, "stopped": False}
        await db.commit()

    ok = await agent_api._persist_message(
        message_id, "新内容", stale_meta, session_id="sess-turn", turn_id="turn-new"
    )
    assert ok is True
    async with db_env.factory() as db:
        row = await db.get(AgentMessage, message_id)
        assert row.content == "新内容"
        session_row = await db.get(AgentSession, "sess-turn")
        assert session_row.state["revision"] == 4


@pytest.mark.asyncio
async def test_next_stream_line_times_out_and_honors_cancel():
    class Hanging:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(3600)

    with pytest.raises(asyncio.TimeoutError):
        await llm_mod._next_stream_line(Hanging(), None, 0.01)

    cancel_event = asyncio.Event()
    cancel_event.set()
    result = await llm_mod._next_stream_line(Hanging(), cancel_event, 5)
    assert result is llm_mod._STREAM_END


def test_thinking_always_has_duration_sec():
    thinking = agent_api._thinking_of({})
    assert thinking["duration_ms"] == 0
    assert thinking["duration_sec"] == 0.0


# ---------------------------------------------------------------------------
# Major 1：上下文 id 字段
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_exposes_protein_and_recent_task_ids(db_env, seed_base):
    tool = seed_base.tools["boltz2-structure-prediction"]
    async with db_env.factory() as db:
        target = Target(
            project_id="project-1",
            created_by="user-1",
            name="RIPK1",
            gene_name="RIPK1",
        )
        db.add(target)
        await db.flush()
        protein = Protein(
            target_id=target.id,
            name="RIPK1 全长",
            sequence="MKTIIALSYIFCLVFADYKDDDDK",
            seq_length=25,
        )
        task = Task(
            user_id="user-1",
            project_id="project-1",
            tool_id=tool["tool_id"],
            tool_version_id=tool["version_id"],
            name="历史结构预测",
            status="SUCCESS",
            priority="normal",
        )
        db.add_all([protein, task])
        await db.commit()
        protein_id = protein.id
        task_id = task.id

        context = await context_mod.build_project_context(db, "project-1")

    assert context["proteins"][0]["id"] == protein_id
    assert context["proteins"][0]["protein_id"] == protein_id
    assert context["recent_tasks"][0]["id"] == task_id


# ---------------------------------------------------------------------------
# Major 2/3：总结占位消息与收尾
# ---------------------------------------------------------------------------


def _summary_seed_state(message_id: str, *, model: str = "group/hy4") -> dict:
    plan = _plan(status="success", approved=True, steps=[_step("s1", status="success")])
    plan.update(
        run_generation=1,
        summary_generated=True,
        summary_generation=1,
        summary_message_id=message_id,
    )
    return {
        "plans": [plan],
        "active_plan_id": "plan_1",
        "model": model,
        "revision": 4,
    }


@pytest.mark.asyncio
async def test_finalize_creates_summary_placeholder_atomically(db_env, seed_base, monkeypatch):
    plan = _plan(
        status="running",
        approved=True,
        steps=[
            _step(
                "s1",
                tool_slug="boltz2-structure-prediction",
                status="success",
                outputs={"kind": "structure"},
            )
        ],
    )
    plan["run_generation"] = 1
    await _add_session(
        db_env,
        session_id="sess-summary-placeholder",
        status="running",
        state={"plans": [plan], "active_plan_id": "plan_1", "model": "group/hy4", "revision": 2},
    )
    triggers: list[tuple] = []
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: triggers.append(trigger))

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-summary-placeholder")

    assert running is False
    row = await _read_session(db_env, "sess-summary-placeholder")
    stored = row.state["plans"][0]
    assert stored["status"] == "success"
    assert stored["summary_generated"] is True
    assert stored["summary_generation"] == 1
    assert stored["summary_message_id"]
    assert row.state["revision"] > 2
    assert len(triggers) == 1
    session_id, plan_id, message_id, generation, model_id = triggers[0]
    assert session_id == "sess-summary-placeholder"
    assert plan_id == "plan_1"
    assert message_id == stored["summary_message_id"]
    assert generation == 1
    assert model_id == "group/hy4"
    messages = await _read_messages(db_env, "sess-summary-placeholder")
    summary = next(message for message in messages if message.id == message_id)
    assert summary.meta["kind"] == "summary"
    assert summary.meta["streaming"] is True
    assert summary.meta["run_generation"] == 1
    assert summary.meta["model"] == "group/hy4"


@pytest.mark.asyncio
async def test_summary_generation_uses_plan_model_and_finalizes(db_env, seed_base, monkeypatch):
    import app.database.session as db_session_mod

    async with db_env.factory() as db:
        message = AgentMessage(
            session_id="sess-summary-ok",
            role="assistant",
            content="",
            meta={
                "kind": "summary",
                "streaming": True,
                "stopped": False,
                "plan_id": "plan_1",
                "run_generation": 1,
                "thinking": {"status": "thinking", "steps": []},
            },
        )
        db.add(message)
        await db.commit()
        message_id = message.id
    await _add_session(
        db_env,
        session_id="sess-summary-ok",
        status="success",
        state=_summary_seed_state(message_id),
    )
    monkeypatch.setattr(db_session_mod, "async_session_factory", db_env.factory)
    models: list[str | None] = []

    async def fake_stream(messages, *, model=None, max_tokens=4096, cancel_event=None):
        models.append(model)
        yield {"type": "content", "text": "全流程结果良好。\n[SUGGESTIONS]\n[\"查看结果\"]"}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_stream)
    await engine_mod.generate_plan_summary(
        "sess-summary-ok", "plan_1", message_id, 1, "group/hy4"
    )

    assert models == ["group/hy4"]
    async with db_env.factory() as db:
        row = await db.get(AgentMessage, message_id)
        assert row.meta["streaming"] is False
        assert row.meta["model"] == "group/hy4"
        assert row.meta["suggestions"] == ["查看结果"]
        assert row.meta["thinking"]["status"] == "done"
        assert "duration_sec" in row.meta["thinking"]
        assert "全流程结果良好" in row.content
        session_row = await db.get(AgentSession, "sess-summary-ok")
        assert session_row.state["revision"] > 4


@pytest.mark.asyncio
async def test_summary_failure_falls_back_and_still_finalizes(db_env, seed_base, monkeypatch):
    import app.database.session as db_session_mod

    async with db_env.factory() as db:
        message = AgentMessage(
            session_id="sess-summary-fail",
            role="assistant",
            content="",
            meta={
                "kind": "summary",
                "streaming": True,
                "stopped": False,
                "plan_id": "plan_1",
                "run_generation": 1,
                "thinking": {"status": "thinking", "steps": []},
            },
        )
        db.add(message)
        await db.commit()
        message_id = message.id
    await _add_session(
        db_env,
        session_id="sess-summary-fail",
        status="success",
        state=_summary_seed_state(message_id),
    )
    monkeypatch.setattr(db_session_mod, "async_session_factory", db_env.factory)
    chat_models: list[str | None] = []

    async def broken_stream(messages, *, model=None, max_tokens=4096, cancel_event=None):
        raise RuntimeError("网关错误")
        yield  # pragma: no cover

    async def broken_chat(messages, *, model=None, **kwargs):
        chat_models.append(model)
        raise RuntimeError("网关仍然错误")

    monkeypatch.setattr(llm_mod, "chat_stream_events", broken_stream)
    monkeypatch.setattr(llm_mod, "chat", broken_chat)
    await engine_mod.generate_plan_summary(
        "sess-summary-fail", "plan_1", message_id, 1, "group/hy4"
    )

    assert chat_models == ["group/hy4"]
    async with db_env.factory() as db:
        row = await db.get(AgentMessage, message_id)
        assert row.meta["streaming"] is False
        assert row.meta["thinking"]["status"] == "done"
        assert "生成失败" in row.content


# ---------------------------------------------------------------------------
# Major 6：统一计划 schema 校验
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_plan_rejects_type_and_range_errors(api_client, db_env):
    plan = _plan(
        steps=[_step("s1", tool_slug="boltz2-structure-prediction", params={"sampling_steps": 50})]
    )
    await _add_session(
        db_env,
        session_id="sess-schema-range",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    for bad_params in (
        {"sampling_steps": 9999},
        {"sampling_steps": 0},
        {"sampling_steps": "abc"},
    ):
        response = await api_client.patch(
            "/api/v1/agent/sessions/sess-schema-range/plans/plan_1",
            json={"steps": [{"key": "s1", "params": bad_params}]},
        )
        assert response.status_code == 400, bad_params
    row = await _read_session(db_env, "sess-schema-range")
    assert row.state["plans"][0]["steps"][0]["params"] == {"sampling_steps": 50}


@pytest.mark.asyncio
async def test_patch_plan_enforces_required_and_enum(api_client, db_env):
    plan = _plan(steps=[_step("s1")])
    await _add_session(
        db_env,
        session_id="sess-schema-required",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    cases = [
        ({}, 400),
        ({"mode": "invalid"}, 400),
        ({"mode": "fast", "count": 9}, 400),
        ({"mode": "accurate", "count": 3}, 200),
    ]
    for params, expected in cases:
        response = await api_client.patch(
            "/api/v1/agent/sessions/sess-schema-required/plans/plan_1",
            json={"steps": [{"key": "s1", "tool_slug": "demo-required-params", "params": params}]},
        )
        assert response.status_code == expected, params
    row = await _read_session(db_env, "sess-schema-required")
    step = row.state["plans"][0]["steps"][0]
    assert step["tool_slug"] == "demo-required-params"
    assert step["params"] == {"mode": "accurate", "count": 3}


@pytest.mark.asyncio
async def test_patch_plan_rejects_duplicate_keys_and_unknown_tool(api_client, db_env):
    duplicate = _plan(steps=[_step("s1"), _step("s1")])
    await _add_session(
        db_env,
        session_id="sess-schema-dup",
        status="awaiting_approval",
        state={"plans": [duplicate], "active_plan_id": "plan_1"},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-schema-dup/plans/plan_1", json={"steps": []}
    )
    assert response.status_code == 400

    normal = _plan(steps=[_step("s1")])
    await _add_session(
        db_env,
        session_id="sess-schema-tool",
        status="awaiting_approval",
        state={"plans": [normal], "active_plan_id": "plan_1"},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-schema-tool/plans/plan_1",
        json={"steps": [{"key": "s1", "tool_slug": "ghost-tool"}]},
    )
    assert response.status_code == 400

    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-schema-tool/plans/plan_1",
        json={"protein_id": "protein-ghost"},
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Major 10：表格总行数与预览行分离
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summarize_uses_real_total_rows(db_env, seed_base, monkeypatch):
    async def fake_outputs(db, task_id):
        return [
            SimpleNamespace(
                standard_type="molecule_table",
                version_id="av-total",
                metrics_json={},
                summary_json={},
            )
        ]

    async def fake_read_table(db, version_id, max_rows=50):
        header = ["SMILES", "Score"]
        body = [[f"C{i}", "0.9"] for i in range(50)]
        return header, body, 60

    monkeypatch.setattr(engine_mod, "artifact_outputs_for_task", fake_outputs)
    monkeypatch.setattr(engine_mod, "_read_table", fake_read_table)
    task = SimpleNamespace(
        id="task-total",
        outputs=SimpleNamespace(result={"result": {"metrics": {"generated_count": 42}}}),
    )
    step = {"key": "s1", "tool_slug": "lddm-pocket-ligand-generation", "stage": "generation"}
    summary = await engine_mod.summarize_step_outputs(None, task, step)
    assert summary["total_rows"] == 60
    assert summary["preview_row_count"] == 50
    assert len(summary["rows"]) == 50
    assert {"label": "分子数", "value": "60"} in summary["metrics"]


def test_curated_models_include_deploy_model(monkeypatch):
    monkeypatch.setenv("AGENT_LLM_MODEL", "group/deploy-custom")
    configured = llm_mod.llm_settings()["model"]
    assert "group/deploy-custom" in llm_mod.model_ids(configured)
    items = llm_mod.list_curated_models(configured)
    assert any(item["id"] == "group/deploy-custom" for item in items)


# ---------------------------------------------------------------------------
# Wave 3c：MissingGreenlet 回归（真实 ORM 对象跨行锁/commit 存活）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_locked_reload_keeps_real_user_attributes_usable(db_env, seed_base):
    """重新取行锁不得把调用方持有的真实 ``User`` 置过期。

    旧实现里的 ``db.expire_all()`` 会让下面 ``user.email`` 触发隐式懒加载，
    在纯异步上下文直接抛 ``MissingGreenlet``。
    """
    await _add_session(db_env, session_id="sess-lock-user", status="idle")
    async with db_env.factory() as db:
        user = await db.get(User, "user-1")
        assert user is not None
        row = await agent_api._load_session_locked(db, "sess-lock-user", user)
        assert row is not None
        await db.commit()
        row = await agent_api._load_session_locked(db, "sess-lock-user", user)
        assert row is not None
        assert user.id == "user-1"
        assert user.email == "tester@example.com"
        assert user.role == "admin"


@pytest.mark.asyncio
async def test_engine_locked_reload_keeps_real_task_attributes_usable(db_env, seed_base):
    tool = seed_base.tools["boltz2-structure-prediction"]
    async with db_env.factory() as db:
        db.add(
            Task(
                id="task-lock-real",
                user_id="user-1",
                project_id="project-1",
                tool_id=tool["tool_id"],
                tool_version_id=tool["version_id"],
                name="真实任务",
                status="RUNNING",
                priority="normal",
            )
        )
        await db.commit()
    await _add_session(db_env, session_id="sess-lock-task", status="idle")
    async with db_env.factory() as db:
        task = await db.get(Task, "task-lock-real")
        assert task is not None
        assert await engine_mod._load_locked_session(db, "sess-lock-task") is not None
        await db.commit()
        assert await engine_mod._load_locked_session(db, "sess-lock-task") is not None
        assert str(task.id) == "task-lock-real"
        assert str(task.project_id) == "project-1"
        assert str(task.status) == "RUNNING"


@pytest.mark.asyncio
async def test_advance_success_path_with_real_task_does_not_raise(db_env, seed_base, monkeypatch):
    """真实 ``Task`` 走完 success 写回（commit → 读产物 → 重锁）不得抛 MissingGreenlet。"""
    tool = seed_base.tools["boltz2-structure-prediction"]
    finished = datetime.now(timezone.utc)
    async with db_env.factory() as db:
        db.add(
            Task(
                id="task-success-real",
                user_id="user-1",
                project_id="project-1",
                tool_id=tool["tool_id"],
                tool_version_id=tool["version_id"],
                name="已完成任务",
                status="SUCCESS",
                priority="normal",
                progress=100,
                started_at=finished - timedelta(seconds=5),
                finished_at=finished,
            )
        )
        await db.commit()

    state = await _pending_running_state(status="waiting", task_id="task-success-real")
    await _add_session(db_env, session_id="sess-success-real", status="running", state=state)

    async def empty_outputs(db, task_id):
        return []

    monkeypatch.setattr(engine_mod, "artifact_outputs_for_task", empty_outputs)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-success-real")

    assert running is False
    row = await _read_session(db_env, "sess-success-real")
    assert row.status == "success"
    step = row.state["plans"][0]["steps"][0]
    assert step["status"] == "success"
    assert step["progress"] == 100


@pytest.mark.asyncio
async def test_advance_cancels_orphan_with_real_task_when_session_deleted(
    db_env, seed_base, monkeypatch
):
    """提交期间会话被删除时，必须用纯值兜底回收孤儿任务。"""
    tool = seed_base.tools["boltz2-structure-prediction"]
    await _add_session(
        db_env, session_id="sess-orphan-real", status="running", state=await _pending_running_state()
    )
    canceled: list[str] = []

    async def fake_submit(db, session_row, step, available, actor_user_id):
        task = Task(
            id="task-orphan-real",
            user_id="user-1",
            project_id="project-1",
            tool_id=tool["tool_id"],
            tool_version_id=tool["version_id"],
            name="孤儿任务",
            status="PENDING",
            priority="normal",
        )
        db.add(task)
        await db.commit()
        return task

    real_load = engine_mod._load_locked_session
    calls = {"count": 0}

    async def fake_load(db, session_id):
        calls["count"] += 1
        if calls["count"] == 1:
            return await real_load(db, session_id)
        # 模拟提交期间会话被删除：重新加锁拿到 None。
        return None

    async def fake_cancel(db, *, task, current_user, direct_runner):
        canceled.append(str(task.id))

    monkeypatch.setattr(engine_mod, "submit_step", fake_submit)
    monkeypatch.setattr(engine_mod, "_load_locked_session", fake_load)
    monkeypatch.setattr(engine_mod, "cancel_platform_task", fake_cancel)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-orphan-real")

    assert running is False
    assert canceled == ["task-orphan-real"]


# ---------------------------------------------------------------------------
# Wave 3c：审批 action 严格性与非活跃计划驳回
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_action", [False, "", 0, None])
async def test_approve_rejects_falsy_action(api_client, db_env, bad_action):
    await _add_session(db_env, session_id="sess-falsy-action", status="awaiting_approval")
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-falsy-action/approve",
        json={"action": bad_action},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_reject_inactive_plan_does_not_touch_active_plan(api_client, db_env):
    active = _plan(plan_id="plan_new", steps=[_step("s1")])
    inactive = _plan(plan_id="plan_old", steps=[_step("s0")])
    await _add_session(
        db_env,
        session_id="sess-reject-inactive",
        status="awaiting_approval",
        state={"plans": [inactive, active], "active_plan_id": "plan_new", "revision": 5},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-reject-inactive/approve",
        json={"action": "reject", "plan_id": "plan_old"},
    )
    assert response.status_code == 200
    row = await _read_session(db_env, "sess-reject-inactive")
    assert row.status == "awaiting_approval"
    assert row.state["active_plan_id"] == "plan_new"
    plans = {plan["id"]: plan for plan in row.state["plans"]}
    assert plans["plan_old"]["rejected"] is True
    assert plans["plan_old"]["approved"] is False
    assert plans["plan_old"]["status"] == "canceled"
    assert plans["plan_new"]["rejected"] is False
    assert plans["plan_new"]["status"] == "awaiting_approval"
    assert row.state["revision"] == 6


# ---------------------------------------------------------------------------
# Wave 3c：取消不误伤历史 success 计划 / planning 残影自愈
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_in_planning_preserves_success_plan_and_restores_status(api_client, db_env):
    success = _plan(plan_id="plan_success", status="success", approved=True, steps=[_step("s1", status="success")])
    await _add_session(
        db_env,
        session_id="sess-cancel-planning",
        status="planning",
        state={
            "plans": [success],
            "active_plan_id": "plan_success",
            "previous_status": "success",
            "revision": 3,
        },
    )
    response = await api_client.post("/api/v1/agent/sessions/sess-cancel-planning/cancel")
    assert response.status_code == 200
    row = await _read_session(db_env, "sess-cancel-planning")
    assert row.status == "success"
    stored = row.state["plans"][0]
    assert stored["status"] == "success"
    assert stored["approved"] is True
    assert row.state["revision"] == 4


@pytest.mark.asyncio
async def test_get_session_heals_stale_planning_without_active_turn(api_client, db_env):
    await _add_session(
        db_env,
        session_id="sess-stale-planning",
        status="planning",
        state={"previous_status": "success", "revision": 2},
    )
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-stale-planning")
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=600)
        await db.commit()

    response = await api_client.get("/api/v1/agent/sessions/sess-stale-planning")
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "success"
    row = await _read_session(db_env, "sess-stale-planning")
    assert row.status == "success"
    assert row.state["revision"] == 3


# ---------------------------------------------------------------------------
# Wave 3c：总结占位消息 stale 收尾 / 重命名 revision
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_summary_generation_finalizes_placeholder(db_env, seed_base, monkeypatch):
    import app.database.session as db_session_mod

    async with db_env.factory() as db:
        message = AgentMessage(
            session_id="sess-stale-summary",
            role="assistant",
            content="",
            meta={
                "kind": "summary",
                "streaming": True,
                "stopped": False,
                "plan_id": "plan_1",
                "run_generation": 2,
                "thinking": {
                    "status": "thinking",
                    "steps": [{"id": "x", "label": "旧", "status": "running"}],
                },
            },
        )
        db.add(message)
        await db.commit()
        message_id = message.id
    plan = _plan(status="success", approved=True, steps=[_step("s1", status="success")])
    plan.update(
        run_generation=2,
        summary_generated=True,
        summary_generation=2,
        summary_message_id=message_id,
    )
    await _add_session(
        db_env,
        session_id="sess-stale-summary",
        status="success",
        state={"plans": [plan], "active_plan_id": "plan_1", "revision": 4},
    )

    async def forbidden_stream(*args, **kwargs):
        raise AssertionError("旧世代总结不得调用模型")
        yield  # pragma: no cover

    monkeypatch.setattr(llm_mod, "chat_stream_events", forbidden_stream)
    monkeypatch.setattr(db_session_mod, "async_session_factory", db_env.factory)
    # 传入旧 run_generation=1，与计划里的 2 不一致 → 直接作废。
    await engine_mod.generate_plan_summary("sess-stale-summary", "plan_1", message_id, 1, "group/hy4")

    async with db_env.factory() as db:
        stored = await db.get(AgentMessage, message_id)
        assert stored.meta["streaming"] is False
        assert stored.meta["stopped"] is True
        assert stored.meta["thinking"]["status"] == "done"
        session_row = await db.get(AgentSession, "sess-stale-summary")
        assert session_row.state["revision"] == 5
    assert message_id not in engine_mod._active_summaries


@pytest.mark.asyncio
async def test_rename_session_bumps_revision(api_client, db_env):
    await _add_session(
        db_env,
        session_id="sess-rename-rev",
        status="idle",
        title="旧标题",
        state={"revision": 3},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-rename-rev", json={"title": "新标题"}
    )
    assert response.status_code == 200
    assert response.json()["data"]["revision"] == 4
    row = await _read_session(db_env, "sess-rename-rev")
    assert row.state["revision"] == 4


# ---------------------------------------------------------------------------
# Wave 3c：完整 parameters_schema 校验（不受 20 字段截断影响）
# ---------------------------------------------------------------------------


def _wide_tool_spec(total: int = 22) -> dict:
    properties = {
        f"p{index}": {"type": "integer", "minimum": 1, "maximum": 10}
        for index in range(total)
    }
    return {
        "slug": "wide-schema-tool",
        "name": "宽参数工具",
        "category": "generation",
        "properties": properties,
        "inputs": [],
        "outputs": [{"name": "molecules", "type": "molecule_table@1"}],
    }


@pytest.mark.asyncio
async def test_validate_plan_uses_full_schema_beyond_compact_limit():
    spec = _wide_tool_spec(22)
    compact_properties = {
        name: spec["properties"][name] for name in list(spec["properties"])[:20]
    }
    catalog = [
        {
            "slug": spec["slug"],
            "name": spec["name"],
            "category": spec["category"],
            "params": list(spec["properties"]),
            "params_schema": compact_properties,
            "required": [],
        }
    ]
    plan = {
        "steps": [
            {
                "key": "s1",
                "title": "宽参数步骤",
                "tool_slug": spec["slug"],
                "params": {"p21": "oops", "ghost_param": 1},
            }
        ]
    }
    errors_without_full = plan_mod.validate_plan_definition(plan, catalog)
    # 只有精简 schema 时第 21 个字段根本不在 properties 里，无法校验类型。
    assert not any("p21" in error for error in errors_without_full)

    full_schema = {
        "type": "object",
        "properties": spec["properties"],
        "required": [],
    }
    errors = plan_mod.validate_plan_definition(
        plan, catalog, param_schemas={spec["slug"]: full_schema}
    )
    assert any("p21" in error and "类型" in error for error in errors)
    assert any("ghost_param" in error and "未知参数" in error for error in errors)


@pytest.mark.asyncio
async def test_approve_validates_full_schema_from_real_tool_version(api_client, db_env, monkeypatch):
    spec = _wide_tool_spec(22)
    async with db_env.factory() as db:
        await _add_tool(db, spec)
        await db.commit()

    plan = _plan(steps=[_step("s1", tool_slug=spec["slug"], params={"p21": "oops"})])
    await _add_session(
        db_env,
        session_id="sess-wide-schema",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )

    async def noop_advance(db, session_id):
        return False

    async def noop_run(session_id, **kwargs):
        return None

    monkeypatch.setattr(engine_mod, "advance_once", noop_advance)
    monkeypatch.setattr(engine_mod, "run_until_done", noop_run)
    response = await api_client.post("/api/v1/agent/sessions/sess-wide-schema/approve", json={})
    assert response.status_code == 400
    assert "p21" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Wave 3c：表格解析（引号内换行）与截断语义
# ---------------------------------------------------------------------------


class _FakeChunkStream:
    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


class _FakeStorage:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    def open_stream(self, key, chunk_size=64 * 1024):
        return _FakeChunkStream(self._chunks)


class _FakeTableDb:
    async def get(self, model, pk):
        return SimpleNamespace(storage_key="tables/demo.csv")


@pytest.mark.asyncio
async def test_read_table_parses_quoted_multiline_cells(monkeypatch):
    import app.storage.factory as storage_factory

    text = 'SMILES,note\nCCO,"line one\nline two"\nCCN,ok\n'
    chunks = [text[:12].encode(), text[12:30].encode(), text[30:].encode()]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    header, body, total_rows, truncated = await engine_mod._read_table(
        _FakeTableDb(), "version-1", max_rows=10
    )
    assert header == ["SMILES", "note"]
    assert total_rows == 2
    assert truncated is False
    assert body[0] == ["CCO", "line one\nline two"]
    assert body[1] == ["CCN", "ok"]


@pytest.mark.asyncio
async def test_read_table_marks_truncation(monkeypatch):
    import app.storage.factory as storage_factory

    monkeypatch.setattr(engine_mod, "MAX_TABLE_BYTES", 20)
    chunks = [b"SMILES,note\n", b"CCO,very-long-note-that-overflows\n"]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    header, body, total_rows, truncated = await engine_mod._read_table(
        _FakeTableDb(), "version-2", max_rows=10
    )
    assert truncated is True
    assert header == ["SMILES", "note"]
    assert body == []


@pytest.mark.asyncio
async def test_summarize_truncated_table_does_not_claim_exact_total(db_env, seed_base, monkeypatch):
    async def fake_outputs(db, task_id):
        return [
            SimpleNamespace(
                standard_type="molecule_table",
                version_id="av-truncated",
                metrics_json={},
                summary_json={},
            )
        ]

    async def fake_read_table(db, version_id, max_rows=50):
        header = ["SMILES", "Score"]
        body = [[f"C{i}", "0.9"] for i in range(50)]
        return header, body, 999, True

    monkeypatch.setattr(engine_mod, "artifact_outputs_for_task", fake_outputs)
    monkeypatch.setattr(engine_mod, "_read_table", fake_read_table)
    task = SimpleNamespace(id="task-truncated", outputs=SimpleNamespace(result={"result": {"metrics": {}}}))
    step = {"key": "s1", "tool_slug": "lddm-pocket-ligand-generation", "stage": "generation"}
    summary = await engine_mod.summarize_step_outputs(None, task, step)
    assert summary["total_rows_truncated"] is True
    assert "total_rows" not in summary
    assert summary["scanned_rows"] == 999
    assert all(item["label"] != "分子数" for item in summary["metrics"])


# ---------------------------------------------------------------------------
# Wave 3c：thinking 时长双单位补齐
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_models_list_matches_validation_allowlist(api_client, monkeypatch):
    """``GET /agent/models`` 返回的 id 必须与 ``_validate_model`` 的白名单一致。"""
    monkeypatch.setenv("AGENT_LLM_MODEL", "group/hy4")
    response = await api_client.get("/api/v1/agent/models")
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]["items"]}
    assert ids == llm_mod.model_ids("group/hy4")
    for model_id in ids:
        assert agent_api._validate_model(model_id, "group/hy4") == model_id


def test_serialize_message_normalizes_thinking_durations():
    message = SimpleNamespace(
        id="msg-1",
        role="assistant",
        content="",
        created_at=None,
        meta={"thinking": {"status": "done", "duration_ms": 1500}},
    )
    thinking = agent_api._serialize_message(message)["thinking"]
    assert thinking["duration_ms"] == 1500
    assert thinking["duration_sec"] == 1.5

    message.meta = {"thinking": {"status": "done", "duration_sec": 2.0}}
    thinking = agent_api._serialize_message(message)["thinking"]
    assert thinking["duration_ms"] == 2000
    assert thinking["duration_sec"] == 2.0


# ---------------------------------------------------------------------------
# Wave 3e：崩溃窗口按 claim 找回任务，禁止重复提交
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_step_attaches_dispatch_claim_metadata(db_env, seed_base, monkeypatch):
    plan = _plan(
        status="running",
        approved=True,
        steps=[
            _step(
                "s1",
                tool_slug="boltz2-structure-prediction",
                status="dispatching",
                dispatch_claim_id="claim-meta-1",
            )
        ],
    )
    plan["run_generation"] = 3
    await _add_session(
        db_env,
        session_id="sess-submit-meta",
        status="running",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    captured: dict = {}

    async def fake_create(*, db, current_user, task_data, extra_data=None):
        captured["extra_data"] = extra_data
        return SimpleNamespace(id="task-meta-1")

    monkeypatch.setattr(engine_mod, "create_and_schedule_tool_task", fake_create)
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-submit-meta")
        task = await engine_mod.submit_step(
            db,
            session_row=row,
            step=plan["steps"][0],
            available={},
            actor_user_id="user-1",
        )

    assert task is not None
    assert captured["extra_data"] == {
        "agent_dispatch_claim_id": "claim-meta-1",
        "agent_session_id": "sess-submit-meta",
        "agent_plan_id": "plan_1",
        "agent_step_key": "s1",
        "agent_run_generation": 3,
    }


@pytest.mark.asyncio
async def test_advance_recovers_existing_task_by_dispatch_claim(db_env, seed_base, monkeypatch):
    """租约过期但 Task 已按同一 claim 建出：回填 task_id 转 waiting，不得重提。"""
    tool = seed_base.tools["boltz2-structure-prediction"]
    claim_id = str(uuid.uuid4())
    expired = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    state = await _pending_running_state(
        status="dispatching",
        dispatch_claim_id=claim_id,
        dispatch_claimed_at=expired,
        attempt=1,
    )
    await _add_session(db_env, session_id="sess-recover-claim", status="running", state=state)
    async with db_env.factory() as db:
        db.add(
            Task(
                id="task-recovered",
                user_id="user-1",
                project_id="project-1",
                tool_id=tool["tool_id"],
                tool_version_id=tool["version_id"],
                name="崩溃窗口已建任务",
                status="PENDING",
                priority="normal",
                extra_data={
                    "agent_dispatch_claim_id": claim_id,
                    "agent_session_id": "sess-recover-claim",
                    "agent_plan_id": "plan_1",
                    "agent_step_key": "s1",
                    "agent_run_generation": 1,
                },
            )
        )
        await db.commit()

    async def forbidden_submit(*args, **kwargs):
        raise AssertionError("命中已有 claim 任务时不得重复提交")

    monkeypatch.setattr(engine_mod, "submit_step", forbidden_submit)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-recover-claim")

    assert running is True
    row = await _read_session(db_env, "sess-recover-claim")
    step = row.state["plans"][0]["steps"][0]
    assert step["status"] == "waiting"
    assert step["task_id"] == "task-recovered"
    assert step["started_at"]
    assert step["attempt"] == 1
    assert step["dispatch_claim_id"] == claim_id
    async with db_env.factory() as db:
        tasks = (
            (await db.execute(select(Task).where(Task.project_id == "project-1")))
            .scalars()
            .all()
        )
        assert [str(item.id) for item in tasks] == ["task-recovered"]


# ---------------------------------------------------------------------------
# Wave 3e：客户端参数不做静默过滤，未知键显式 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_plan_rejects_unknown_params(api_client, db_env):
    plan = _plan(steps=[_step("s1", tool_slug="boltz2-structure-prediction")])
    await _add_session(
        db_env,
        session_id="sess-unknown-patch",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-unknown-patch/plans/plan_1",
        json={"steps": [{"key": "s1", "params": {"ghost_param": 1}}]},
    )
    assert response.status_code == 400
    assert "ghost_param" in response.json()["detail"]


@pytest.mark.asyncio
async def test_edited_approve_rejects_unknown_params(api_client, db_env):
    plan = _plan(steps=[_step("s1", tool_slug="boltz2-structure-prediction")])
    await _add_session(
        db_env,
        session_id="sess-unknown-approve",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-unknown-approve/approve",
        json={"steps": [{"key": "s1", "params": {"ghost_param": 1}}]},
    )
    assert response.status_code == 400
    assert "ghost_param" in response.json()["detail"]


@pytest.mark.asyncio
async def test_retry_rejects_unknown_params(api_client, db_env):
    plan = _plan(
        status="failed",
        approved=True,
        steps=[_step("s1", tool_slug="boltz2-structure-prediction", status="failed")],
    )
    await _add_session(
        db_env,
        session_id="sess-unknown-retry",
        status="failed",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-unknown-retry/plans/plan_1/steps/s1/retry",
        json={"params": {"ghost_param": 1}},
    )
    assert response.status_code == 400
    assert "ghost_param" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Wave 3e：截断残行与解析错误
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_table_drops_half_trailing_line_on_truncation(monkeypatch):
    import app.storage.factory as storage_factory

    monkeypatch.setattr(engine_mod, "MAX_TABLE_BYTES", 25)
    chunks = [b"SMILES,note\nCCO,ok\nCC", b"NN,never-read\n"]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    header, body, total_rows, truncated = await engine_mod._read_table(
        _FakeTableDb(), "version-half-line", max_rows=10
    )
    assert truncated is True
    assert header == ["SMILES", "note"]
    assert body == [["CCO", "ok"]]
    assert total_rows == 1


@pytest.mark.asyncio
async def test_read_table_marks_truncated_on_csv_error(monkeypatch):
    import csv as csv_mod

    import app.storage.factory as storage_factory

    chunks = [b"SMILES,note\nCCO-long-field,ok\n"]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    # 把字段长度上限压到「表头能过、数据行过不去」，稳定触发 csv.Error。
    previous_limit = csv_mod.field_size_limit()
    csv_mod.field_size_limit(8)
    try:
        header, body, total_rows, truncated = await engine_mod._read_table(
            _FakeTableDb(), "version-csv-error", max_rows=10
        )
    finally:
        csv_mod.field_size_limit(previous_limit)
    assert truncated is True
    assert header == ["SMILES", "note"]


# ---------------------------------------------------------------------------
# Wave 3e：部署自定义模型与 /models 白名单一致
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_deploy_model_listed_and_accepted_by_messages(
    api_client, db_env, monkeypatch
):
    monkeypatch.setenv("AGENT_LLM_MODEL", "group/deploy-custom")
    models = await api_client.get("/api/v1/agent/models")
    assert models.status_code == 200
    data = models.json()["data"]
    assert data["default_model"] == "group/deploy-custom"
    assert any(item["id"] == "group/deploy-custom" for item in data["items"])

    await _add_session(db_env, session_id="sess-custom-model", status="idle")

    async def noop_turn(*args, **kwargs):
        return None

    monkeypatch.setattr(agent_api, "_process_message_turn", noop_turn)
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-custom-model/messages",
        json={"content": "你好", "model": "group/deploy-custom"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["mode"] == "pending"


@pytest.mark.asyncio
async def test_inline_skills_reach_turn_but_are_not_persisted(
    api_client, db_env, monkeypatch
):
    """请求级 inline_skills 只透传给本轮处理，不写消息内容也不落 meta。"""
    await _add_session(db_env, session_id="sess-inline-skill", status="idle")
    captured: dict = {}

    async def fake_turn(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return None

    monkeypatch.setattr(agent_api, "_process_message_turn", fake_turn)
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-inline-skill/messages",
        json={
            "content": "帮我优化这批分子",
            "inline_skills": [
                {"name": "lead-opt", "content": "SECRET-SKILL-BODY"},
                {"name": "Bad Name", "content": "should-drop"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert captured["kwargs"].get("inline_skills") == [
        {"name": "lead-opt", "content": "SECRET-SKILL-BODY"}
    ]
    assert "SECRET-SKILL-BODY" not in response.text
    assert "inline_skills" not in response.text

    async with db_env.factory() as db:
        rows = (
            await db.execute(
                select(AgentMessage).where(
                    AgentMessage.session_id == "sess-inline-skill"
                )
            )
        ).scalars().all()
    assert rows
    for row in rows:
        assert "SECRET-SKILL-BODY" not in (row.content or "")
        assert "inline_skills" not in (row.meta or {})
        assert "SECRET-SKILL-BODY" not in str(row.meta or {})


# ---------------------------------------------------------------------------
# Wave 3g：claim 找回不受历史任务条数限制；恢复者已绑定的任务不得被取消
# ---------------------------------------------------------------------------


def _history_task(tool: dict, **kwargs) -> Task:
    return Task(
        user_id="user-1",
        project_id="project-1",
        tool_id=tool["tool_id"],
        tool_version_id=tool["version_id"],
        status="PENDING",
        priority="normal",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_dispatch_claim_recovery_survives_more_than_50_history_tasks(
    db_env, seed_base, monkeypatch
):
    """项目历史任务超过 50 条时，较早的 claim 任务同样必须被找回。"""
    tool = seed_base.tools["boltz2-structure-prediction"]
    claim_id = str(uuid.uuid4())
    expired = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    state = await _pending_running_state(
        status="dispatching",
        dispatch_claim_id=claim_id,
        dispatch_claimed_at=expired,
        attempt=1,
    )
    await _add_session(db_env, session_id="sess-claim-51", status="running", state=state)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with db_env.factory() as db:
        # 目标任务最旧（第 1 条入库），后面再堆 54 条历史任务把它挤出「最近 50 条」。
        db.add(
            _history_task(
                tool,
                id="task-claim-51",
                name="崩溃窗口已建任务",
                created_at=base,
                extra_data={
                    "agent_dispatch_claim_id": claim_id,
                    "agent_session_id": "sess-claim-51",
                },
            )
        )
        for index in range(54):
            db.add(
                _history_task(
                    tool,
                    id=f"task-history-{index}",
                    name=f"历史任务 {index}",
                    created_at=base + timedelta(minutes=index + 1),
                    extra_data={"agent_dispatch_claim_id": str(uuid.uuid4())},
                )
            )
        await db.commit()

    async def forbidden_submit(*args, **kwargs):
        raise AssertionError("命中历史 claim 任务时不得重复提交")

    monkeypatch.setattr(engine_mod, "submit_step", forbidden_submit)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-claim-51")

    assert running is True
    row = await _read_session(db_env, "sess-claim-51")
    step = row.state["plans"][0]["steps"][0]
    assert step["status"] == "waiting"
    assert step["task_id"] == "task-claim-51"
    async with db_env.factory() as db:
        tasks = (
            (await db.execute(select(Task).where(Task.project_id == "project-1")))
            .scalars()
            .all()
        )
    assert len(tasks) == 55


@pytest.mark.asyncio
async def test_submit_does_not_cancel_task_already_bound_by_recoverer(
    db_env, seed_base, monkeypatch
):
    """submit 返回后重新加锁，若同一条任务已被恢复者绑定，绝不能取消它。"""
    await _add_session(
        db_env,
        session_id="sess-race-bound",
        status="running",
        state=await _pending_running_state(),
    )
    fake_task = SimpleNamespace(id="task-race-bound")
    canceled: list[object] = []

    async def fake_submit(*args, **kwargs):
        return fake_task

    real_load = engine_mod._load_locked_session
    calls = {"count": 0}

    async def fake_load(db, session_id):
        calls["count"] += 1
        row = await real_load(db, session_id)
        if calls["count"] == 1:
            return row
        state = copy.deepcopy(row.state)
        # 模拟租约恢复者按 claim 找回同一条任务并绑定到 fresh_step；
        # 随后用户取消会话，令本次 submit 的 claim 失效。
        state["plans"][0]["steps"][0]["task_id"] = "task-race-bound"
        return SimpleNamespace(
            id=row.id,
            project_id=row.project_id,
            user_id=row.user_id,
            status="canceled",
            state=state,
        )

    async def fake_cancel(db, task, session_row, plan):
        canceled.append(task)

    monkeypatch.setattr(engine_mod, "submit_step", fake_submit)
    monkeypatch.setattr(engine_mod, "_load_locked_session", fake_load)
    monkeypatch.setattr(engine_mod, "_cancel_task_best_effort", fake_cancel)
    monkeypatch.setattr(engine_mod, "_schedule_summary", lambda trigger: None)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-race-bound")

    assert canceled == []
    assert running is True


# ---------------------------------------------------------------------------
# Wave 3g：sequence 不是未知参数的豁免项；params 非对象必须 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_plan_rejects_sequence_when_schema_lacks_it(api_client, db_env):
    plan = _plan(steps=[_step("s1", tool_slug="boltz2-structure-prediction")])
    await _add_session(
        db_env,
        session_id="sess-sequence-patch",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.patch(
        "/api/v1/agent/sessions/sess-sequence-patch/plans/plan_1",
        json={"steps": [{"key": "s1", "params": {"sequence": "MKT"}}]},
    )
    assert response.status_code == 400
    assert "sequence" in response.json()["detail"]


@pytest.mark.asyncio
async def test_edited_approve_rejects_sequence_when_schema_lacks_it(api_client, db_env):
    plan = _plan(steps=[_step("s1", tool_slug="boltz2-structure-prediction")])
    await _add_session(
        db_env,
        session_id="sess-sequence-approve",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-sequence-approve/approve",
        json={"steps": [{"key": "s1", "params": {"sequence": "MKT"}}]},
    )
    assert response.status_code == 400
    assert "sequence" in response.json()["detail"]


@pytest.mark.asyncio
async def test_non_dict_params_rejected_on_patch_approve_and_retry(api_client, db_env):
    plan = _plan(steps=[_step("s1", tool_slug="boltz2-structure-prediction")])
    await _add_session(
        db_env,
        session_id="sess-params-object",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    patched = await api_client.patch(
        "/api/v1/agent/sessions/sess-params-object/plans/plan_1",
        json={"steps": [{"key": "s1", "params": ["bad"]}]},
    )
    assert patched.status_code == 400
    assert patched.json()["detail"] == "params 必须是 JSON 对象"

    approved = await api_client.post(
        "/api/v1/agent/sessions/sess-params-object/approve",
        json={"steps": [{"key": "s1", "params": ["bad"]}]},
    )
    assert approved.status_code == 400
    assert approved.json()["detail"] == "params 必须是 JSON 对象"

    failed_plan = _plan(
        status="failed",
        approved=True,
        steps=[_step("s1", tool_slug="boltz2-structure-prediction", status="failed")],
    )
    await _add_session(
        db_env,
        session_id="sess-params-retry",
        status="failed",
        state={"plans": [failed_plan], "active_plan_id": "plan_1"},
    )
    retried = await api_client.post(
        "/api/v1/agent/sessions/sess-params-retry/plans/plan_1/steps/s1/retry",
        json={"params": ["bad"]},
    )
    assert retried.status_code == 400
    assert retried.json()["detail"] == "params 必须是 JSON 对象"


# ---------------------------------------------------------------------------
# Wave 3g：截断切在带引号的多行单元格中间时，半条记录不得返回/计数
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_table_drops_half_record_when_truncation_splits_quoted_cell(monkeypatch):
    import app.storage.factory as storage_factory

    full = 'SMILES,note\nCCO,"line one\nline two\nline three"\nCCN,ok\n'
    cut = 'SMILES,note\nCCO,"line one\nline two\nline th'
    assert full.startswith(cut)
    monkeypatch.setattr(engine_mod, "MAX_TABLE_BYTES", len(cut))
    chunks = [cut.encode(), full[len(cut):].encode()]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    header, body, total_rows, truncated = await engine_mod._read_table(
        _FakeTableDb(), "version-quoted-cut", max_rows=10
    )
    assert truncated is True
    assert header == ["SMILES", "note"]
    assert body == []
    assert total_rows == 0


# ---------------------------------------------------------------------------
# Wave 3g：超长部署模型命中清单时不受长度上限误杀
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlong_deploy_model_listed_and_accepted_by_messages(
    api_client, db_env, monkeypatch
):
    long_model = "group/" + "x" * 90
    assert len(long_model) > 80
    monkeypatch.setenv("AGENT_LLM_MODEL", long_model)
    models = await api_client.get("/api/v1/agent/models")
    assert models.status_code == 200
    data = models.json()["data"]
    assert data["default_model"] == long_model
    assert any(item["id"] == long_model for item in data["items"])

    await _add_session(db_env, session_id="sess-long-model", status="idle")

    async def noop_turn(*args, **kwargs):
        return None

    monkeypatch.setattr(agent_api, "_process_message_turn", noop_turn)
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-long-model/messages",
        json={"content": "你好", "model": long_model},
    )
    assert response.status_code == 200
    assert response.json()["data"]["mode"] == "pending"


# ---------------------------------------------------------------------------
# Wave 3i：显式传 params: null 必须 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_explicit_null_params_rejected_on_patch_approve_and_retry(api_client, db_env):
    plan = _plan(steps=[_step("s1", tool_slug="boltz2-structure-prediction")])
    await _add_session(
        db_env,
        session_id="sess-null-patch",
        status="awaiting_approval",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )
    patched = await api_client.patch(
        "/api/v1/agent/sessions/sess-null-patch/plans/plan_1",
        json={"steps": [{"key": "s1", "params": None}]},
    )
    assert patched.status_code == 400
    assert patched.json()["detail"] == "params 必须是 JSON 对象"

    await _add_session(
        db_env,
        session_id="sess-null-approve",
        status="awaiting_approval",
        state={"plans": [copy.deepcopy(plan)], "active_plan_id": "plan_1"},
    )
    approved = await api_client.post(
        "/api/v1/agent/sessions/sess-null-approve/approve",
        json={"steps": [{"key": "s1", "params": None}]},
    )
    assert approved.status_code == 400
    assert approved.json()["detail"] == "params 必须是 JSON 对象"

    failed_plan = _plan(
        status="failed",
        approved=True,
        steps=[_step("s1", tool_slug="boltz2-structure-prediction", status="failed")],
    )
    await _add_session(
        db_env,
        session_id="sess-null-retry",
        status="failed",
        state={"plans": [failed_plan], "active_plan_id": "plan_1"},
    )
    retried = await api_client.post(
        "/api/v1/agent/sessions/sess-null-retry/plans/plan_1/steps/s1/retry",
        json={"params": None},
    )
    assert retried.status_code == 400
    assert retried.json()["detail"] == "params 必须是 JSON 对象"


# ---------------------------------------------------------------------------
# Wave 3i：截断丢弃末条记录时不得误伤已满的预览行 / 已计入的完整记录
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_table_truncated_half_record_beyond_max_rows_keeps_preview(monkeypatch):
    import app.storage.factory as storage_factory

    full = 'SMILES,note\nC1,ok\nC2,ok\nC3,"line one\nline two\nline three"\nC4,ok\n'
    cut = 'SMILES,note\nC1,ok\nC2,ok\nC3,"line one\nline two\nline th'
    assert full.startswith(cut)
    monkeypatch.setattr(engine_mod, "MAX_TABLE_BYTES", len(cut))
    chunks = [cut.encode(), full[len(cut):].encode()]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    header, body, total_rows, truncated = await engine_mod._read_table(
        _FakeTableDb(), "version-cut-beyond-preview", max_rows=2
    )
    assert truncated is True
    assert header == ["SMILES", "note"]
    # 半条 C3 超出 max_rows，本就不在预览里：前 2 条完整行不得被 pop 掉。
    assert body == [["C1", "ok"], ["C2", "ok"]]
    assert total_rows == 2


@pytest.mark.asyncio
async def test_read_table_truncated_whitespace_quote_fragment_keeps_total_rows(monkeypatch):
    import app.storage.factory as storage_factory

    cut = 'SMILES,note\nC1,ok\n"   \n'
    full = cut + "C2,ok\n"
    monkeypatch.setattr(engine_mod, "MAX_TABLE_BYTES", len(cut))
    chunks = [cut.encode(), full[len(cut):].encode()]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    header, body, total_rows, truncated = await engine_mod._read_table(
        _FakeTableDb(), "version-cut-blank-quote", max_rows=10
    )
    assert truncated is True
    assert header == ["SMILES", "note"]
    # 末条是空白引号残行，被 continue 跳过、未计入：前面完整记录的计数不能减。
    assert body == [["C1", "ok"]]
    assert total_rows == 1


# ---------------------------------------------------------------------------
# Wave 3k：csv.Error 发生在下一条残缺字段时，上一条完整记录不得被误删
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_table_csv_error_keeps_previous_complete_record(monkeypatch):
    import csv as csv_mod

    import app.storage.factory as storage_factory

    # 第 1 条记录完整；第 2 条是未闭合引号超长字段，解析时抛 csv.Error，
    # 同时字节上限已在下一块处触发。
    cut = 'SMILES,note\nC1,ok\nC2,"' + "x" * 100 + "\n"
    full = cut + "C3,ok\n"
    monkeypatch.setattr(engine_mod, "MAX_TABLE_BYTES", len(cut))
    chunks = [cut.encode(), full[len(cut):].encode()]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    previous_limit = csv_mod.field_size_limit()
    csv_mod.field_size_limit(8)
    try:
        header, body, total_rows, truncated = await engine_mod._read_table(
            _FakeTableDb(), "version-csv-error-quote", max_rows=10
        )
    finally:
        csv_mod.field_size_limit(previous_limit)
    assert truncated is True
    assert header == ["SMILES", "note"]
    # 抛异常的是下一条，上一条 C1 已完整解析入表，不能被截断收尾误删。
    assert body == [["C1", "ok"]]
    assert total_rows == 1


# ---------------------------------------------------------------------------
# 中间步骤起跑项目产物兜底绑定 + 遗留计划别名兼容
# ---------------------------------------------------------------------------


async def _seed_artifact_version(
    db: AsyncSession,
    *,
    artifact_id: str,
    version_id: str,
    project_id: str = "project-1",
    user_id: str = "user-1",
    standard_type: str,
    name: str,
    filename: str,
    version: int = 1,
    source_task_id: str | None = None,
    sha256: str | None = None,
    created_at: datetime | None = None,
    file_id: str | None = None,
    status: str = "available",
    expires_at: datetime | None = None,
) -> tuple[Artifact, ArtifactVersion]:
    now = created_at or datetime.now(timezone.utc).replace(tzinfo=None)
    artifact = Artifact(
        id=artifact_id,
        project_id=project_id,
        created_by=user_id,
        artifact_type=standard_type,
        semantic_type=standard_type,
        standard_type=standard_type,
        standard_version=1,
        name=name,
        latest_version_id=version_id,
        source_task_id=source_task_id,
        created_at=now,
        updated_at=now,
    )
    ver = ArtifactVersion(
        id=version_id,
        artifact_id=artifact_id,
        created_by=user_id,
        version=version,
        filename=filename,
        size_bytes=128,
        sha256=sha256 or f"{uuid.uuid4().hex}{uuid.uuid4().hex}",
        storage_key=f"artifacts/{version_id}/{filename}",
        status=status,
        expires_at=expires_at,
        source_task_id=source_task_id,
        created_at=now,
        updated_at=now,
    )
    db.add_all([artifact, ver])
    if file_id:
        db.add(
            FileModel(
                id=file_id,
                project_id=project_id,
                owner_id=user_id,
                filename=filename,
                size_bytes=128,
                sha256=ver.sha256,
                storage_backend="local",
                storage_path=f"uploads/{file_id}/{filename}",
            )
        )
        db.add(
            ArtifactVersionFile(
                artifact_version_id=version_id,
                role="primary",
                file_id=file_id,
                is_primary=True,
            )
        )
    await db.flush()
    return artifact, ver


@pytest.mark.asyncio
async def test_submit_step_binds_project_protein_structure_matched_to_target(
    db_env, seed_base, monkeypatch
):
    """直接从口袋预测起跑时，优先按蛋白关联/靶点关键词绑定同项目蛋白结构（跳过无关 STAT6）。"""
    base_time = datetime(2026, 12, 2, 10, 0, 0)
    async with db_env.factory() as db:
        await _add_tool(
            db,
            {
                "slug": "lvpocket-pocket-prediction",
                "name": "LVpocket 口袋预测",
                "category": "pocket",
                "properties": {
                    "model_choice": {"type": "string", "default": "auto"},
                    "device": {"type": "string", "default": "auto"},
                },
                "inputs": [{"name": "protein", "type": "protein_structure@1", "required": True}],
                "outputs": [{"name": "pocket", "type": "binding_pocket@1"}],
            },
        )
        db.add(
            Target(
                id="target-egfr",
                project_id="project-1",
                created_by="user-1",
                name="EGFR",
                gene_name="EGFR",
                uniprot_id="P00533",
            )
        )
        db.add(
            Protein(
                id="prot-egfr",
                target_id="target-egfr",
                name="EGFR kinase domain (P00533 704-1030)",
                sequence="LRILKETEFKKIKVL",
                seq_length=15,
            )
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-egfr",
            version_id="av-egfr-pdb",
            standard_type="protein_structure",
            name="egfr-1m17.pdb",
            filename="egfr-1m17.pdb",
            created_at=base_time - timedelta(hours=1),
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-stat6",
            version_id="av-stat6-pdb",
            standard_type="protein_structure",
            name="stat6.pdb",
            filename="stat6.pdb",
            created_at=base_time,
        )
        await db.commit()

    await _add_session(
        db_env,
        session_id="sess-lvpocket-kw",
        status="running",
        state={
            "plans": [
                {
                    "id": "plan_1",
                    "version": 1,
                    "intent": "EGFR 口袋预测",
                    "protein_id": "prot-egfr",
                    "status": "running",
                    "approved": True,
                    "steps": [
                        {
                            "key": "step1",
                            "title": "LVpocket 口袋预测",
                            "tool_slug": "lvpocket-pocket-prediction",
                            "tool_name": "LVpocket 口袋预测",
                            "status": "dispatching",
                            "params": {},
                        }
                    ],
                }
            ],
            "active_plan_id": "plan_1",
        },
    )

    captured: dict = {}

    async def fake_create(*, db, current_user, task_data, extra_data=None):
        captured["input_bindings"] = dict(task_data.input_bindings)
        return SimpleNamespace(id="task-lvpocket-1")

    monkeypatch.setattr(engine_mod, "create_and_schedule_tool_task", fake_create)
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-lvpocket-kw")
        task = await engine_mod.submit_step(
            db,
            session_row=row,
            step=row.state["plans"][0]["steps"][0],
            available={},
            actor_user_id="user-1",
        )
    assert task is not None
    assert captured["input_bindings"] == {"protein": "av-egfr-pdb"}

    # ProteinStructure 精确文件关联（Priority 1）优先于文件名关键词（Priority 3）。
    async with db_env.factory() as db:
        await _seed_artifact_version(
            db,
            artifact_id="art-prep",
            version_id="av-prep-egfr",
            standard_type="protein_structure",
            name="Prepared structure",
            filename="prepared.pdb",
            created_at=base_time - timedelta(days=1),
            file_id="file-prep-1",
        )
        db.add(
            ProteinStructure(
                id="ps-egfr-1",
                protein_id="prot-egfr",
                source_type="PREDICTED",
                prepared_urn="file:file-prep-1",
                created_at=base_time + timedelta(minutes=5),
            )
        )
        await db.commit()

    captured.clear()
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-lvpocket-kw")
        task = await engine_mod.submit_step(
            db,
            session_row=row,
            step=row.state["plans"][0]["steps"][0],
            available={},
            actor_user_id="user-1",
        )
    assert task is not None
    assert captured["input_bindings"] == {"protein": "av-prep-egfr"}


@pytest.mark.asyncio
async def test_submit_step_prefers_upstream_available_over_project_fallback(
    db_env, seed_base, monkeypatch
):
    """同方案上游已产出蛋白结构时，绝不能被项目历史产物覆盖。"""
    async with db_env.factory() as db:
        await _add_tool(
            db,
            {
                "slug": "lvpocket-pocket-prediction",
                "name": "LVpocket 口袋预测",
                "category": "pocket",
                "properties": {},
                "inputs": [{"name": "protein", "type": "protein_structure@1", "required": True}],
                "outputs": [{"name": "pocket", "type": "binding_pocket@1"}],
            },
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-hist",
            version_id="av-hist-pdb",
            standard_type="protein_structure",
            name="old.pdb",
            filename="old.pdb",
        )
        await db.commit()

    await _add_session(
        db_env,
        session_id="sess-upstream-wins",
        status="running",
        state={
            "plans": [
                {
                    "id": "plan_1",
                    "version": 1,
                    "intent": "串联测试",
                    "protein_id": None,
                    "status": "running",
                    "approved": True,
                    "steps": [
                        {
                            "key": "step2",
                            "title": "LVpocket",
                            "tool_slug": "lvpocket-pocket-prediction",
                            "tool_name": "LVpocket",
                            "status": "dispatching",
                            "params": {},
                        }
                    ],
                }
            ],
            "active_plan_id": "plan_1",
        },
    )

    captured: dict = {}

    async def fake_create(*, db, current_user, task_data, extra_data=None):
        captured["input_bindings"] = dict(task_data.input_bindings)
        return SimpleNamespace(id="task-upstream-wins")

    monkeypatch.setattr(engine_mod, "create_and_schedule_tool_task", fake_create)
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-upstream-wins")
        task = await engine_mod.submit_step(
            db,
            session_row=row,
            step=row.state["plans"][0]["steps"][0],
            available={"protein_structure@1": "av-upstream-new"},
            actor_user_id="user-1",
        )
    assert task is not None
    assert captured["input_bindings"] == {"protein": "av-upstream-new"}


@pytest.mark.asyncio
async def test_submit_step_lddm_binds_pocket_skips_unrelated_ligand_and_manual_center(
    db_env, seed_base, monkeypatch
):
    """LDDM 兜底绑定蛋白+口袋，不误绑无关配体；手工填写口袋中心坐标时跳过历史口袋。"""
    async with db_env.factory() as db:
        lddm_tool = (
            await db.execute(select(Tool).where(Tool.slug == "lddm-pocket-ligand-generation"))
        ).scalar_one()
        lddm_ver = (
            await db.execute(select(ToolVersion).where(ToolVersion.id == lddm_tool.current_version_id))
        ).scalar_one()
        lddm_ver.config = {
            "type": "k8s_job",
            "tool_package_manifest": {
                "artifacts": {
                    "inputs": [
                        {"name": "protein_pdb", "type": "protein_structure@1", "required": True},
                        {"name": "pocket", "type": "binding_pocket@1", "required": False},
                        {"name": "fragment_sdf", "type": "ligand_structure@1", "required": False},
                        {"name": "ref_ligand", "type": "ligand_structure@1", "required": False},
                    ],
                    "outputs": [{"name": "molecules", "type": "molecule_table@1"}],
                },
                "parameters_schema": lddm_ver.config["tool_package_manifest"]["parameters_schema"],
            },
        }
        await _seed_artifact_version(
            db,
            artifact_id="art-lddm-prot",
            version_id="av-lddm-prot",
            standard_type="protein_structure",
            name="egfr.pdb",
            filename="egfr.pdb",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-lddm-pocket",
            version_id="av-lddm-pocket",
            standard_type="binding_pocket",
            name="pocket",
            filename="pocket.json",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-lddm-lig",
            version_id="av-lddm-lig",
            standard_type="ligand_structure",
            name="old_ligands.sdf",
            filename="old_ligands.sdf",
        )
        await db.commit()

    await _add_session(
        db_env,
        session_id="sess-lddm-fallback",
        status="running",
        state={
            "plans": [
                {
                    "id": "plan_1",
                    "version": 1,
                    "intent": "仅跑生成",
                    "protein_id": None,
                    "status": "running",
                    "approved": True,
                    "steps": [
                        {
                            "key": "step1",
                            "title": "LDDM",
                            "tool_slug": "lddm-pocket-ligand-generation",
                            "tool_name": "LDDM",
                            "status": "dispatching",
                            "params": {"n_samples": 100},
                        }
                    ],
                }
            ],
            "active_plan_id": "plan_1",
        },
    )

    captured: dict = {}

    async def fake_create(*, db, current_user, task_data, extra_data=None):
        captured["input_bindings"] = dict(task_data.input_bindings)
        return SimpleNamespace(id="task-lddm-1")

    monkeypatch.setattr(engine_mod, "create_and_schedule_tool_task", fake_create)
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-lddm-fallback")
        step = copy.deepcopy(row.state["plans"][0]["steps"][0])
        task = await engine_mod.submit_step(
            db, session_row=row, step=step, available={}, actor_user_id="user-1"
        )
        assert task is not None
        assert captured["input_bindings"] == {
            "protein_pdb": "av-lddm-prot",
            "pocket": "av-lddm-pocket",
        }

        # 手工填了 center_x 时不得再硬塞历史口袋。
        captured.clear()
        manual_step = {
            **step,
            "params": {"n_samples": 100, "center_x": 12.5},
        }
        task2 = await engine_mod.submit_step(
            db, session_row=row, step=manual_step, available={}, actor_user_id="user-1"
        )
        assert task2 is not None
        assert captured["input_bindings"] == {"protein_pdb": "av-lddm-prot"}


@pytest.mark.asyncio
async def test_patch_plan_accepts_legacy_plan_id_alias(api_client, db_env):
    """老会话按顶层 steps 归一化出 plan_legacy_1，PATCH 传 legacy-plan-0 / legacy 应兼容命中。"""
    async with db_env.factory() as db:
        db.add(
            Target(
                id="target-legacy-1",
                project_id="project-1",
                created_by="user-1",
                name="EGFR",
            )
        )
        db.add(
            Protein(
                id="prot-legacy-1",
                target_id="target-legacy-1",
                name="EGFR",
                sequence="MVLSPADKTNVK",
                seq_length=12,
            )
        )
        await db.commit()

    await _add_session(
        db_env,
        session_id="sess-legacy-alias",
        status="awaiting_approval",
        state={
            "intent": "老格式方案",
            "narrative": "说明",
            "protein_id": None,
            "approved": False,
            "steps": [
                {
                    "key": "step1",
                    "title": "Boltz2 结构预测",
                    "tool_slug": "boltz2-structure-prediction",
                    "tool_name": "Boltz2 结构预测",
                    "status": "pending",
                    "params": {},
                }
            ],
        },
    )

    resp = await api_client.patch(
        "/api/v1/agent/sessions/sess-legacy-alias/plans/legacy-plan-0",
        json={"protein_id": "prot-legacy-1"},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["session"]["plan"]["id"] == "plan_legacy_1"
    assert resp.json()["data"]["session"]["plan"]["protein_id"] == "prot-legacy-1"

    missing = await api_client.patch(
        "/api/v1/agent/sessions/sess-legacy-alias/plans/non-existent-plan",
        json={"protein_id": "prot-legacy-1"},
    )
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# StreamModeParser 前缀修饰容错、内嵌 plan_json 提升与 normalize_plan 缺 mode 修复
# ---------------------------------------------------------------------------


def test_parser_handles_wrapped_mode_plan_prefix_across_chunks():
    """模型输出【模式二 [MODE:PLAN]】包裹标签并跨 chunk 拆断时，不得泄漏标签或 plan_json。"""
    parser = plan_mod.StreamModeParser()
    chunks = [
        "【模",
        "式二 ",
        "[MODE:PLAN]",
        "】说明：先切 CPU 复跑。\n",
        "```pl",
        'an_json\n{"intent":"重跑 ADMET","protein_id":null,"steps":[{"key":"step1","tool_slug":"molp-pc-admet-prediction","params":{"threshold":0.5}}]}\n',
        "```",
    ]
    visible = "".join(parser.feed(chunk) for chunk in chunks)
    visible += parser.finish()
    assert parser.mode == "plan"
    assert visible.startswith("说明：先切 CPU 复跑。")
    for forbidden in ("【模式二", "[MODE:PLAN]", "】", "plan_json", "{"):
        assert forbidden not in visible
    payload = json.loads(parser.plan_json)
    assert payload["steps"][0]["tool_slug"] == "molp-pc-admet-prediction"


def test_parser_promotes_embedded_plan_json_fence_from_chat_mode():
    """正文未带模式标签但内嵌 ```plan_json 块时，自动提升为 plan 模式且剥离 JSON。"""
    parser = plan_mod.StreamModeParser()
    chunks = [
        "我来重跑 ADMET：\n",
        "```plan_",
        'json\n{"intent":"重跑","steps":[{"tool_slug":"molp-pc-admet-prediction"}]}\n```',
    ]
    visible = "".join(parser.feed(chunk) for chunk in chunks)
    visible += parser.finish()
    assert parser.mode == "plan"
    assert parser.visible_text.strip() == "我来重跑 ADMET："
    assert visible.strip() == "我来重跑 ADMET："
    assert "plan_json" not in visible and "{" not in visible
    payload = json.loads(parser.plan_json)
    assert payload["steps"][0]["tool_slug"] == "molp-pc-admet-prediction"


def test_parser_keeps_normal_json_codeblock_in_chat_mode():
    """普通对话里的 ```json 代码块属于正文示例，不能被误截成计划。"""
    parser = plan_mod.StreamModeParser()
    chunks = ["这里是一个 JSON 示例：\n", "```json\n", '{"a": 1}\n', "```"]
    visible = "".join(parser.feed(chunk) for chunk in chunks)
    visible += parser.finish()
    assert parser.mode == "chat"
    assert parser.plan_json == ""
    assert "```json" in visible
    assert '{"a": 1}' in visible


def test_normalize_plan_accepts_plan_json_without_explicit_mode_field():
    """plan_json 未显式携带 mode 字段但包含有效 steps 时，直接采纳而非退化闲聊或默认 4 步。"""
    context = {
        "proteins": [],
        "tools": [
            {
                "slug": "molp-pc-admet-prediction",
                "name": "MolP ADMET",
                "category": "admet",
                "stage": "admet",
                "params": ["threshold"],
                "inputs": [{"name": "molecules", "type": "molecule_table@1", "required": True}],
                "outputs": [{"name": "properties", "type": "molecule_table@1"}],
            }
        ],
    }
    plan_data, issues = plan_mod.normalize_plan(
        {
            "intent": "重跑 ADMET",
            "protein_id": None,
            "steps": [
                {
                    "key": "step1",
                    "tool_slug": "molp-pc-admet-prediction",
                    "title": "ADMET",
                    "params": {"threshold": 0.5},
                }
            ],
        },
        context,
        "重跑 ADMET",
    )
    assert plan_data["mode"] == "plan"
    assert len(plan_data["steps"]) == 1
    assert plan_data["steps"][0]["tool_slug"] == "molp-pc-admet-prediction"
    assert issues == []


@pytest.mark.asyncio
async def test_process_message_turn_wrapped_mode_plan_creates_custom_plan_without_json_leak(
    api_client, db_env, monkeypatch
):
    """完整消息链路遇【模式二 [MODE:PLAN]】且 JSON 缺 mode 时，产出定制 1 步方案卡且正文无泄漏。"""
    await _add_session(db_env, session_id="sess-wrapped-plan", status="idle", state={})

    async def fake_stream(messages, *, model=None, max_tokens=4096, cancel_event=None):
        yield {"type": "content", "text": "【模式"}
        yield {"type": "content", "text": "二 [MODE:PLAN]】说明：先重跑一次 ADMET 性质预测验证参数。\n"}
        yield {"type": "content", "text": "```plan_json\n"}
        yield {
            "type": "content",
            "text": json.dumps(
                {
                    "intent": "重跑 ADMET 预测",
                    "protein_id": None,
                    "steps": [
                        {
                            "key": "step1",
                            "tool_slug": "molp-pc-admet-prediction",
                            "title": "MolP ADMET 复跑",
                            "params": {"threshold": 0.5},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        }
        yield {"type": "content", "text": "\n```"}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_stream)
    attached = asyncio.Event()
    original_attach = agent_api._attach_plan

    async def wrapped_attach(*args, **kwargs):
        await original_attach(*args, **kwargs)
        attached.set()

    monkeypatch.setattr(agent_api, "_attach_plan", wrapped_attach)
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-wrapped-plan/messages",
        json={"content": "重跑 ADMET 性质预测任务（molp-pc-admet-prediction）"},
    )
    assert response.status_code == 200
    assert response.json()["data"]["mode"] == "pending"

    await asyncio.wait_for(attached.wait(), timeout=5.0)
    row = await _read_session(db_env, "sess-wrapped-plan")
    assert row.status == "awaiting_approval"
    plan = row.state["plans"][0]
    assert plan["id"] == "plan_1"
    assert len(plan["steps"]) == 1
    assert plan["steps"][0]["tool_slug"] == "molp-pc-admet-prediction"
    assert plan["issues"] == []

    messages = await _read_messages(db_env, "sess-wrapped-plan")
    assistant = [m for m in messages if m.role == "assistant"][-1]
    assert assistant.meta["kind"] == "plan"
    assert assistant.meta["plan_id"] == "plan_1"
    assert assistant.meta["issues"] == []
    assert "plan_json" not in assistant.content
    assert "【模式二" not in assistant.content
    assert "[MODE:PLAN]" not in assistant.content
    assert "先重跑一次 ADMET 性质预测验证参数" in assistant.content


@pytest.mark.asyncio
async def test_messages_and_history_tiebreak_same_timestamp(db_env, seed_base):
    """同微秒时间戳时，_messages 与 _history 按 user -> step_event -> chat/plan -> summary 稳定排序。"""
    await _add_session(db_env, session_id="sess-tiebreak", status="idle", state={})
    same_ts = datetime(2026, 12, 2, 8, 2, 3, 198977)
    async with db_env.factory() as db:
        db.add_all(
            [
                AgentMessage(
                    id="0000-assistant",
                    session_id="sess-tiebreak",
                    role="assistant",
                    content="你好，我是智能体",
                    created_at=same_ts,
                    updated_at=same_ts,
                    meta={"kind": "chat"},
                ),
                AgentMessage(
                    id="0001-summary",
                    session_id="sess-tiebreak",
                    role="assistant",
                    content="总结报告",
                    created_at=same_ts,
                    updated_at=same_ts,
                    meta={"kind": "summary"},
                ),
                AgentMessage(
                    id="0002-step2",
                    session_id="sess-tiebreak",
                    role="assistant",
                    content="step2",
                    created_at=same_ts,
                    updated_at=same_ts,
                    meta={"kind": "step_event", "step_event": {"step_index": 2}},
                ),
                AgentMessage(
                    id="0003-step1",
                    session_id="sess-tiebreak",
                    role="assistant",
                    content="step1",
                    created_at=same_ts,
                    updated_at=same_ts,
                    meta={"kind": "step_event", "step_event": {"step_index": 1}},
                ),
                AgentMessage(
                    id="ffff-user",
                    session_id="sess-tiebreak",
                    role="user",
                    content="你好",
                    created_at=same_ts,
                    updated_at=same_ts,
                    meta={"kind": "text"},
                ),
            ]
        )
        await db.commit()

        ordered = await agent_api._messages(db, "sess-tiebreak")
        assert [m.id for m in ordered] == [
            "ffff-user",
            "0003-step1",
            "0002-step2",
            "0000-assistant",
            "0001-summary",
        ]

        history = await agent_api._history(db, "sess-tiebreak")
        assert [(h["role"], h["content"]) for h in history] == [
            ("user", "你好"),
            ("assistant", "你好，我是智能体"),
            ("assistant", "总结报告"),
        ]


@pytest.mark.asyncio
async def test_send_message_assigns_strictly_increasing_timestamps_and_preserves_order(
    api_client, db_env, monkeypatch
):
    """POST /messages 写出的 user/assistant 时间戳严格递增，且响应与刷新顺序列序正确。"""
    await _add_session(db_env, session_id="sess-order", status="idle", state={})
    prior_ts = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30)
    async with db_env.factory() as db:
        db.add(
            AgentMessage(
                id="0000-prior",
                session_id="sess-order",
                role="assistant",
                content="上一条结果总结",
                created_at=prior_ts,
                updated_at=prior_ts,
                meta={"kind": "summary"},
            )
        )
        await db.commit()

    async def fake_stream(messages, *, model=None, max_tokens=4096, cancel_event=None):
        yield {"type": "content", "text": "[MODE:CHAT]你好，很高兴继续推进。"}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_stream)
    done = asyncio.Event()
    original_finalize = agent_api._finalize_chat

    async def wrapped_finalize(*args, **kwargs):
        await original_finalize(*args, **kwargs)
        done.set()

    monkeypatch.setattr(agent_api, "_finalize_chat", wrapped_finalize)
    post_resp = await api_client.post(
        "/api/v1/agent/sessions/sess-order/messages",
        json={"content": "你好"},
    )
    assert post_resp.status_code == 200
    post_msgs = post_resp.json()["data"]["session"]["messages"]
    assert [(m["role"], m["content"]) for m in post_msgs] == [
        ("assistant", "上一条结果总结"),
        ("user", "你好"),
        ("assistant", ""),
    ]

    await asyncio.wait_for(done.wait(), timeout=5.0)
    msgs = await _read_messages(db_env, "sess-order")
    assert len(msgs) == 3
    assert [m.role for m in msgs] == ["assistant", "user", "assistant"]
    assert msgs[1].content == "你好"
    assert msgs[2].created_at > msgs[1].created_at > msgs[0].created_at

    get_resp = await api_client.get("/api/v1/agent/sessions/sess-order")
    assert get_resp.status_code == 200
    get_msgs = get_resp.json()["data"]["messages"]
    assert [(m["role"], m["content"]) for m in get_msgs] == [
        ("assistant", "上一条结果总结"),
        ("user", "你好"),
        ("assistant", "你好，很高兴继续推进。"),
    ]


@pytest.mark.asyncio
async def test_prompt_context_254k_budget_and_brand_name():
    assert plan_mod.PLATFORM_BRAND_NAME == "AIPhaMedX AI 药物研发平台"
    assert plan_mod.MAX_PROMPT_CONTEXT_CHARS == 254_000
    assert "AIPhaMedX AI 药物研发平台" in plan_mod.SYSTEM_PROMPT
    assert "AIPhaMedX AI 药物研发平台" in plan_mod.CHAT_SYSTEM_PROMPT
    assert "AIPhaMedX AI 药物研发平台" in plan_mod.SUMMARY_SYSTEM_PROMPT
    assert "中国医药" not in plan_mod.SYSTEM_PROMPT
    assert "中国医药" not in plan_mod.CHAT_SYSTEM_PROMPT
    assert "中国医药" not in plan_mod.SUMMARY_SYSTEM_PROMPT

    huge_tools = [
        {
            "slug": f"tool-{idx}",
            "name": f"工具-{idx}",
            "stage": "generation",
            "description": "工具说明",
            "params": ["n_samples"],
            "params_schema": {
                f"field_{k}": {"type": "string", "description": "冗长描述" * 20}
                for k in range(25)
            },
        }
        for idx in range(25)
    ]
    ctx = {
        "tools": huge_tools,
        "project": {"id": "p-1", "name": "RIPK1 抑制剂设计"},
        "targets": [
            {"id": "t-1", "name": "EGFR", "gene_name": "EGFR"},
            {"id": "t-2", "name": "RIPK1", "gene_name": "RIPK1", "uniprot_id": "Q13546"},
        ],
        "proteins": [
            {"protein_id": "prot-1", "name": "EGFR-kinase", "sequence_length": 327},
            {"protein_id": "prot-2", "name": "RIPK1-kinase", "sequence_length": 305},
        ],
        "artifact_summary": {"molecule_table": 4},
        "recent_artifacts": [{"id": "art-ripk1", "name": "ripk1_mols.csv"}],
        "recent_tasks": [{"id": "task-ripk1", "status": "completed"}],
    }
    messages = plan_mod.build_prompt(ctx, "对 RIPK1 跑全流程")
    user_blob = messages[-1]["content"]
    assert "AIPhaMedX AI 药物研发平台" in messages[0]["content"]
    assert "RIPK1-kinase" in user_blob
    assert "prot-2" in user_blob
    assert "art-ripk1" in user_blob
    assert "field_24" not in user_blob


@pytest.mark.asyncio
async def test_llm_stream_events_parses_tool_calls_and_422_error(monkeypatch):
    import json
    import httpx
    from app.agent import llm

    monkeypatch.setattr(
        llm,
        "llm_settings",
        lambda: {
            "base_url": "http://127.0.0.1:9999/v1",
            "api_key": "test-key",
            "model": "test-model",
            "timeout": 10.0,
        },
    )

    class FakeStreamResponse:
        def __init__(self, status_code: int, lines: list[str], body: bytes = b""):
            self.status_code = status_code
            self._lines = lines
            self._body = body
            self.request = httpx.Request("POST", "http://127.0.0.1:9999/v1/chat/completions")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=self.request, response=self)

        async def aread(self):
            return self._body

        async def aiter_lines(self):
            for line in self._lines:
                yield line

    sse_lines = [
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_content": "先查日志",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_abc",
                                    "type": "function",
                                    "function": {"name": "get_task_logs", "arguments": '{"task_id":'},
                                }
                            ],
                        }
                    }
                ]
            }
        ),
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": '"task-1"}'},
                                }
                            ]
                        }
                    }
                ]
            }
        ),
        "data: [DONE]",
    ]

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.mode = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url, json=None, headers=None):
            if json and json.get("model") == "bad-tools":
                return FakeStreamResponse(422, [], b'{"error":"tools unsupported"}')
            return FakeStreamResponse(200, sse_lines)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    events = [
        ev
        async for ev in llm.chat_stream_events(
            [{"role": "user", "content": "查日志"}],
            model="good-model",
            tools=[{"type": "function", "function": {"name": "get_task_logs", "parameters": {}}}],
        )
    ]
    assert events[0] == {"type": "reasoning", "text": "先查日志"}
    assert events[1]["type"] == "tool_calls"
    assert events[1]["tool_calls"][0]["id"] == "call_abc"
    assert events[1]["tool_calls"][0]["function"]["name"] == "get_task_logs"
    assert events[1]["tool_calls"][0]["function"]["arguments"] == '{"task_id":"task-1"}'

    with pytest.raises(llm.ToolCallingUnsupportedError):
        async for _ in llm.chat_stream_events(
            [{"role": "user", "content": "hi"}],
            model="bad-tools",
            tools=[{"type": "function", "function": {"name": "get_task_logs", "parameters": {}}}],
        ):
            pass


@pytest.mark.asyncio
async def test_agent_tools_project_isolation_logs_and_table(db_env, seed_base, monkeypatch):
    import json
    from app.agent import tools as tools_mod
    from app.models.tasks import TaskLog

    async with db_env.factory() as db:
        proj_other = Project(
            id="project-2",
            organization_id="org-1",
            created_by="user-1",
            name="其他项目",
            goal="隔离校验",
            status="active",
        )
        db.add(proj_other)
        tool_info = seed_base.tools["molp-pc-admet-prediction"]
        t1 = Task(
            id="task-p1-d0de3f36",
            user_id="user-1",
            project_id="project-1",
            tool_id=tool_info["tool_id"],
            tool_version_id=tool_info["version_id"],
            name="ADMET 预测",
            status="failed",
            error_message="Input CSV must contain a SMILES column",
        )
        t2 = Task(
            id="task-p2-secret99",
            user_id="user-1",
            project_id="project-2",
            tool_id=tool_info["tool_id"],
            tool_version_id=tool_info["version_id"],
            name="越权任务",
            status="failed",
        )
        db.add_all([t1, t2])
        await db.flush()
        db.add_all(
            [
                TaskLog(
                    task_id=t1.id,
                    level="INFO",
                    message="Reading input CSV\nTraceback (most recent call last):\nValueError: Input CSV must contain a SMILES column",
                    log_data={"source": "runtime"},
                ),
                TaskLog(task_id=t1.id, level="ERROR", message="任务执行失败: Kubernetes Job 报告执行失败"),
                TaskLog(task_id=t2.id, level="ERROR", message="SECRET_PROJECT_2_LOG"),
            ]
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-p1-1",
            version_id="ver-p1-1",
            project_id="project-1",
            standard_type="molecule_table",
            name="generated_molecules.csv",
            filename="generated_molecules.csv",
            source_task_id=t1.id,
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-p2-1",
            version_id="ver-p2-1",
            project_id="project-2",
            standard_type="molecule_table",
            name="secret_other.csv",
            filename="secret_other.csv",
            source_task_id=t2.id,
        )
        sess = AgentSession(
            id="sess-tools-iso",
            project_id="project-1",
            user_id="user-1",
            title="排障测试",
            status="failed",
            state={"steps": []},
        )
        db.add(sess)
        await db.commit()

    async def fake_read_table(_db, version_id: str, max_rows: int = 50):
        assert version_id == "ver-p1-1"
        return ["id", "mol_smiles", "qed"], [["1", "CCO", "0.71"]], 1, False

    monkeypatch.setattr(tools_mod, "_read_table", fake_read_table)

    async with db_env.factory() as db:
        sess = await db.get(AgentSession, "sess-tools-iso")
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_id="sess-tools-iso",
            session=sess,
            project_context={"tools": [], "proteins": []},
            user_message="查日志",
        )
        logs_ok = await tools_mod.execute_tool(ctx, "get_task_logs", {"task_id": "task-p1-d0de3f36"})
        assert "ValueError: Input CSV must contain a SMILES column" in logs_ok["logs"]

        logs_err = await tools_mod.execute_tool(
            ctx, "get_task_logs", {"task_id": "task-p1-d0de3f36", "level": "ERROR"}
        )
        assert "ValueError: Input CSV must contain a SMILES column" in logs_err["logs"]
        assert logs_err.get("note")

        logs_other = await tools_mod.execute_tool(ctx, "get_task_logs", {"task_id": "task-p2-secret99"})
        assert logs_other.get("error")
        assert "SECRET_PROJECT_2_LOG" not in json.dumps(logs_other)

        art_list = await tools_mod.execute_tool(ctx, "list_project_artifacts", {})
        assert [a["id"] for a in art_list["artifacts"]] == ["art-p1-1"]

        table_ok = await tools_mod.execute_tool(ctx, "inspect_artifact_table", {"artifact_id": "art-p1-1"})
        assert table_ok["columns"] == ["id", "mol_smiles", "qed"]

        table_other = await tools_mod.execute_tool(ctx, "inspect_artifact_table", {"artifact_id": "art-p2-1"})
        assert table_other.get("error")


@pytest.mark.asyncio
async def test_agent_tools_propose_plan_and_step_retry_validation(db_env, seed_base):
    from app.agent import tools as tools_mod
    from app.agent.context import build_tool_catalog

    async with db_env.factory() as db:
        catalog = await build_tool_catalog(db)
        sess = AgentSession(
            id="sess-propose",
            project_id="project-1",
            user_id="user-1",
            title="方案提议测试",
            status="failed",
            state={
                "active_plan_id": "plan_1",
                "plans": [
                    {
                        "id": "plan_1",
                        "version": 1,
                        "intent": "生成与性质预测",
                        "status": "failed",
                        "approved": True,
                        "steps": [
                            {
                                "key": "step_1",
                                "title": "分子生成",
                                "tool_slug": "lddm-pocket-ligand-generation",
                                "status": "success",
                                "params": {"n_samples": 10},
                            },
                            {
                                "key": "step_2",
                                "title": "ADMET 预测",
                                "tool_slug": "molp-pc-admet-prediction",
                                "status": "failed",
                                "params": {"threshold": 0.5},
                                "error": "Input CSV must contain a SMILES column",
                            },
                        ],
                    }
                ],
            },
        )
        db.add(sess)
        await db.commit()

    async with db_env.factory() as db:
        sess = await db.get(AgentSession, "sess-propose")
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_id="sess-propose",
            session=sess,
            project_context={
                "tools": catalog,
                "proteins": [{"protein_id": "prot-1", "name": "EGFR"}],
            },
            user_message="用 Boltz-2 预测结构",
        )
        bad = await tools_mod.execute_tool(
            ctx,
            "propose_plan",
            {
                "intent": "结构预测",
                "steps": [{"key": "s1", "tool_slug": "missing-tool", "title": "未知", "params": {}}],
            },
        )
        assert bad.get("ok") is False
        assert ctx.staged_plan is None

        good = await tools_mod.execute_tool(
            ctx,
            "propose_plan",
            {
                "intent": "预测蛋白结构",
                "protein_id": "prot-1",
                "steps": [
                    {
                        "key": "s1",
                        "tool_slug": "boltz2-structure-prediction",
                        "title": "靶点结构预测",
                        "params": {"sampling_steps": 50},
                    }
                ],
            },
        )
        assert good.get("ok") is True
        assert good.get("status") == "awaiting_approval"
        assert ctx.staged_plan is not None
        assert ctx.staged_plan["steps"][0]["tool_slug"] == "boltz2-structure-prediction"

        ctx.staged_plan = None
        retry_res = await tools_mod.execute_tool(
            ctx,
            "propose_step_retry",
            {"params_patch": {"threshold": 0.8}, "reason": "提高阈值验证重跑"},
        )
        assert retry_res.get("ok") is True
        assert retry_res["steps"][0]["tool_slug"] == "molp-pc-admet-prediction"
        assert retry_res["steps"][0]["params"]["threshold"] == 0.8


@pytest.mark.asyncio
async def test_harness_multi_round_tool_calling_and_fallback(db_env, seed_base, monkeypatch):
    from app.agent import harness, llm, tools as tools_mod
    from app.models.tasks import TaskLog

    async with db_env.factory() as db:
        tool_info = seed_base.tools["molp-pc-admet-prediction"]
        t1 = Task(
            id="task-fail-harness",
            user_id="user-1",
            project_id="project-1",
            tool_id=tool_info["tool_id"],
            tool_version_id=tool_info["version_id"],
            name="ADMET 预测",
            status="failed",
        )
        db.add(t1)
        await db.flush()
        db.add(TaskLog(task_id=t1.id, level="ERROR", message="ValueError: missing SMILES column"))
        sess = AgentSession(
            id="sess-harness",
            project_id="project-1",
            user_id="user-1",
            title="Harness 测试",
            status="failed",
            state={"steps": []},
        )
        db.add(sess)
        await db.commit()

    round_counter = {"n": 0}
    progress_snapshots = []

    async def fake_stream(messages, *, model=None, max_tokens=4096, cancel_event=None, tools=None, tool_choice=None):
        round_counter["n"] += 1
        if round_counter["n"] == 1:
            yield {"type": "reasoning", "text": "先读取失败任务日志"}
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_task_logs", "arguments": '{"task_id": "task-fail-harness"}'},
                    }
                ],
            }
            return
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert "missing SMILES column" in tool_msgs[0]["content"]
        yield {"type": "content", "text": '日志显示失败原因为缺少 SMILES 列。\n[SUGGESTIONS] ["检查上游产物表"]'}

    monkeypatch.setattr(llm, "chat_stream_events", fake_stream)

    async def on_prog(snap):
        progress_snapshots.append(snap)

    async with db_env.factory() as db:
        sess = await db.get(AgentSession, "sess-harness")
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_id="sess-harness",
            session=sess,
            project_context={"tools": [], "proteins": []},
            user_message="为什么这个任务失败了？",
        )
        msgs = harness.build_harness_messages({"tools": [], "proteins": []}, "为什么这个任务失败了？")
        result = await harness.run_agent_turn(ctx, msgs, on_progress=on_prog)

    assert result.kind == "chat"
    assert result.unsupported_tools is False
    assert "missing" in result.content or "SMILES" in result.content
    assert result.suggestions == ["检查上游产物表"]
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0]["name"] == "get_task_logs"
    assert result.tool_calls[0]["status"] == "done"
    assert any(
        snap["tool_calls"] and snap["tool_calls"][0]["status"] == "running"
        for snap in progress_snapshots
    )

    async def unsupported_stream(messages, *, model=None, max_tokens=4096, cancel_event=None, tools=None, tool_choice=None):
        raise llm.ToolCallingUnsupportedError("no tools")
        yield {}

    monkeypatch.setattr(llm, "chat_stream_events", unsupported_stream)
    async with db_env.factory() as db:
        sess = await db.get(AgentSession, "sess-harness")
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_id="sess-harness",
            session=sess,
            project_context={"tools": [], "proteins": []},
            user_message="hi",
        )
        fallback_res = await harness.run_agent_turn(ctx, [{"role": "user", "content": "hi"}])
    assert fallback_res.unsupported_tools is True


@pytest.mark.asyncio
async def test_send_message_harness_persists_tool_calls_trace(api_client, db_env, seed_base, monkeypatch):
    from app.agent import llm
    from app.models.tasks import TaskLog
    async with db_env.factory() as db:
        tool_info = seed_base.tools["molp-pc-admet-prediction"]
        t1 = Task(
            id="task-api-trace",
            user_id="user-1",
            project_id="project-1",
            tool_id=tool_info["tool_id"],
            tool_version_id=tool_info["version_id"],
            name="ADMET 预测",
            status="failed",
        )
        db.add(t1)
        await db.flush()
        db.add(TaskLog(task_id=t1.id, level="ERROR", message="ValueError: SMILES header mismatch"))
        db.add(
            AgentSession(
                id="sess-api-trace",
                project_id="project-1",
                user_id="user-1",
                title="接口轨迹测试",
                status="idle",
                state={"steps": []},
            )
        )
        await db.commit()

    turn_step = {"n": 0}

    async def tool_aware_stream(messages, *, model=None, max_tokens=4096, cancel_event=None, tools=None, tool_choice=None):
        turn_step["n"] += 1
        if turn_step["n"] == 1:
            yield {"type": "reasoning", "text": "调用日志工具核验报错"}
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "call_api_1",
                        "type": "function",
                        "function": {"name": "get_task_logs", "arguments": '{"task_id": "task-api-trace"}'},
                    }
                ],
            }
            return
        yield {"type": "content", "text": "真实日志显示：SMILES 表头不匹配（SMILES header mismatch）。"}

    monkeypatch.setattr(llm, "chat_stream_events", tool_aware_stream)

    done = asyncio.Event()
    original_finalize = agent_api._finalize_chat

    async def wrapped_finalize(*args, **kwargs):
        await original_finalize(*args, **kwargs)
        done.set()

    monkeypatch.setattr(agent_api, "_finalize_chat", wrapped_finalize)

    post_resp = await api_client.post(
        "/api/v1/agent/sessions/sess-api-trace/messages",
        json={"content": "查一下 task-api-trace 失败原因"},
    )
    assert post_resp.status_code == 200
    await asyncio.wait_for(done.wait(), timeout=5.0)

    get_resp = await api_client.get("/api/v1/agent/sessions/sess-api-trace")
    assert get_resp.status_code == 200
    msgs = get_resp.json()["data"]["messages"]
    assistant_msg = [m for m in msgs if m["role"] == "assistant"][-1]
    assert "SMILES header mismatch" in assistant_msg["content"]
    assert len(assistant_msg["tool_calls"]) == 1
    assert assistant_msg["tool_calls"][0]["name"] == "get_task_logs"
    assert assistant_msg["tool_calls"][0]["status"] == "done"


@pytest.mark.asyncio
async def test_agent_tool_query_molecule_table_filters_sorts_stats_and_isolation(db_env, seed_base, monkeypatch):
    from app.agent import tools as tools_mod

    async with db_env.factory() as db:
        proj_other = Project(
            id="project-2",
            organization_id="org-1",
            created_by="user-1",
            name="其他项目",
            goal="分子表隔离",
            status="active",
        )
        db.add(proj_other)
        await _seed_artifact_version(
            db,
            artifact_id="art-p1-mol",
            version_id="ver-p1-mol",
            project_id="project-1",
            standard_type="molecule_table",
            name="admet_result.csv",
            filename="admet_result.csv",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-p2-mol",
            version_id="ver-p2-mol",
            project_id="project-2",
            standard_type="molecule_table",
            name="secret_admet.csv",
            filename="secret_admet.csv",
        )
        sess = AgentSession(
            id="sess-query-mol",
            project_id="project-1",
            user_id="user-1",
            title="分子统计测试",
            status="idle",
            state={"steps": []},
        )
        db.add(sess)
        await db.commit()

    async def fake_read_table(_db, version_id: str, max_rows: int = 50):
        assert version_id == "ver-p1-mol"
        assert max_rows == tools_mod.MAX_QUERY_ROWS
        cols = ["mol_id", "smiles", "QED", "MW", "hERG_risk"]
        rows = [
            ["m1", "CCO", "0.52", "310.2", "0.10"],
            ["m2", "c1ccccc1O", "0.70", "380.0", "0.15"],
            ["m3", "CC(=O)Oc1ccccc1C(=O)O", "0.88", "410.5", "0.08"],
            ["m4", "CN1C=NC2=C1C(=O)N(C(=O)N2C)C", "0.81", "395.0", "0.12"],
            ["m5", "CCN(CC)CC", "0.91", "460.0", "0.25"],  # MW > 420, filtered out
            ["m6", "CCC(=O)O", "not_a_number", "290.0", "0.05"],
        ]
        return cols, rows, len(rows), False

    monkeypatch.setattr(tools_mod, "_read_table", fake_read_table)

    async with db_env.factory() as db:
        sess = await db.get(AgentSession, "sess-query-mol")
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_id="sess-query-mol",
            session=sess,
            project_context={"tools": [], "proteins": []},
            user_message="筛选高 QED 小分子",
        )
        res = await tools_mod.execute_tool(
            ctx,
            "query_molecule_table",
            {
                "artifact_id": "art-p1-mol",
                "filters": [
                    {"column": "qed", "op": ">=", "value": 0.65},
                    {"column": "mw", "op": "<=", "value": 420},
                ],
                "sort_by": "qed",
                "sort_order": "desc",
                "top_k": 2,
            },
        )
        assert res["total_rows"] == 6
        assert res["scanned_rows"] == 6
        assert res["matched_rows"] == 3
        assert [r["mol_id"] for r in res["rows"]] == ["m3", "m4"]
        # matched QEDs: 0.70, 0.88, 0.81 -> mean = 0.7967, median = 0.81
        qed_stats = res["column_stats"]["QED"]
        assert qed_stats["count"] == 3
        assert qed_stats["min"] == 0.7
        assert qed_stats["max"] == 0.88
        assert qed_stats["mean"] == 0.7967
        assert qed_stats["median"] == 0.81

        iso = await tools_mod.execute_tool(ctx, "query_molecule_table", {"artifact_id": "art-p2-mol"})
        assert iso.get("error")


@pytest.mark.asyncio
async def test_agent_tool_get_tool_schema_returns_full_schema_and_handles_unknown(db_env, seed_base):
    from app.agent import tools as tools_mod
    from app.agent.context import build_tool_catalog

    async with db_env.factory() as db:
        catalog = await build_tool_catalog(db)
        sess = AgentSession(
            id="sess-schema",
            project_id="project-1",
            user_id="user-1",
            title="工具规范测试",
            status="idle",
            state={"steps": []},
        )
        db.add(sess)
        await db.commit()

    async with db_env.factory() as db:
        sess = await db.get(AgentSession, "sess-schema")
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_id="sess-schema",
            session=sess,
            project_context={"tools": catalog, "proteins": []},
            user_message="查工具参数",
        )
        ok = await tools_mod.execute_tool(
            ctx, "get_tool_schema", {"tool_slug": "demo-required-params"}
        )
        assert ok["slug"] == "demo-required-params"
        assert ok["required"] == ["mode"]
        assert ok["param_count"] == 2
        props = ok["parameters_schema"]["properties"]
        assert props["mode"]["enum"] == ["fast", "accurate"]
        assert props["count"]["minimum"] == 1
        assert props["count"]["maximum"] == 8

        bad = await tools_mod.execute_tool(
            ctx, "get_tool_schema", {"tool_slug": "unknown-tool"}
        )
        assert bad.get("error")
        assert "boltz2-structure-prediction" in (bad.get("available_slugs") or [])


# ---------------------------------------------------------------------------
# Codex Review P1：管理员边界 / 产物可用性 / DB 会话 / 轮次心跳 / 重跑钉扎 / JSON
# ---------------------------------------------------------------------------


def _fake_cluster_overview() -> dict:
    return {
        "configured": True,
        "clusterAlias": "k100",
        "namespace": "cnpharm",
        "reason": "",
        "nodeCount": 2,
        "gpuCapacity": 16,
        "gpuAllocatable": 16,
        "gpuAllocated": 7,
        "runningJobs": 5,
        "nodes": [
            {"name": "node-secret-a", "ready": True, "gpuCapacity": 8, "gpuAllocated": 3},
            {"name": "node-secret-b", "ready": True, "gpuCapacity": 8, "gpuAllocated": 4},
        ],
        "jobs": [{"id": "job-other-1", "name": "其他项目作业", "namespace": "cnpharm"}],
    }


@pytest.mark.asyncio
async def test_compute_overview_admin_gets_cluster_scope(db_env, seed_base, monkeypatch):
    from app.agent import tools as tools_mod

    monkeypatch.setattr(tools_mod, "build_k8s_compute_overview", _fake_cluster_overview)
    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            actor_user_id="user-1",
            project_context={"tools": [], "proteins": []},
        )
        res = await tools_mod.execute_tool(ctx, "get_compute_overview", {})

    assert res["scope"] == "cluster"
    assert [node["name"] for node in res["nodes"]] == ["node-secret-a", "node-secret-b"]
    assert res["active_jobs"][0]["id"] == "job-other-1"
    assert res["running_jobs"] == 5
    assert res["gpu_capacity"] == 16


@pytest.mark.asyncio
async def test_compute_overview_non_admin_hides_nodes_and_other_projects(
    db_env, seed_base, monkeypatch
):
    from app.agent import tools as tools_mod

    monkeypatch.setattr(tools_mod, "build_k8s_compute_overview", _fake_cluster_overview)
    tool_info = seed_base.tools["boltz2-structure-prediction"]
    await _add_user(db_env, "user-plain", role="user")
    async with db_env.factory() as db:
        db.add(
            Project(
                id="project-2",
                organization_id="org-1",
                created_by="user-1",
                name="其他项目",
                status="active",
            )
        )
        db.add_all(
            [
                Task(
                    id="task-p1-running",
                    user_id="user-1",
                    project_id="project-1",
                    tool_id=tool_info["tool_id"],
                    tool_version_id=tool_info["version_id"],
                    name="本项目运行中",
                    status="RUNNING",
                    progress=42,
                ),
                Task(
                    id="task-p1-done",
                    user_id="user-1",
                    project_id="project-1",
                    tool_id=tool_info["tool_id"],
                    tool_version_id=tool_info["version_id"],
                    name="本项目已完成",
                    status="SUCCESS",
                ),
                Task(
                    id="task-p2-secret",
                    user_id="user-plain",
                    project_id="project-2",
                    tool_id=tool_info["tool_id"],
                    tool_version_id=tool_info["version_id"],
                    name="其他项目秘密作业",
                    status="RUNNING",
                ),
            ]
        )
        await db.commit()

    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            actor_user_id="user-plain",
            project_context={"tools": [], "proteins": []},
        )
        res = await tools_mod.execute_tool(ctx, "get_compute_overview", {})

    assert res["scope"] == "project"
    assert res["project_id"] == "project-1"
    assert res["nodes"] == []
    assert [job["id"] for job in res["active_jobs"]] == ["task-p1-running"]
    assert res["running_jobs"] == 1
    assert res["gpu_capacity"] == 16
    assert res["gpu_allocatable"] == 16
    assert res["gpu_allocated"] == 7
    assert "非管理员" in res["note"]
    dumped = json.dumps(res, ensure_ascii=False)
    assert "node-secret" not in dumped
    assert "其他项目秘密作业" not in dumped


@pytest.mark.asyncio
async def test_artifact_tools_reject_unavailable_versions_and_cross_project(
    db_env, seed_base, monkeypatch
):
    from app.agent import tools as tools_mod

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with db_env.factory() as db:
        db.add(
            Project(
                id="project-2",
                organization_id="org-1",
                created_by="user-1",
                name="其他项目",
                status="active",
            )
        )
        await db.flush()
        await _seed_artifact_version(
            db,
            artifact_id="art-ok",
            version_id="ver-ok",
            standard_type="molecule_table",
            name="可用分子表",
            filename="ok.csv",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-expired",
            version_id="ver-expired",
            standard_type="molecule_table",
            name="过期分子表",
            filename="expired.csv",
            expires_at=now - timedelta(hours=1),
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-deleted",
            version_id="ver-deleted",
            standard_type="molecule_table",
            name="已删除分子表",
            filename="deleted.csv",
            status="deleted",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-nover",
            version_id="ver-nover",
            standard_type="molecule_table",
            name="无最新版本",
            filename="nover.csv",
        )
        nover_art = await db.get(Artifact, "art-nover")
        nover_art.latest_version_id = None
        await _seed_artifact_version(
            db,
            artifact_id="art-badlatest",
            version_id="ver-badlatest",
            standard_type="molecule_table",
            name="最新版本丢失",
            filename="badlatest.csv",
        )
        bad_art = await db.get(Artifact, "art-badlatest")
        bad_art.latest_version_id = "ver-missing"
        await _seed_artifact_version(
            db,
            artifact_id="art-picked",
            version_id="ver-picked",
            standard_type="molecule_table",
            name="最新版本不属于自己",
            filename="picked.csv",
        )
        picked_art = await db.get(Artifact, "art-picked")
        picked_art.latest_version_id = "ver-ok"
        await _seed_artifact_version(
            db,
            artifact_id="art-other",
            version_id="ver-other",
            project_id="project-2",
            standard_type="molecule_table",
            name="其他项目产物",
            filename="other.csv",
        )
        await db.commit()

    async def fake_read_table(db, version_id, max_rows=50):
        return ["SMILES"], [["CCO"]], 1, False

    monkeypatch.setattr(tools_mod, "_read_table", fake_read_table)
    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )

        async def run(name: str, args: dict) -> dict:
            return await tools_mod.execute_tool(ctx, name, args)

        ok = await run("inspect_artifact_table", {"artifact_id": "art-ok"})
        assert ok["version_id"] == "ver-ok"
        assert ok["rows"] == [["CCO"]]

        expired = await run("inspect_artifact_table", {"artifact_id": "art-expired"})
        assert "已过期" in expired["error"]

        deleted = await run("inspect_artifact_table", {"artifact_id": "art-deleted"})
        assert "不可用（状态：deleted）" in deleted["error"]

        mismatch = await run(
            "inspect_artifact_table",
            {"artifact_id": "art-ok", "version_id": "ver-expired"},
        )
        assert "不属于产物" in mismatch["error"]

        nover_res = await run("inspect_artifact_table", {"artifact_id": "art-nover"})
        assert "尚未生成任何可用版本" in nover_res["error"]

        badlatest = await run("inspect_artifact_table", {"artifact_id": "art-badlatest"})
        assert "最新版本记录不存在或不属于该产物" in badlatest["error"]

        picked = await run("inspect_artifact_table", {"artifact_id": "art-picked"})
        assert "最新版本记录不存在或不属于该产物" in picked["error"]

        unknown_art = await run("inspect_artifact_table", {"artifact_id": "art-missing"})
        assert "当前项目中未找到产物" in unknown_art["error"]

        unknown_ver = await run("inspect_artifact_table", {"version_id": "ver-missing"})
        assert "当前项目中未找到产物版本" in unknown_ver["error"]

        cross_project = await run("inspect_artifact_table", {"artifact_id": "art-other"})
        assert "当前项目中未找到产物" in cross_project["error"]

        query_expired = await run("query_molecule_table", {"artifact_id": "art-expired"})
        assert "已过期" in query_expired["error"]


@pytest.mark.asyncio
async def test_list_project_artifacts_filters_unavailable_metrics(db_env, seed_base):
    from app.agent import tools as tools_mod

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with db_env.factory() as db:
        db.add(
            Project(
                id="project-2",
                organization_id="org-1",
                created_by="user-1",
                name="其他项目",
                status="active",
            )
        )
        await db.flush()
        await _seed_artifact_version(
            db,
            artifact_id="art-ok",
            version_id="ver-ok",
            standard_type="molecule_table",
            name="可用分子表",
            filename="ok.csv",
            sha256="a" * 64,
        )
        ok_ver = await db.get(ArtifactVersion, "ver-ok")
        ok_ver.metrics_json = {"qed": 0.91}
        ok_ver.summary_json = {"top": "m1"}
        await _seed_artifact_version(
            db,
            artifact_id="art-expired",
            version_id="ver-expired",
            standard_type="molecule_table",
            name="过期分子表",
            filename="expired.csv",
            expires_at=now - timedelta(hours=1),
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-deleted",
            version_id="ver-deleted",
            standard_type="molecule_table",
            name="已删除分子表",
            filename="deleted.csv",
            status="deleted",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-failed",
            version_id="ver-failed",
            standard_type="molecule_table",
            name="失败分子表",
            filename="failed.csv",
            status="failed",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-other",
            version_id="ver-other",
            project_id="project-2",
            standard_type="molecule_table",
            name="其他项目产物",
            filename="other.csv",
        )
        other_ver = await db.get(ArtifactVersion, "ver-other")
        other_ver.metrics_json = {"secret_metric": "SECRET-METRIC"}
        other_ver.summary_json = {"secret_summary": "SECRET-SUMMARY"}
        for version_id in ("ver-expired", "ver-deleted", "ver-failed"):
            ver = await db.get(ArtifactVersion, version_id)
            ver.metrics_json = {"secret_metric": "SECRET-METRIC"}
            ver.summary_json = {"secret_summary": "SECRET-SUMMARY"}
        await db.commit()

    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        res = await tools_mod.execute_tool(ctx, "list_project_artifacts", {"limit": 50})

    items = {item["id"]: item for item in res["artifacts"]}
    assert set(items) == {"art-ok", "art-expired", "art-deleted", "art-failed"}
    assert items["art-ok"]["latest_version_available"] is True
    assert items["art-ok"]["metrics"] == {"qed": 0.91}
    assert items["art-ok"]["summary"] == {"top": "m1"}
    for artifact_id in ("art-expired", "art-deleted", "art-failed"):
        item = items[artifact_id]
        assert item["latest_version_available"] is False
        assert item["metrics"] == {}
        assert item["summary"] == {}
    assert "已过期" in items["art-expired"]["latest_version_unavailable_reason"]
    assert "不可用（状态：deleted）" in items["art-deleted"]["latest_version_unavailable_reason"]
    assert "SECRET" not in json.dumps(res, ensure_ascii=False)


class _CountingSessionFactory:
    """统计同时打开的会话数，用于证明 harness 运行期间没有 DB 会话被占用。"""

    def __init__(self, factory):
        self._factory = factory
        self.active = 0
        self.max_active = 0

    @asynccontextmanager
    async def _open(self):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            async with self._factory() as session:
                yield session
        finally:
            self.active -= 1

    def __call__(self):
        return self._open()


async def _prepare_active_turn(
    db_env,
    *,
    session_id: str,
    turn_id: str,
    message_id: str | None = None,
    status: str = "planning",
    previous_status: str = "success",
    heartbeat_at: str | None = None,
    started_at: str | None = None,
    actor_user_id: str = "user-1",
    message_age_seconds: float | None = None,
    meta: dict | None = None,
) -> tuple[str, str]:
    now_iso = datetime.now(timezone.utc).isoformat()
    message_id = message_id or str(uuid.uuid4())
    active_turn = {
        "id": turn_id,
        "message_id": message_id,
        "previous_status": previous_status,
        "started_at": started_at or now_iso,
        "actor_user_id": actor_user_id,
    }
    if heartbeat_at:
        active_turn["heartbeat_at"] = heartbeat_at
    state = {
        "active_turn": active_turn,
        "previous_status": previous_status,
        "model": "test-model",
        "revision": 1,
    }
    await _add_session(db_env, session_id=session_id, status=status, state=state)
    created_at = None
    if message_age_seconds is not None:
        created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=message_age_seconds
        )
    async with db_env.factory() as db:
        db.add(
            AgentMessage(
                id=message_id,
                session_id=session_id,
                role="assistant",
                content="",
                created_at=created_at,
                updated_at=created_at,
                meta=meta
                or {
                    "kind": "chat",
                    "streaming": True,
                    "stopped": False,
                    "thinking": {"status": "thinking", "duration_ms": 0, "steps": []},
                },
            )
        )
        await db.commit()
    return turn_id, message_id


@pytest.mark.asyncio
async def test_process_turn_releases_db_session_while_harness_blocks(
    api_client, db_env, seed_base, monkeypatch
):
    from app.agent import harness as harness_mod

    session_id = "sess-p13"
    turn_id, message_id = await _prepare_active_turn(
        db_env, session_id=session_id, turn_id="turn-p13"
    )
    counting = _CountingSessionFactory(db_env.factory)
    monkeypatch.setattr(agent_api, "async_session_factory", counting)
    monkeypatch.setattr(agent_api, "_cancel_events", {})

    started = asyncio.Event()
    release = asyncio.Event()
    seen: dict[str, object] = {}

    async def fake_run(tool_ctx, messages, **kwargs):
        seen["db"] = tool_ctx.db
        seen["session_factory"] = tool_ctx.session_factory
        seen["active_before"] = counting.active
        started.set()
        await release.wait()
        seen["active_after"] = counting.active
        return harness_mod.HarnessResult(
            kind="chat", content="并发完成", reasoning="", tool_calls=[]
        )

    monkeypatch.setattr(harness_mod, "run_agent_turn", fake_run)
    cancel_event = asyncio.Event()
    task = asyncio.create_task(
        agent_api._process_message_turn(
            session_id, message_id, "你好", [], "test-model", cancel_event, turn_id
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)

    assert seen["db"] is None
    assert seen["session_factory"] is counting
    assert seen["active_before"] == 0
    assert counting.active == 0

    # 阻塞期间另一个请求仍能读取会话，不会被长轮次占住连接/行锁。
    get_resp = await api_client.get(f"/api/v1/agent/sessions/{session_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["data"]["status"] == "planning"

    release.set()
    await asyncio.wait_for(task, timeout=5.0)
    assert seen["active_after"] == 0
    row = await _read_session(db_env, session_id)
    assert row.status == "success"
    assert row.state["active_turn"] is None
    messages = await _read_messages(db_env, session_id)
    assistant = next(item for item in messages if item.id == message_id)
    assert assistant.content == "并发完成"
    assert assistant.meta["streaming"] is False


@pytest.mark.asyncio
async def test_stop_request_works_while_harness_blocks(api_client, db_env, seed_base, monkeypatch):
    from app.agent import harness as harness_mod

    session_id = "sess-p13-stop"
    turn_id, message_id = await _prepare_active_turn(
        db_env, session_id=session_id, turn_id="turn-p13-stop"
    )
    monkeypatch.setattr(agent_api, "_cancel_events", {})

    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_run(tool_ctx, messages, **kwargs):
        started.set()
        await release.wait()
        return harness_mod.HarnessResult(
            kind="chat", content="停止后不应覆盖", reasoning="", tool_calls=[]
        )

    monkeypatch.setattr(harness_mod, "run_agent_turn", fake_run)
    cancel_event = asyncio.Event()
    agent_api._cancel_events[session_id] = cancel_event
    task = asyncio.create_task(
        agent_api._process_message_turn(
            session_id, message_id, "你好", [], "test-model", cancel_event, turn_id
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)

    stop_resp = await api_client.post(f"/api/v1/agent/sessions/{session_id}/stop")
    assert stop_resp.status_code == 200
    assert cancel_event.is_set()

    release.set()
    await asyncio.wait_for(task, timeout=5.0)
    row = await _read_session(db_env, session_id)
    assert row.status == "success"
    assert row.state["active_turn"] is None
    messages = await _read_messages(db_env, session_id)
    assistant = next(item for item in messages if item.id == message_id)
    assert assistant.meta["streaming"] is False
    assert assistant.meta["stopped"] is True
    assert assistant.content == ""


def test_turn_staleness_prefers_heartbeat_and_ignores_in_process_cancel(monkeypatch):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(seconds=agent_api.STALE_TURN_SECONDS + 60)).isoformat()
    fresh = now.isoformat()
    monkeypatch.setattr(agent_api, "_cancel_events", {})

    assert agent_api._turn_is_stale("s1", {"started_at": old, "heartbeat_at": fresh}) is False
    assert agent_api._turn_is_stale("s1", {"started_at": fresh, "heartbeat_at": old}) is True
    assert agent_api._turn_is_stale("s1", {"started_at": old}) is True
    assert agent_api._turn_is_stale("s1", {}) is False
    assert agent_api._turn_is_stale("s1", None) is False

    agent_api._cancel_events["s1"] = asyncio.Event()
    assert agent_api._turn_is_stale("s1", {"started_at": old}) is False


@pytest.mark.asyncio
async def test_persist_message_refreshes_heartbeat_and_rejects_stopped(
    db_env, seed_base, monkeypatch
):
    monkeypatch.setattr(agent_api, "async_session_factory", db_env.factory)
    old_heartbeat = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    turn_id, message_id = await _prepare_active_turn(
        db_env,
        session_id="sess-heartbeat",
        turn_id="turn-heartbeat",
        heartbeat_at=old_heartbeat,
    )

    ok = await agent_api._persist_message(
        message_id,
        "第一段",
        {"streaming": True},
        session_id="sess-heartbeat",
        turn_id=turn_id,
    )
    assert ok is True
    row = await _read_session(db_env, "sess-heartbeat")
    heartbeat = row.state["active_turn"]["heartbeat_at"]
    assert heartbeat != old_heartbeat
    assert (
        datetime.now(timezone.utc) - datetime.fromisoformat(heartbeat)
    ).total_seconds() < 60
    assert row.state["revision"] == 2

    async with db_env.factory() as db:
        message = await db.get(AgentMessage, message_id)
        message.meta = {**message.meta, "stopped": True}
        await db.commit()

    rejected = await agent_api._persist_message(
        message_id,
        "不应写入",
        {"streaming": True},
        session_id="sess-heartbeat",
        turn_id=turn_id,
    )
    assert rejected is False
    async with db_env.factory() as db:
        message = await db.get(AgentMessage, message_id)
        assert message.content == "第一段"


@pytest.mark.asyncio
async def test_heal_stale_turn_keeps_long_running_turn_with_fresh_heartbeat(
    db_env, seed_base, monkeypatch
):
    monkeypatch.setattr(agent_api, "_cancel_events", {})
    now = datetime.now(timezone.utc)
    await _prepare_active_turn(
        db_env,
        session_id="sess-long-turn",
        turn_id="turn-long",
        started_at=(now - timedelta(minutes=10)).isoformat(),
        heartbeat_at=now.isoformat(),
    )
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-long-turn")
        await agent_api._heal_stale_turn(db, row)

    row = await _read_session(db_env, "sess-long-turn")
    assert row.status == "planning"
    assert row.state["active_turn"]["id"] == "turn-long"
    messages = await _read_messages(db_env, "sess-long-turn")
    assert messages[-1].meta["streaming"] is True


@pytest.mark.asyncio
async def test_heal_stale_turn_clears_dead_turn_and_converges_trace(
    db_env, seed_base, monkeypatch
):
    monkeypatch.setattr(agent_api, "_cancel_events", {})
    old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    await _prepare_active_turn(
        db_env,
        session_id="sess-dead-turn",
        turn_id="turn-dead",
        previous_status="idle",
        started_at=old,
        message_age_seconds=600,
        meta={
            "kind": "chat",
            "streaming": True,
            "stopped": False,
            "tool_calls": [
                {
                    "id": "call-dead",
                    "name": "get_task_logs",
                    "status": "running",
                    "result_preview": "",
                }
            ],
            "thinking": {"status": "thinking", "duration_ms": 0, "steps": []},
        },
    )
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-dead-turn")
        await agent_api._heal_stale_turn(db, row)

    row = await _read_session(db_env, "sess-dead-turn")
    assert row.status == "idle"
    assert row.state["active_turn"] is None
    assert row.state["revision"] >= 2
    messages = await _read_messages(db_env, "sess-dead-turn")
    message = messages[-1]
    assert message.meta["streaming"] is False
    assert message.meta["stopped"] is True
    call = message.meta["tool_calls"][0]
    assert call["status"] == "error"
    assert call["result_preview"] == "已停止"


@pytest.mark.asyncio
async def test_process_turn_cancels_when_persist_reports_turn_invalidated(
    api_client, db_env, seed_base, monkeypatch
):
    from app.agent import harness as harness_mod

    session_id = "sess-flush-fail"
    turn_id, message_id = await _prepare_active_turn(
        db_env, session_id=session_id, turn_id="turn-flush-fail", previous_status="idle"
    )
    monkeypatch.setattr(agent_api, "_cancel_events", {})
    calls = {"n": 0}

    async def fake_persist(*args, **kwargs):
        calls["n"] += 1
        return calls["n"] == 1

    async def fake_run(tool_ctx, messages, *, cancel_event=None, on_progress=None, **kwargs):
        await asyncio.sleep(0.25)
        if on_progress is not None:
            await on_progress({"content": "半截", "reasoning": "", "tool_calls": []})
        return harness_mod.HarnessResult(
            kind="chat", content="不应继续", reasoning="", tool_calls=[]
        )

    monkeypatch.setattr(agent_api, "_persist_message", fake_persist)
    monkeypatch.setattr(harness_mod, "run_agent_turn", fake_run)
    cancel_event = asyncio.Event()
    await asyncio.wait_for(
        agent_api._process_message_turn(
            session_id, message_id, "你好", [], "test-model", cancel_event, turn_id
        ),
        timeout=5.0,
    )

    assert calls["n"] >= 2
    assert cancel_event.is_set()
    row = await _read_session(db_env, session_id)
    assert row.state["active_turn"] is None


@pytest.mark.asyncio
async def test_stop_endpoint_converges_running_tool_trace(api_client, db_env):
    await _add_session(
        db_env,
        session_id="sess-stop-trace",
        status="planning",
        state=_active_state("turn-stop-trace"),
    )
    async with db_env.factory() as db:
        db.add(
            AgentMessage(
                session_id="sess-stop-trace",
                role="assistant",
                content="半截",
                meta={
                    "kind": "chat",
                    "streaming": True,
                    "stopped": False,
                    "tool_calls": [
                        {
                            "id": "call-running",
                            "name": "get_task_logs",
                            "status": "running",
                            "result_preview": "",
                        }
                    ],
                    "thinking": {"status": "thinking", "duration_ms": 0, "steps": []},
                },
            )
        )
        await db.commit()

    response = await api_client.post("/api/v1/agent/sessions/sess-stop-trace/stop")
    assert response.status_code == 200
    messages = await _read_messages(db_env, "sess-stop-trace")
    meta = messages[-1].meta
    assert meta["tool_calls"][0]["status"] == "error"
    assert meta["tool_calls"][0]["result_preview"] == "已停止"
    assert meta["streaming"] is False
    assert meta["stopped"] is True


@pytest.mark.asyncio
async def test_propose_step_retry_pins_upstream_run1_version(db_env, seed_base, monkeypatch):
    from app.agent import tools as tools_mod

    async with db_env.factory() as db:
        await _seed_artifact_version(
            db,
            artifact_id="art-run2",
            version_id="ver-run2",
            standard_type="molecule_table",
            name="第二轮分子表",
            filename="run2.csv",
            version=2,
            source_task_id="task-run2",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-run1",
            version_id="ver-run1",
            standard_type="molecule_table",
            name="第一轮分子表",
            filename="run1.csv",
            version=1,
            source_task_id="task-run1",
        )
        await db.commit()

    source_plan = _plan(
        plan_id="plan_1",
        status="failed",
        approved=True,
        steps=[
            _step(
                "s1",
                tool_slug="boltz2-structure-prediction",
                status="success",
                task_id="task-run1",
            ),
            _step("s2", tool_slug="molp-pc-admet-prediction", status="failed"),
        ],
    )
    source_plan["run_generation"] = 3
    state = {"plans": [source_plan], "active_plan_id": "plan_1"}
    async with db_env.factory() as db:
        from app.agent.context import build_tool_catalog

        catalog = await build_tool_catalog(db)
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_state=state,
            session_status="failed",
            project_context={"tools": catalog, "proteins": []},
            user_message="从 ADMET 重跑",
        )
        res = await tools_mod.execute_tool(
            ctx, "propose_step_retry", {"step_key": "s2", "reason": "验证钉扎"}
        )

    assert res.get("ok") is True
    retry_source = ctx.staged_plan["retry_source"]
    assert retry_source["plan_id"] == "plan_1"
    assert retry_source["run_generation"] == 3
    assert retry_source["step_key"] == "s2"
    assert retry_source["pinned_versions"] == {"molecule_table@1": "ver-run1"}


@pytest.mark.asyncio
async def test_propose_step_retry_rejects_unknown_plan_and_disabled_step(db_env, seed_base):
    from app.agent import tools as tools_mod

    state = {
        "plans": [
            _plan(
                steps=[
                    _step(
                        "s1",
                        tool_slug="molp-pc-admet-prediction",
                        status="failed",
                        enabled=False,
                    )
                ]
            )
        ],
        "active_plan_id": "plan_1",
    }
    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_state=state,
            session_status="failed",
            project_context={"tools": [], "proteins": []},
            user_message="重跑",
        )
        missing = await tools_mod.execute_tool(
            ctx, "propose_step_retry", {"plan_id": "plan_missing"}
        )
        assert "未找到指定的方案" in missing["error"]

        unknown_step = await tools_mod.execute_tool(
            ctx, "propose_step_retry", {"plan_id": "plan_1", "step_key": "nope"}
        )
        assert "未找到步骤" in unknown_step["error"]

        disabled = await tools_mod.execute_tool(
            ctx, "propose_step_retry", {"plan_id": "plan_1", "step_key": "s1"}
        )
        assert "已被禁用" in disabled["error"]


@pytest.mark.asyncio
async def test_validate_pinned_versions_checks_availability_and_project(db_env, seed_base):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with db_env.factory() as db:
        db.add(
            Project(
                id="project-2",
                organization_id="org-1",
                created_by="user-1",
                name="其他项目",
                status="active",
            )
        )
        await db.flush()
        await _seed_artifact_version(
            db,
            artifact_id="art-pin-ok",
            version_id="ver-pin-ok",
            standard_type="molecule_table",
            name="可用钉扎",
            filename="pin-ok.csv",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-pin-expired",
            version_id="ver-pin-expired",
            standard_type="molecule_table",
            name="过期钉扎",
            filename="pin-expired.csv",
            expires_at=now - timedelta(hours=1),
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-pin-deleted",
            version_id="ver-pin-deleted",
            standard_type="molecule_table",
            name="删除钉扎",
            filename="pin-deleted.csv",
            status="deleted",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-pin-other",
            version_id="ver-pin-other",
            project_id="project-2",
            standard_type="molecule_table",
            name="跨项目钉扎",
            filename="pin-other.csv",
        )
        await db.commit()

    async with db_env.factory() as db:
        assert (
            await engine_mod.validate_pinned_versions(
                db, "project-1", {"molecule_table@1": "ver-pin-ok"}
            )
            is None
        )
        assert (
            await engine_mod.validate_pinned_versions(
                db, "project-1", {"molecule_table@1": "ver-missing"}
            )
            == "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
        )
        assert await engine_mod.validate_pinned_versions(
            db, "project-1", {"molecule_table@1": "ver-pin-expired"}
        ) == "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
        assert await engine_mod.validate_pinned_versions(
            db, "project-1", {"molecule_table@1": "ver-pin-deleted"}
        ) == "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
        assert await engine_mod.validate_pinned_versions(
            db, "project-1", {"molecule_table@1": "ver-pin-other"}
        ) == "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"


def _retry_plan_state(pinned_version: str = "ver-run1") -> dict:
    plan = _plan(
        plan_id="plan_1",
        status="running",
        approved=True,
        steps=[_step("s1", tool_slug="molp-pc-admet-prediction", status="failed")],
    )
    plan["retry_source"] = {
        "plan_id": "plan_1",
        "run_generation": 2,
        "step_key": "s1",
        "pinned_versions": {"molecule_table@1": pinned_version},
    }
    return {"plans": [plan], "active_plan_id": "plan_1", "previous_status": "success"}


@pytest.mark.asyncio
async def test_submit_step_uses_pinned_versions_as_baseline_and_available_overrides(
    db_env, seed_base, monkeypatch
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with db_env.factory() as db:
        await _seed_artifact_version(
            db,
            artifact_id="art-run1",
            version_id="ver-run1",
            standard_type="molecule_table",
            name="第一轮分子表",
            filename="run1.csv",
            version=1,
            source_task_id="task-run1",
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-run2",
            version_id="ver-run2",
            standard_type="molecule_table",
            name="第二轮分子表",
            filename="run2.csv",
            version=2,
            source_task_id="task-run2",
        )
        await db.commit()

    captured: dict[str, object] = {}

    async def fake_create(*, db, current_user, task_data, extra_data=None):
        captured["task_data"] = task_data
        return SimpleNamespace(id="task-new")

    monkeypatch.setattr(engine_mod, "create_and_schedule_tool_task", fake_create)
    await _add_session(
        db_env,
        session_id="sess-submit-pin",
        status="running",
        state=_retry_plan_state(),
    )

    async with db_env.factory() as db:
        session_row = await db.get(AgentSession, "sess-submit-pin")
        step = _step("s1", tool_slug="molp-pc-admet-prediction", status="failed")
        task = await engine_mod.submit_step(
            db,
            session_row=session_row,
            step=step,
            available={},
            actor_user_id="user-1",
        )
        assert task is not None
        assert captured["task_data"].input_bindings == {"molecules": "ver-run1"}

    async with db_env.factory() as db:
        session_row = await db.get(AgentSession, "sess-submit-pin")
        step = _step("s1", tool_slug="molp-pc-admet-prediction", status="failed")
        task = await engine_mod.submit_step(
            db,
            session_row=session_row,
            step=step,
            available={"molecule_table@1": "ver-run2"},
            actor_user_id="user-1",
        )
        assert task is not None
        assert captured["task_data"].input_bindings == {"molecules": "ver-run2"}

    async with db_env.factory() as db:
        ver = await db.get(ArtifactVersion, "ver-run1")
        ver.expires_at = now - timedelta(hours=1)
        await db.commit()

    async with db_env.factory() as db:
        session_row = await db.get(AgentSession, "sess-submit-pin")
        step = _step("s1", tool_slug="molp-pc-admet-prediction", status="failed")
        task = await engine_mod.submit_step(
            db,
            session_row=session_row,
            step=step,
            available={},
            actor_user_id="user-1",
        )
        assert task is None
        assert step["status"] == "failed"
        assert step["error"] == "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"


@pytest.mark.asyncio
async def test_plan_validation_rejects_expired_pinned_version(db_env, seed_base):
    from fastapi import HTTPException

    async with db_env.factory() as db:
        await _seed_artifact_version(
            db,
            artifact_id="art-approve-pin",
            version_id="ver-approve-pin",
            standard_type="molecule_table",
            name="审批钉扎",
            filename="approve-pin.csv",
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1),
        )
        await db.commit()

    plan = _plan(
        status="awaiting_approval",
        steps=[_step("s1", tool_slug="molp-pc-admet-prediction", status="pending")],
    )
    plan["retry_source"] = {
        "plan_id": "plan_1",
        "run_generation": 1,
        "step_key": "s1",
        "pinned_versions": {"molecule_table@1": "ver-approve-pin"},
    }
    await _add_session(
        db_env, session_id="sess-approve-pin", status="awaiting_approval", state={}
    )
    async with db_env.factory() as db:
        row = await db.get(AgentSession, "sess-approve-pin")
        with pytest.raises(HTTPException) as excinfo:
            await agent_api._validate_plan_or_400(db, row, plan)
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"


def test_sanitize_json_value_removes_non_finite_and_normalizes_keys():
    raw = {
        "nan": float("nan"),
        "inf": float("inf"),
        "ninf": float("-inf"),
        "list": [float("inf"), 1.5, float("nan")],
        3: {"nested": float("-inf")},
        "ok": True,
    }
    cleaned = agent_api._sanitize_json_value(raw)
    assert cleaned["nan"] is None
    assert cleaned["inf"] is None
    assert cleaned["ninf"] is None
    assert cleaned["list"] == [None, 1.5, None]
    assert cleaned["3"] == {"nested": None}
    assert cleaned["ok"] is True
    json.dumps(cleaned, ensure_ascii=False, allow_nan=False)


@pytest.mark.asyncio
async def test_execute_tool_rejects_nan_arguments(db_env, seed_base):
    from app.agent import tools as tools_mod

    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        res = await tools_mod.execute_tool(
            ctx, "get_task_detail", '{"task_id": "task-x", "bad": NaN}'
        )
    assert "工具参数 JSON 解析失败" in res["error"]
    assert "不允许非有限数值" in res["error"]


@pytest.mark.asyncio
async def test_send_message_with_nan_tool_arguments_persists_valid_json(
    api_client, db_env, seed_base, monkeypatch
):
    await _add_session(db_env, session_id="sess-nan-tool", status="idle", state={})
    rounds = {"n": 0}

    async def nan_stream(messages, **kwargs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "call-nan",
                        "type": "function",
                        "function": {
                            "name": "get_task_logs",
                            "arguments": '{"task_id": "task-nan", "tail_lines": NaN}',
                        },
                    }
                ],
            }
            return
        tool_messages = [item for item in messages if item.get("role") == "tool"]
        assert tool_messages
        assert "工具参数 JSON 解析失败" in tool_messages[-1]["content"]
        assert "不允许非有限数值" in tool_messages[-1]["content"]
        yield {"type": "content", "text": "工具参数包含非法数值，已安全结束。"}

    monkeypatch.setattr(llm_mod, "chat_stream_events", nan_stream)
    done = asyncio.Event()
    original_finalize = agent_api._finalize_chat

    async def wrapped_finalize(*args, **kwargs):
        await original_finalize(*args, **kwargs)
        done.set()

    monkeypatch.setattr(agent_api, "_finalize_chat", wrapped_finalize)
    response = await api_client.post(
        "/api/v1/agent/sessions/sess-nan-tool/messages", json={"content": "读日志"}
    )
    assert response.status_code == 200
    await asyncio.wait_for(done.wait(), timeout=5.0)

    messages = await _read_messages(db_env, "sess-nan-tool")
    assistant = [item for item in messages if item.role == "assistant"][-1]
    assert assistant.content == "工具参数包含非法数值，已安全结束。"
    call = assistant.meta["tool_calls"][0]
    assert call["status"] == "error"
    assert "工具参数 JSON 解析失败" in call["result_preview"]
    json.dumps(assistant.meta, ensure_ascii=False, allow_nan=False)
    row = await _read_session(db_env, "sess-nan-tool")
    assert row.status == "idle"
    assert row.state["active_turn"] is None


# ---------------------------------------------------------------------------
# Codex Review P2：工具调用降级 / 流式预览 / 表格与日志 / 计划校验 / 轨迹目标
# ---------------------------------------------------------------------------


def test_looks_like_tool_calling_unsupported_classification():
    assert llm_mod._looks_like_tool_calling_unsupported(
        "tools parameter is not supported by this model"
    )
    assert llm_mod._looks_like_tool_calling_unsupported("unknown field tool_choice")
    assert llm_mod._looks_like_tool_calling_unsupported(
        "function calling is unsupported for this endpoint"
    )
    assert not llm_mod._looks_like_tool_calling_unsupported(
        "context length exceeded maximum tokens"
    )
    assert not llm_mod._looks_like_tool_calling_unsupported("invalid api key")
    assert not llm_mod._looks_like_tool_calling_unsupported("")


class _FakeHttpResponse:
    def __init__(self, status_code: int, body: bytes = b"", lines: list[str] | None = None):
        self.status_code = status_code
        self._body = body
        self._lines = lines or []

    async def aread(self) -> bytes:
        return self._body

    def raise_for_status(self) -> None:
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeHttpStream:
    def __init__(self, response: _FakeHttpResponse) -> None:
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeHttpClient:
    def __init__(self, response: _FakeHttpResponse) -> None:
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def stream(self, *args, **kwargs):
        return _FakeHttpStream(self._response)


def _patch_llm_http_response(monkeypatch, response: _FakeHttpResponse) -> None:
    monkeypatch.setattr(
        llm_mod.httpx, "AsyncClient", lambda *args, **kwargs: _FakeHttpClient(response)
    )


@pytest.mark.asyncio
async def test_chat_stream_events_http_400_context_length_is_not_tool_unsupported(monkeypatch):
    _patch_llm_http_response(
        monkeypatch,
        _FakeHttpResponse(400, b'{"error":"context length exceeded maximum tokens"}'),
    )
    tools = [{"type": "function", "function": {"name": "x", "parameters": {}}}]
    with pytest.raises(RuntimeError) as excinfo:
        async for _event in llm_mod.chat_stream_events([{"role": "user", "content": "hi"}], tools=tools):
            pass
    assert not isinstance(excinfo.value, llm_mod.ToolCallingUnsupportedError)
    assert "LLM 请求失败（HTTP 400）" in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, b'{"error":"tools parameter is not supported by this model"}'),
        (422, b'{"error":"unknown field tool_choice"}'),
    ],
)
async def test_chat_stream_events_http_400_tools_unsupported_raises(monkeypatch, status, body):
    _patch_llm_http_response(monkeypatch, _FakeHttpResponse(status, body))
    tools = [{"type": "function", "function": {"name": "x", "parameters": {}}}]
    with pytest.raises(llm_mod.ToolCallingUnsupportedError):
        async for _event in llm_mod.chat_stream_events([{"role": "user", "content": "hi"}], tools=tools):
            pass


@pytest.mark.asyncio
async def test_chat_stream_events_sse_error_frame_classification(monkeypatch):
    _patch_llm_lines(
        monkeypatch,
        ['data: {"error":{"message":"tools are not supported by this model"}}'],
    )
    tools = [{"type": "function", "function": {"name": "x", "parameters": {}}}]
    with pytest.raises(llm_mod.ToolCallingUnsupportedError):
        async for _event in llm_mod.chat_stream_events([{"role": "user", "content": "hi"}], tools=tools):
            pass

    _patch_llm_lines(
        monkeypatch,
        ['data: {"error":{"message":"upstream gateway timeout"}}'],
    )
    monkeypatch.setattr(llm_mod, "_backoff_delay", lambda attempt: 0.0)
    # timeout 属瞬时故障：重试耗尽后仍以 RuntimeError 家族收口，且不误判为 tools 不支持。
    with pytest.raises(RuntimeError) as excinfo:
        async for _event in llm_mod.chat_stream_events([{"role": "user", "content": "hi"}]):
            pass
    assert "LLM 流式返回瞬时错误" in str(excinfo.value)

    _patch_llm_lines(
        monkeypatch,
        ['data: {"error":{"message":"invalid api key"}}'],
    )
    with pytest.raises(RuntimeError) as excinfo:
        async for _event in llm_mod.chat_stream_events([{"role": "user", "content": "hi"}]):
            pass
    assert "LLM 流式返回错误" in str(excinfo.value)


@pytest.mark.asyncio
async def test_chat_stream_events_retry_emits_stream_reset_and_recovers(monkeypatch):
    monkeypatch.setenv("AGENT_LLM_RETRIES", "1")
    monkeypatch.setattr(llm_mod, "_backoff_delay", lambda attempt: 0.0)
    attempts = iter([
        [
            'data: {"choices":[{"delta":{"content":"半截"}}]}',
            'data: {"error":{"message":"upstream overloaded, please try again"}}',
        ],
        [
            'data: {"choices":[{"delta":{"content":"完整回复"}}]}',
            "data: [DONE]",
        ],
    ])

    class _Client(_FakeAsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._lines = next(attempts)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", _Client)
    events = [
        event
        async for event in llm_mod.chat_stream_events(
            [{"role": "user", "content": "你好"}], model="group/workbuddy"
        )
    ]
    assert events == [
        {"type": "content", "text": "半截"},
        {"type": "stream_reset"},
        {"type": "content", "text": "完整回复"},
    ]


@pytest.mark.asyncio
async def test_chat_stream_events_finish_reason_length_emits_finish_then_raises(monkeypatch):
    _patch_llm_lines(
        monkeypatch,
        [
            'data: {"choices":[{"finish_reason":"length","delta":{"content":"半截正文"}}]}',
            "data: [DONE]",
        ],
    )
    events: list[dict] = []
    with pytest.raises(RuntimeError) as excinfo:
        async for event in llm_mod.chat_stream_events([{"role": "user", "content": "hi"}]):
            events.append(event)
    assert events and events[0]["type"] == "finish"
    assert events[0]["reason"] == "length"
    assert "max_tokens" in events[0]["error"]
    assert "max_tokens" in str(excinfo.value)


def test_supports_native_tools_accepts_var_keyword(monkeypatch):
    async def fake_var_keyword(messages, **kwargs):
        yield {"type": "content", "text": ""}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_var_keyword)
    assert agent_api._supports_native_tools() is True

    async def fake_explicit(messages, *, model=None):
        yield {"type": "content", "text": ""}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_explicit)
    assert agent_api._supports_native_tools() is False


@pytest.mark.asyncio
async def test_harness_later_round_failure_keeps_trace_and_reports_failure(
    db_env, seed_base, monkeypatch
):
    from app.agent import harness as harness_mod

    tool = seed_base.tools["boltz2-structure-prediction"]
    async with db_env.factory() as db:
        db.add(
            Task(
                id="task-harness-trace",
                user_id="user-1",
                project_id="project-1",
                tool_id=tool["tool_id"],
                tool_version_id=tool["version_id"],
                name="轨迹任务",
                status="FAILED",
                priority="normal",
                error_message="容器退出码 1",
            )
        )
        await db.commit()

    rounds = {"n": 0}

    async def fake_stream(messages, **kwargs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            yield {
                "type": "tool_calls",
                "tool_calls": [
                    {
                        "id": "call-detail",
                        "type": "function",
                        "function": {
                            "name": "get_task_detail",
                            "arguments": '{"task_id": "task-harness-trace"}',
                        },
                    }
                ],
            }
            return
        raise RuntimeError("上游连接中断")

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_stream)
    from app.agent import tools as tools_mod

    tool_ctx = tools_mod.ToolContext(
        project_id="project-1",
        session_factory=db_env.factory,
        project_context={"tools": [], "proteins": []},
        user_message="为什么失败",
    )
    result = await harness_mod.run_agent_turn(
        tool_ctx, [{"role": "user", "content": "为什么失败"}]
    )
    assert result.kind == "chat"
    assert "后续分析中断" in result.content
    assert "RuntimeError" in result.content
    assert result.tool_calls[0]["status"] == "done"
    assert result.tool_calls[0]["target"] == {
        "kind": "task",
        "task_id": "task-harness-trace",
    }


def test_clean_streaming_preview_is_monotonic_and_holds_partial_markers():
    from app.agent import harness as harness_mod

    text = '好的，我来分析。\n[SUGGESTIONS] ["继续"]'
    previous = ""
    for index in range(1, len(text) + 1):
        preview = harness_mod._clean_streaming_preview(text[:index])
        assert preview.startswith(previous)
        previous = preview
    assert previous == "好的，我来分析。"

    plan_text = '说明\n```plan_json\n{"mode":"plan","steps":[]}'
    previous = ""
    for index in range(1, len(plan_text) + 1):
        preview = harness_mod._clean_streaming_preview(plan_text[:index])
        assert preview.startswith(previous)
        previous = preview
    assert previous == "说明"

    assert harness_mod._clean_streaming_preview("[SUGGESTIONS] [\"a\"]") == ""
    assert harness_mod._clean_streaming_preview("[SUG") == ""


@pytest.mark.asyncio
async def test_harness_plan_json_only_fallback_has_no_json_leak(
    db_env, seed_base, monkeypatch
):
    from app.agent import harness as harness_mod

    async with db_env.factory() as db:
        context = await context_mod.build_project_context(db, "project-1")

    async def fake_stream(messages, **kwargs):
        yield {"type": "content", "text": "```plan_json\n"}
        yield {
            "type": "content",
            "text": json.dumps(
                {
                    "mode": "plan",
                    "intent": "重跑 ADMET",
                    "steps": [
                        {
                            "key": "step1",
                            "tool_slug": "molp-pc-admet-prediction",
                            "title": "ADMET",
                            "params": {},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        }
        yield {"type": "content", "text": "\n```"}

    monkeypatch.setattr(llm_mod, "chat_stream_events", fake_stream)
    from app.agent import tools as tools_mod

    tool_ctx = tools_mod.ToolContext(
        project_id="project-1",
        session_factory=db_env.factory,
        project_context=context,
        user_message="重跑 ADMET",
    )
    result = await harness_mod.run_agent_turn(
        tool_ctx, [{"role": "user", "content": "重跑 ADMET"}]
    )
    assert result.kind == "plan"
    assert result.content == "已生成待审批方案，请在右侧确认后执行。"
    assert "plan_json" not in result.content
    assert "{" not in result.content
    assert [step["tool_slug"] for step in result.plan_data["steps"]] == [
        "molp-pc-admet-prediction"
    ]


@pytest.mark.asyncio
async def test_read_table_incremental_utf8_decoding_across_byte_chunks(monkeypatch):
    from app.storage import factory as storage_factory

    text = "SMILES,名称\nCCO,乙醇\nCCN,乙胺\n"
    chunks = [bytes([byte]) for byte in text.encode("utf-8")]
    monkeypatch.setattr(
        storage_factory, "get_storage_backend", lambda *args, **kwargs: _FakeStorage(chunks)
    )
    header, body, total_rows, truncated = await engine_mod._read_table(
        _FakeTableDb(), "version-utf8", max_rows=10
    )
    assert header == ["SMILES", "名称"]
    assert body == [["CCO", "乙醇"], ["CCN", "乙胺"]]
    assert total_rows == 2
    assert truncated is False


def test_to_float_handles_thousands_and_non_finite():
    from app.agent import tools as tools_mod

    assert tools_mod._to_float("1,234.5") == 1234.5
    assert tools_mod._to_float("+12,345") == 12345.0
    assert tools_mod._to_float("1,23") is None
    assert tools_mod._to_float("1.23") == 1.23
    assert tools_mod._to_float("nan") is None
    assert tools_mod._to_float("inf") is None
    assert tools_mod._to_float("-inf") is None
    assert tools_mod._to_float(True) is None
    assert tools_mod._to_float(None) is None
    assert tools_mod._to_float("0") == 0.0


def test_matches_filter_contains_uses_string_expected():
    from app.agent import tools as tools_mod

    assert tools_mod._matches_filter("value=0", "contains", 0) is True
    assert tools_mod._matches_filter("flag=False", "contains", False) is True
    assert tools_mod._matches_filter("abc", "contains", None) is True
    assert tools_mod._matches_filter("abc", "contains", "b") is True
    assert tools_mod._matches_filter("abc", "contains", "z") is False


@pytest.mark.asyncio
async def test_query_molecule_table_sorts_non_finite_last_and_flags_sample_stats(
    db_env, seed_base, monkeypatch
):
    from app.agent import tools as tools_mod

    async with db_env.factory() as db:
        await _seed_artifact_version(
            db,
            artifact_id="art-query",
            version_id="ver-query",
            standard_type="molecule_table",
            name="查询表",
            filename="query.csv",
        )
        await db.commit()

    sort_header = ["SMILES", "score"]
    sort_rows = [
        ["m1", "1.5"],
        ["m2", "nan"],
        ["m3", "3.0"],
        ["m4", "inf"],
        ["m5", ""],
    ]

    async def fake_sorted(db, version_id, max_rows=50):
        return sort_header, sort_rows, len(sort_rows), False

    monkeypatch.setattr(tools_mod, "_read_table", fake_sorted)
    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        sorted_res = await tools_mod.execute_tool(
            ctx,
            "query_molecule_table",
            {"artifact_id": "art-query", "sort_by": "score", "sort_order": "desc", "top_k": 10},
        )
    assert [row["score"] for row in sorted_res["rows"]] == [
        "3.0",
        "1.5",
        "nan",
        "inf",
        "",
    ]
    assert sorted_res["total_rows_exact"] is True
    assert "stats_note" not in sorted_res

    sample_header = ["SMILES", "mw"]
    sample_rows = [[f"mol-{index}", str(100 + index)] for index in range(7)]

    async def fake_sampled(db, version_id, max_rows=50):
        return sample_header, sample_rows, 100, True

    monkeypatch.setattr(tools_mod, "_read_table", fake_sampled)
    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        sample_res = await tools_mod.execute_tool(
            ctx,
            "query_molecule_table",
            {
                "artifact_id": "art-query",
                "filters": [{"column": "SMILES", "op": "contains", "value": 0}],
            },
        )
    assert sample_res["total_rows"] == 100
    assert sample_res["scanned_rows"] == 7
    assert sample_res["matched_rows"] == 1
    assert sample_res["truncated"] is True
    assert sample_res["total_rows_exact"] is False
    assert "仅统计已扫描样本行" in sample_res["stats_note"]


async def _seed_task_with_logs(db_env, seed_base, logs: list[dict]) -> str:
    from app.models.tasks import TaskLog

    tool = seed_base.tools["boltz2-structure-prediction"]
    task_id = "task-logs"
    async with db_env.factory() as db:
        db.add(
            Task(
                id=task_id,
                user_id="user-1",
                project_id="project-1",
                tool_id=tool["tool_id"],
                tool_version_id=tool["version_id"],
                name="日志任务",
                status="FAILED",
                priority="normal",
                error_message="运行失败",
            )
        )
        for item in logs:
            db.add(
                TaskLog(
                    id=item["id"],
                    task_id=task_id,
                    timestamp=item["timestamp"],
                    level=item["level"],
                    message=item["message"],
                    log_data=item.get("log_data") or {},
                )
            )
        await db.commit()
    return task_id


@pytest.mark.asyncio
async def test_get_task_logs_error_mode_merges_runtime_and_dedupes(db_env, seed_base):
    from app.agent import tools as tools_mod

    base = datetime(2026, 12, 2, 10, 0, 0)
    await _seed_task_with_logs(
        db_env,
        seed_base,
        [
            {
                "id": "log-1",
                "timestamp": base + timedelta(seconds=1),
                "level": "ERROR",
                "message": "ERROR_EARLY",
            },
            {
                "id": "log-2",
                "timestamp": base + timedelta(seconds=2),
                "level": "INFO",
                "message": "INFO_NOT_RUNTIME",
                "log_data": {"source": "stdout"},
            },
            {
                "id": "log-3",
                "timestamp": base + timedelta(seconds=3),
                "level": "INFO",
                "message": "runtime-3",
                "log_data": {"source": "runtime"},
            },
            {
                "id": "log-4",
                "timestamp": base + timedelta(seconds=4),
                "level": "ERROR",
                "message": "ERROR_4",
                "log_data": {"source": "runtime"},
            },
            {
                "id": "log-5",
                "timestamp": base + timedelta(seconds=5),
                "level": "INFO",
                "message": "runtime-5",
                "log_data": {"source": "runtime"},
            },
        ],
    )

    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        short = await tools_mod.execute_tool(
            ctx, "get_task_logs", {"task_id": "task-logs", "level": "ERROR", "tail_lines": 3}
        )
        full = await tools_mod.execute_tool(
            ctx, "get_task_logs", {"task_id": "task-logs", "level": "ERROR", "tail_lines": 10}
        )

    assert short["line_count"] == 3
    assert "runtime-3" in short["logs"]
    assert "ERROR_4" in short["logs"]
    assert "runtime-5" in short["logs"]
    assert "ERROR_EARLY" not in short["logs"]
    assert "INFO_NOT_RUNTIME" not in short["logs"]
    assert "已自动合并最近的全部级别运行日志尾部" in short["note"]

    assert full["line_count"] == 4
    assert "ERROR_EARLY" in full["logs"]
    assert "INFO_NOT_RUNTIME" not in full["logs"]
    positions = [
        full["logs"].index(token)
        for token in ("ERROR_EARLY", "runtime-3", "ERROR_4", "runtime-5")
    ]
    assert positions == sorted(positions)


@pytest.mark.asyncio
async def test_get_task_logs_truncates_oversized_single_line(db_env, seed_base):
    from app.agent import tools as tools_mod

    await _seed_task_with_logs(
        db_env,
        seed_base,
        [
            {
                "id": "log-huge",
                "timestamp": datetime(2026, 12, 2, 11, 0, 0),
                "level": "INFO",
                "message": "X" * 20000,
            }
        ],
    )
    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        res = await tools_mod.execute_tool(
            ctx, "get_task_logs", {"task_id": "task-logs", "tail_lines": 5}
        )
    assert res["truncated"] is True
    assert res["line_count"] == 1
    assert len(res["logs"]) == 12000
    assert res["logs"].startswith(tools_mod._LOG_TRUNCATED_PREFIX)


@pytest.mark.asyncio
async def test_get_tool_schema_falls_back_to_legacy_input_types(db_env, seed_base, monkeypatch):
    from app.agent import tools as tools_mod

    async def fake_load_schemas(db, slugs):
        return {}

    monkeypatch.setattr(tools_mod, "load_parameter_schemas", fake_load_schemas)
    legacy_meta = {
        "slug": "legacy-tool",
        "name": "旧版工具",
        "stage": "generation",
        "description": "旧模板",
        "input_types": ["protein"],
        "output_types": ["molecule"],
        "params_schema": {},
    }
    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            project_context={"tools": [legacy_meta], "proteins": []},
        )
        res = await tools_mod.execute_tool(
            ctx, "get_tool_schema", {"tool_slug": "legacy-tool"}
        )
    assert res["inputs"] == ["protein"]
    assert res["outputs"] == ["molecule"]
    assert res["param_count"] == 0
    assert res["name"] == "旧版工具"


@pytest.mark.asyncio
async def test_propose_plan_rejects_non_dict_and_too_many_steps(db_env, seed_base):
    from app.agent import tools as tools_mod

    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        non_dict = await tools_mod.execute_tool(
            ctx, "propose_plan", {"intent": "测试", "steps": ["bad-step"]}
        )
        assert non_dict["ok"] is False
        assert "JSON 对象" in non_dict["validation_errors"][0]

        too_many = await tools_mod.execute_tool(
            ctx,
            "propose_plan",
            {
                "intent": "测试",
                "steps": [{"tool_slug": "boltz2-structure-prediction"} for _ in range(7)],
            },
        )
        assert too_many["ok"] is False
        assert "不能超过 6 步" in too_many["validation_errors"][0]


def test_extract_trace_target_maps_tools():
    from app.agent import tools as tools_mod

    assert tools_mod.extract_trace_target(
        "get_task_detail", {"id": "task-1", "status": "SUCCESS"}
    ) == {"kind": "task", "task_id": "task-1"}
    assert tools_mod.extract_trace_target(
        "get_task_logs", {"task_id": "task-2", "line_count": 3}
    ) == {"kind": "task", "task_id": "task-2"}
    assert tools_mod.extract_trace_target(
        "inspect_artifact_table",
        {"artifact_id": "art-1", "version_id": "ver-1", "artifact_type": "molecule_table"},
    ) == {
        "kind": "artifact",
        "artifact_id": "art-1",
        "version_id": "ver-1",
        "artifact_type": "molecule_table",
    }
    assert tools_mod.extract_trace_target(
        "query_molecule_table", {"artifact_id": "art-1", "version_id": "ver-1"}
    ) == {"kind": "artifact", "artifact_id": "art-1", "version_id": "ver-1"}
    assert tools_mod.extract_trace_target(
        "get_session_steps", {"active_plan": {"id": "plan-1"}}
    ) == {"kind": "overview", "plan_id": "plan-1"}
    assert tools_mod.extract_trace_target(
        "get_session_steps", {"plans_summary": [{"id": "plan-2"}]}
    ) == {"kind": "overview", "plan_id": "plan-2"}
    assert tools_mod.extract_trace_target("get_compute_overview", {"scope": "project"}) is None
    assert tools_mod.extract_trace_target("get_task_detail", {"error": "不存在"}) is None


@pytest.mark.asyncio
async def test_summarize_step_outputs_includes_artifact_refs(db_env, seed_base, monkeypatch):
    output = SimpleNamespace(
        artifact_id="art-sum",
        version_id="ver-sum",
        artifact_type="binding_pocket",
        version=2,
        standard_type="binding_pocket",
        metrics_json={},
        summary_json={},
    )

    async def fake_outputs(db, task_id):
        return [output]

    monkeypatch.setattr(engine_mod, "artifact_outputs_for_task", fake_outputs)
    summary = await engine_mod.summarize_step_outputs(
        None,
        SimpleNamespace(id="task-sum", outputs=None),
        {"stage": "pocket", "tool_slug": "pocket2mol-pocket-prediction"},
    )
    assert summary["artifacts"] == [
        {
            "version_id": "ver-sum",
            "artifact_type": "binding_pocket",
            "version": 2,
            "artifact_id": "art-sum",
        }
    ]
    assert summary["download_url"] == "/api/v1/artifacts/versions/ver-sum/download"


@pytest.mark.asyncio
async def test_compute_overview_disabled_admin_gets_project_scope(db_env, seed_base, monkeypatch):
    from app.agent import tools as tools_mod

    monkeypatch.setattr(tools_mod, "build_k8s_compute_overview", _fake_cluster_overview)
    async with db_env.factory() as db:
        db.add(
            User(
                id="user-disabled-admin",
                email="disabled-admin@example.com",
                password_hash="x",
                username="user-disabled-admin",
                display_name="已禁用管理员",
                role="admin",
                status="disabled",
            )
        )
        await db.commit()

    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            actor_user_id="user-disabled-admin",
            project_context={"tools": [], "proteins": []},
        )
        res = await tools_mod.execute_tool(ctx, "get_compute_overview", {})

    assert res["scope"] == "project"
    assert res["nodes"] == []
    assert "node-secret" not in json.dumps(res, ensure_ascii=False)


@pytest.mark.asyncio
async def test_propose_step_retry_chained_retry_preserves_inherited_pinned_versions(
    db_env, seed_base, monkeypatch
):
    from app.agent import tools as tools_mod

    source_plan = _plan(
        plan_id="plan_2",
        status="failed",
        approved=True,
        steps=[
            _step(
                "step_3",
                tool_slug="pocket2mol-pocket-prediction",
                status="success",
                task_id="task-s3",
            ),
            _step(
                "step_4",
                tool_slug="molp-pc-admet-prediction",
                status="failed",
            ),
        ],
    )
    source_plan["run_generation"] = 2
    source_plan["retry_source"] = {
        "plan_id": "plan_1",
        "run_generation": 1,
        "step_key": "step_3",
        "pinned_versions": {
            "binding_pocket@1": "ver-p1",
            "molecule_table@1": "ver-m1",
        },
    }

    async def fake_produced_versions(db, task_id):
        if task_id == "task-s3":
            return {"molecule_table@1": "ver-m2"}
        return {}

    async def fake_stage_plan(ctx, raw_plan, db):
        ctx.staged_plan = raw_plan
        return {"ok": True, "plan": raw_plan}

    monkeypatch.setattr(tools_mod, "produced_versions", fake_produced_versions)
    monkeypatch.setattr(tools_mod, "_validate_and_stage_plan", fake_stage_plan)

    state = {"plans": [source_plan], "active_plan_id": "plan_2"}
    async with db_env.factory() as db:
        from app.agent.context import build_tool_catalog

        catalog = await build_tool_catalog(db)
        ctx_step3 = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_state=state,
            session_status="failed",
            project_context={"tools": catalog, "proteins": []},
            user_message="重跑 step_3",
        )
        res_step3 = await tools_mod.execute_tool(
            ctx_step3, "propose_step_retry", {"plan_id": "plan_2", "step_key": "step_3"}
        )
        ctx_step4 = tools_mod.ToolContext(
            db=db,
            project_id="project-1",
            session_state=state,
            session_status="failed",
            project_context={"tools": catalog, "proteins": []},
            user_message="重跑 step_4",
        )
        res_step4 = await tools_mod.execute_tool(
            ctx_step4, "propose_step_retry", {"plan_id": "plan_2", "step_key": "step_4"}
        )

    assert res_step3.get("ok") is True
    assert ctx_step3.staged_plan["retry_source"]["pinned_versions"] == {
        "binding_pocket@1": "ver-p1",
        "molecule_table@1": "ver-m1",
    }
    assert res_step4.get("ok") is True
    assert ctx_step4.staged_plan["retry_source"]["pinned_versions"] == {
        "binding_pocket@1": "ver-p1",
        "molecule_table@1": "ver-m2",
    }


@pytest.mark.asyncio
async def test_get_task_logs_error_finds_runtime_behind_burst_platform_info(db_env, seed_base):
    from app.agent import tools as tools_mod

    base = datetime(2026, 12, 2, 11, 0, 0)
    logs = [
        {
            "id": "log-rt-boom",
            "timestamp": base,
            "level": "INFO",
            "message": "ZeroDivisionError: boom",
            "log_data": {"source": "runtime"},
        }
    ]
    for idx in range(1, 41):
        logs.append(
            {
                "id": f"log-plat-{idx:02d}",
                "timestamp": base + timedelta(seconds=idx),
                "level": "INFO",
                "message": f"platform status poll #{idx}",
                "log_data": {"source": "scheduler"},
            }
        )
    await _seed_task_with_logs(db_env, seed_base, logs)

    async with db_env.factory() as db:
        ctx = tools_mod.ToolContext(
            db=db, project_id="project-1", project_context={"tools": [], "proteins": []}
        )
        res = await tools_mod.execute_tool(
            ctx, "get_task_logs", {"task_id": "task-logs", "level": "ERROR", "tail_lines": 5}
        )

    assert "ZeroDivisionError: boom" in res["logs"]


@pytest.mark.asyncio
async def test_resolve_project_fallback_matches_task_input_sequence_and_skips_expired(
    db_env, seed_base
):
    from app.models.tasks import TaskInput

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    tool = seed_base.tools["boltz2-structure-prediction"]
    async with db_env.factory() as db:
        target = Target(
            id="target-seq",
            project_id="project-1",
            created_by="user-1",
            name="TargetSeq",
            target_type="PROTEIN",
        )
        protein = Protein(
            id="protein-seq",
            target_id="target-seq",
            name="UnrelatedName",
            sequence="MSEQMATCH",
            seq_length=9,
            source="MANUAL",
            current_version=1,
        )
        db.add_all([target, protein])
        db.add_all(
            [
                Task(
                    id="task-seq-match",
                    user_id="user-1",
                    project_id="project-1",
                    tool_id=tool["tool_id"],
                    tool_version_id=tool["version_id"],
                    name="struct-match",
                    status="SUCCESS",
                ),
                Task(
                    id="task-seq-other",
                    user_id="user-1",
                    project_id="project-1",
                    tool_id=tool["tool_id"],
                    tool_version_id=tool["version_id"],
                    name="struct-other",
                    status="SUCCESS",
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                TaskInput(task_id="task-seq-match", params={"sequence": "MSEQMATCH"}),
                TaskInput(task_id="task-seq-other", params={"sequence": "OTHER"}),
            ]
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-seq-match",
            version_id="ver-seq-match",
            standard_type="protein_structure",
            name="decoy-a.pdb",
            filename="decoy-a.pdb",
            source_task_id="task-seq-match",
            created_at=now - timedelta(minutes=10),
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-seq-other",
            version_id="ver-seq-other",
            standard_type="protein_structure",
            name="decoy-b.pdb",
            filename="decoy-b.pdb",
            source_task_id="task-seq-other",
            created_at=now - timedelta(minutes=5),
        )
        await _seed_artifact_version(
            db,
            artifact_id="art-seq-expired",
            version_id="ver-seq-expired",
            standard_type="protein_structure",
            name="expired.pdb",
            filename="expired.pdb",
            source_task_id="task-seq-match",
            expires_at=now - timedelta(minutes=1),
            created_at=now,
        )
        await db.commit()

    async with db_env.factory() as db:
        resolved = await engine_mod._resolve_project_fallback_versions(
            db,
            project_id="project-1",
            protein_id="protein-seq",
            needed_types={"protein_structure@1"},
        )

    assert resolved == {"protein_structure@1": "ver-seq-match"}


@pytest.mark.asyncio
async def test_advance_once_marks_step_failed_when_submit_step_raises(
    db_env, seed_base, monkeypatch
):
    plan = _plan(
        plan_id="plan_1",
        status="running",
        approved=True,
        steps=[_step("pocket", tool_slug="pocket2mol-pocket-prediction", status="pending")],
    )
    plan["run_generation"] = 1
    await _add_session(
        db_env,
        session_id="sess-submit-crash",
        status="running",
        state={"plans": [plan], "active_plan_id": "plan_1"},
    )

    async def broken_submit(*args, **kwargs):
        raise RuntimeError("unexpected fallback crash")

    monkeypatch.setattr(engine_mod, "submit_step", broken_submit)

    async with db_env.factory() as db:
        running = await engine_mod.advance_once(db, "sess-submit-crash")

    assert running is False
    row = await _read_session(db_env, "sess-submit-crash")
    saved_plan = row.state["plans"][0]
    saved_step = saved_plan["steps"][0]
    assert row.status == "failed"
    assert saved_plan["status"] == "failed"
    assert saved_step["status"] == "failed"
    assert "unexpected fallback crash" in saved_step["error"]


def test_mcp_config_parsing(monkeypatch):
    from app.agent import mcp as mcp_mod

    monkeypatch.setenv("AGENT_MCP_SERVERS", '[{"name":"rdkit","url":"http://x/mcp","enabled":true},{"name":"off","url":"http://y/mcp","enabled":false}]')
    assert mcp_mod.mcp_server_configs() == [{"name": "rdkit", "url": "http://x/mcp"}]

    monkeypatch.setenv("AGENT_MCP_SERVERS", "not-json")
    assert mcp_mod.mcp_server_configs() == []

    monkeypatch.setenv("AGENT_MCP_SERVERS", "")
    assert mcp_mod.mcp_server_configs() == []


def test_mcp_tool_name_split():
    from app.agent import mcp as mcp_mod

    assert mcp_mod.is_mcp_tool("mcp_rdkit__MolWt")
    assert not mcp_mod.is_mcp_tool("get_task_detail")
    assert mcp_mod.split_tool_name("mcp_rdkit__MolWt") == ("rdkit", "MolWt")
    assert mcp_mod.split_tool_name("mcp_broken") is None


@pytest.mark.asyncio
async def test_mcp_list_degrades_on_dead_server(monkeypatch):
    from app.agent import mcp as mcp_mod

    monkeypatch.setenv("AGENT_MCP_SERVERS", '[{"name":"rdkit","url":"http://127.0.0.1:1/mcp"}]')
    mcp_mod._cache.update({"schemas": None, "fetched_at": 0.0})
    schemas = await mcp_mod.list_tool_schemas()
    assert schemas == []  # server 掉线不抛异常，静默降级


@pytest.mark.asyncio
async def test_mcp_call_unknown_server_returns_error(monkeypatch):
    from app.agent import mcp as mcp_mod

    monkeypatch.setenv("AGENT_MCP_SERVERS", "")
    mcp_mod._cache.update({"schemas": [], "fetched_at": float("inf"), "urls": {}})
    result = await mcp_mod.call_tool("mcp_rdkit__MolWt", '{"smiles":"CCO"}')
    assert "error" in result
