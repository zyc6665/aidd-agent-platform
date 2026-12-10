"""Execution-hardening: blocked node termination and workflow run timeout."""

from __future__ import annotations

import logging
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: F401,E402  (register every table on Base.metadata)
import app.services.workflow_reconciliation as workflow_reconciliation_module  # noqa: E402
from app.common.time import utcnow  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.models.tasks import Task, TaskStatus  # noqa: E402
from app.models.tools import Tool, ToolStatus, ToolVersion  # noqa: E402
from app.models.users import User  # noqa: E402
from app.models.workflows import WorkflowRun  # noqa: E402
from app.services.workflow_cancellation import mark_workflow_run_canceled  # noqa: E402
from app.services.workflow_loop_scheduler import reconcile_loop_body  # noqa: E402
from app.services.workflow_reconciliation import (  # noqa: E402
    reconcile_waiting_workflow_runs,
)
from app.services.workflow_run_timeout import workflow_run_timeout_seconds  # noqa: E402
from app.services.workflow_run_retry import (  # noqa: E402
    prepare_workflow_node_retry,
)
from app.services.workflow_scheduler import start_ready_workflow_nodes  # noqa: E402
from app.services.workflow_skip import mark_unreachable_nodes_skipped  # noqa: E402


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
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
    async with session_factory() as session:
        yield session
    await engine.dispose()


async def _create_run(
    db: AsyncSession,
    *,
    node_states: dict,
    execution_order: list[str],
    status: str = "waiting_task",
    created_at=None,
    nodes: list[dict] | None = None,
) -> tuple[User, WorkflowRun]:
    owner = User(email="exec-hardening@example.com", password_hash="x")
    db.add(owner)
    await db.flush()
    run = WorkflowRun(
        owner_id=owner.id,
        workflow_definition_id="wf-exec-hardening",
        name="exec-hardening run",
        status=status,
        definition={
            "nodes": (
                nodes
                if nodes is not None
                else [{"id": nid} for nid in execution_order]
            ),
            "edges": [],
        },
        execution_order=execution_order,
        node_states=node_states,
    )
    if created_at is not None:
        run.created_at = created_at
    db.add(run)
    await db.commit()
    return owner, run


async def _noop_schedule(**kwargs):  # pragma: no cover - must never be called
    raise AssertionError("schedule_task_fn should not be called for terminal nodes")


@pytest.mark.asyncio
async def test_blocked_node_converges_run_to_failure(db_session: AsyncSession) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={
            "prepare": {"status": "blocked", "blocked_reason": "missing prepared PDB"},
            "done": {"status": "success"},
        },
        execution_order=["prepare", "done"],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 0
    assert run.status == "failure"
    assert run.finished_at is not None
    assert "prepare" in (run.error_message or "")


@pytest.mark.asyncio
async def test_run_without_blocked_converges_to_success(db_session: AsyncSession) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={
            "a": {"status": "success"},
            "b": {"status": "skipped"},
        },
        execution_order=["a", "b"],
    )

    await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert run.status == "success"
    assert run.error_message is None


@pytest.mark.asyncio
async def test_reconcile_marks_timed_out_run_as_failure(
    db_session: AsyncSession,
) -> None:
    # A graph with no tool nodes has zero critical-path budget, so the legacy
    # 12h floor applies; make the run 13h old.
    _, run = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(hours=13),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "failure"
    assert run.finished_at is not None
    assert "timed out" in (run.error_message or "")
    assert "43200" in (run.error_message or "")


def test_timeout_derives_parallel_critical_path_not_sum() -> None:
    """并行分支取 max：MD(72h) 与自由能(24h) 同时跑，关键路径是 72h 不是 96h。"""
    definition = {
        "nodes": [
            {"id": "prep", "kind": "tool", "tool_slug": "lvpocket-pocket-prediction"},
            {"id": "md", "kind": "tool", "tool_slug": "gromacs-md"},
            {"id": "free-energy", "kind": "tool", "tool_slug": "gmx-mmpbsa"},
        ],
        "edges": [
            {"source": "prep", "target": "md"},
            {"source": "prep", "target": "free-energy"},
        ],
    }

    timeout_seconds = workflow_run_timeout_seconds(definition)

    # (240min prep + 4320min MD) × 1.2；不是 (240+4320+1440) × 1.2。
    assert timeout_seconds == 328_320
    assert timeout_seconds >= 72 * 60 * 60


def test_timeout_keeps_legal_graph_budgets_unchanged() -> None:
    """返修验收：合法图的预算与返修前一致（loop/map 支持不能改变旧口径）。"""
    md = {"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}
    free_energy = {"id": "fe", "kind": "tool", "tool_slug": "gmx-mmpbsa"}
    prep = {"id": "prep", "kind": "tool", "tool_slug": "builtin-protein-preparation"}

    # 单 MD：4320min × 1.2 = 86.4h。
    assert workflow_run_timeout_seconds({"nodes": [md], "edges": []}) == 311_040
    # 并行：MD 与自由能同时跑，关键路径取 max，仍是 86.4h。
    assert (
        workflow_run_timeout_seconds({"nodes": [md, free_energy], "edges": []})
        == 311_040
    )
    # 完整预设：60min 前处理串在 MD 前，(60+4320)min × 1.2 = 87.6h。
    assert (
        workflow_run_timeout_seconds(
            {
                "nodes": [prep, md],
                "edges": [{"source": "prep", "target": "md"}],
            }
        )
        == 315_360
    )
    # 无工具节点：12h 下限。
    assert (
        workflow_run_timeout_seconds(
            {"nodes": [{"id": "input", "kind": "input"}], "edges": []}
        )
        == 43_200
    )


def test_timeout_falls_back_to_floor_for_invalid_definition() -> None:
    assert workflow_run_timeout_seconds({}) == 43_200
    assert workflow_run_timeout_seconds(None) == 43_200
    # 脏图（edges 不是列表）也必须内部兜底，不能把 ValidationException 抛给巡检。
    assert (
        workflow_run_timeout_seconds(
            {"nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}], "edges": None}
        )
        == 43_200
    )
    assert (
        workflow_run_timeout_seconds(
            {"nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}], "edges": "oops"}
        )
        == 43_200
    )


def test_timeout_rejects_structurally_invalid_graph_instead_of_underestimating() -> None:
    """结构性矛盾的图必须整体回退 12h，不能用剩余边算出貌似合理的 86.4h。

    这些输入过去会被 ``_dependency_ids`` 吞掉 ``ValidationException``，然后
    用剩余节点/边算出 ``4320min × 1.2 = 311,040s``（86.4h）——数值看似正常，
    但预算基于一个自相矛盾的图，不可信。
    """
    md_node = {"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}

    malformed_definitions = [
        # 1. 重复节点 ID
        {"nodes": [{"id": "a", "kind": "input"}, md_node], "edges": []},
        # 2. 边引用未知节点
        {"nodes": [md_node], "edges": [{"source": "a", "target": "ghost"}]},
        # 3. 语义输入引用未知节点
        {
            "nodes": [{**md_node, "semantic_inputs": {"ligand": "node:ghost"}}],
            "edges": [],
        },
        # 4. 节点列表混入非对象（workflow_nodes 会静默过滤，必须显式拦）
        {"nodes": [md_node, "oops"], "edges": []},
        # 5. 边列表混入非对象（workflow_edges 会静默过滤，必须显式拦，Q-31）
        {"nodes": [md_node], "edges": ["not an edge"]},
    ]

    for definition in malformed_definitions:
        assert workflow_run_timeout_seconds(definition) == 43_200, definition

    # 对照：同样只有一个合法 MD 节点时，预算应仍是 86.4h，证明上面的 12h
    # 不是因为节点预算算不出来，而是结构性校验整体回退。
    assert (
        workflow_run_timeout_seconds({"nodes": [md_node], "edges": []}) == 311_040
    )


def test_timeout_uses_explicit_edges_when_dependency_map_fails(monkeypatch) -> None:
    """依赖映射读取失败但显式边可用：仍按显式边推导，不降到 12h（Q-31）。"""
    definition = {
        "nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": [],
    }

    def failing_dependency_map(_definition):
        raise RuntimeError("dependency map unavailable")

    monkeypatch.setattr(
        "app.services.workflow_run_timeout.workflow_dependency_map",
        failing_dependency_map,
    )

    assert workflow_run_timeout_seconds(definition) == 311_040


def test_timeout_falls_back_when_dependency_map_fails_and_edges_unusable(
    monkeypatch,
) -> None:
    """依赖映射失败且显式边引用未知节点：显式边也不可用，整体退回 12h。"""
    definition = {
        "nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": [{"source": "a", "target": "ghost"}],
    }

    def failing_dependency_map(_definition):
        raise RuntimeError("dependency map unavailable")

    monkeypatch.setattr(
        "app.services.workflow_run_timeout.workflow_dependency_map",
        failing_dependency_map,
    )

    assert workflow_run_timeout_seconds(definition) == 43_200


def test_timeout_counts_loop_iterations_from_body_budget() -> None:
    """P1-1：loop 预算 = max_iterations × body 关键路径，不能恒为 0 退回 12h。

    gromacs-md 单轮 4320min（72h），2 轮迭代的预算必须 ≥ 2×72h×1.2；
    修复前 loop 节点按非工具节点处理权重为 0，整条链退化为 43,200。
    """
    definition = {
        "nodes": [
            {
                "id": "loop",
                "kind": "loop",
                "max_iterations": 2,
                "body": [{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
            }
        ],
        "edges": [],
    }

    timeout_seconds = workflow_run_timeout_seconds(definition)

    assert timeout_seconds == 622_080
    assert timeout_seconds >= int(2 * 72 * 60 * 60 * 1.2)
    assert timeout_seconds != 43_200

    # P1-1 返修：默认场景（DEFAULT_LOOP_ITERATIONS=10）之外，5 轮 72h MD 的
    # 合法 loop 也不能被上限截断——5×259,200×1.2 = 1,555,200s（18 天），
    # 旧的 2×TASK_TIMEOUT_MAX_SECONDS（14 天）上限会把它压到 1,209,600s。
    loop_5 = {
        "nodes": [
            {
                "id": "loop",
                "kind": "loop",
                "max_iterations": 5,
                "body": [{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
            }
        ],
        "edges": [],
    }
    assert workflow_run_timeout_seconds(loop_5) == 1_555_200

    # 默认场景本身（未写 max_iterations = DEFAULT_LOOP_ITERATIONS = 10 轮）
    # 是 30 天，必须完整保留：10×72h×1.2 = 3,110,400s。
    loop_default = {
        "nodes": [
            {
                "id": "loop",
                "kind": "loop",
                "body": [{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
            }
        ],
        "edges": [],
    }
    assert workflow_run_timeout_seconds(loop_default) == 3_110_400


def test_timeout_counts_map_node_explicitly() -> None:
    """P1-1：map 节点按自己的工具显式计入预算，不依赖 kind='tool' 的偶然判定。

    map 子任务分批创建、活动锚点随每批前移，单件时限就是该节点对预算的贡献。
    """
    definition = {
        "nodes": [
            {
                "id": "dock",
                "kind": "map",
                "tool_slug": "gromacs-md",
                "over": "workflow_input:ligands",
                "max_parallelism": 4,
            }
        ],
        "edges": [],
    }

    # 单件 4320min × 1.2 = 311,040s；不能因为是 map 节点就退回 12h。
    assert workflow_run_timeout_seconds(definition) == 311_040


def test_timeout_counts_map_batches_from_runtime_item_count() -> None:
    """P1-1：map 总预算 = ceil(N / max_parallelism) × 单件预算，与并发口径一致。

    100 件、并发 4 → 25 批 × 72h × 1.2 = 7,776,000s（90 天）。旧的「单件
    86.4h」口径会让巡检在第一批附近就把 run 判死。
    """
    definition = {
        "nodes": [
            {
                "id": "dock",
                "kind": "map",
                "tool_slug": "gromacs-md",
                "over": "workflow_input:ligands",
                "max_parallelism": 4,
            }
        ],
        "edges": [],
    }

    assert (
        workflow_run_timeout_seconds(definition, map_item_counts={"dock": 100})
        == 7_776_000
    )
    # 空集合不占预算：关键路径为 0，只剩 12h 下限。
    assert (
        workflow_run_timeout_seconds(definition, map_item_counts={"dock": 0})
        == 43_200
    )
    # N 未知（node: 上游尚未产出）时先按 1 批估算，不能按 0 或 100 猜。
    assert workflow_run_timeout_seconds(definition) == 311_040


def test_map_item_counts_for_run_reads_progress_and_inputs() -> None:
    """map 件数 N 来自 run 已持久化的状态：map_total/map_items 优先，其次入参长度。"""
    from app.services.workflow_reconciliation import _map_item_counts_for_run

    run = SimpleNamespace(
        definition={
            "nodes": [
                {"id": "started", "kind": "map", "over": "workflow_input:ligands"},
                {"id": "pending", "kind": "map", "over": "workflow_input:structures"},
                {"id": "upstream", "kind": "map", "over": "node:prep:ligands"},
                {"id": "plain", "kind": "tool", "tool_slug": "gromacs-md"},
            ],
            "edges": [],
        },
        node_states={"started": {"map_items": [1, 2, 3]}},
        input_files={"structures": {"a": 1, "b": 2}},
    )

    # started 已跑过一批（map_items 落库）；pending 还没开始但入参可从
    # input_files 直接数；upstream 的上游尚未产出 → 不返回（按 1 批估算）。
    assert _map_item_counts_for_run(run) == {"started": 3, "pending": 2}


@pytest.mark.asyncio
async def test_tool_timeout_index_validates_size_before_querying_db() -> None:
    """P2-1：图规模超限时必须在查库前返回，不能持锁做巨型 IN 查询。"""
    from app.services.workflow_reconciliation import _tool_timeout_minutes_index

    class TrackingDB:
        def __init__(self) -> None:
            self.queried = False

        async def execute(self, *args, **kwargs):
            self.queried = True
            raise AssertionError("oversized definition must not hit the database")

    oversized_body = {
        "nodes": [
            {
                "id": "loop",
                "kind": "loop",
                "max_iterations": 5,
                "body": [
                    {"id": f"child{i}", "kind": "tool", "tool_slug": f"slug-{i}"}
                    for i in range(512)
                ],
            }
        ],
        "edges": [],
    }

    db = TrackingDB()
    assert await _tool_timeout_minutes_index(db, oversized_body) == {}
    # 修复前会先收集 513 个 slug 再查库；这里显式守住「先校验后查询」。
    assert db.queried is False


def test_timeout_counts_both_condition_branches_in_critical_path() -> None:
    """P3：condition 的 true/false 两条分支边都要并入依赖图。

    ``workflow_dependency_map`` 为调度刻意忽略 branch 边；若超时推导也忽略，
    分支节点会变成根节点，串行在 condition 前的 60min 上游就丢了：
    预算会从 315,360 掉到 311,040。
    """
    definition = {
        "nodes": [
            {"id": "prep", "kind": "tool", "tool_slug": "builtin-protein-preparation"},
            {
                "id": "cond",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
            {"id": "md", "kind": "tool", "tool_slug": "gromacs-md"},
            {"id": "fe", "kind": "tool", "tool_slug": "gmx-mmpbsa"},
        ],
        "edges": [
            {"source": "prep", "target": "cond"},
            {"source": "cond", "target": "md", "branch": "true"},
            {"source": "cond", "target": "fe", "branch": "false"},
        ],
    }

    assert workflow_run_timeout_seconds(definition) == 315_360


def test_timeout_detects_cycle_and_falls_back_to_floor() -> None:
    """P3：成环时拓扑排序覆盖不全，必须退回 12h 并给出 cycle 原因。"""
    from app.services.workflow_run_timeout import workflow_run_timeout_decision

    definition = {
        "nodes": [
            {"id": "a", "kind": "tool", "tool_slug": "gromacs-md"},
            {"id": "b", "kind": "tool", "tool_slug": "gromacs-md"},
        ],
        "edges": [
            {"source": "a", "target": "b"},
            {"source": "b", "target": "a"},
        ],
    }

    timeout_seconds, reason = workflow_run_timeout_decision(definition)

    assert timeout_seconds == 43_200
    assert reason is not None
    assert "cycle" in reason


def test_timeout_caps_pathological_graph_size_and_derived_value() -> None:
    """P2-2：持锁推导必须有界——图规模超限回退 12h，推导值按平台上限封顶。"""
    too_many_nodes = {
        "nodes": [{"id": f"n{i}", "kind": "input"} for i in range(513)],
        "edges": [],
    }
    assert workflow_run_timeout_seconds(too_many_nodes) == 43_200

    too_many_edges = {
        "nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": [{"source": "a", "target": "a"}] * 2049,
    }
    assert workflow_run_timeout_seconds(too_many_edges) == 43_200

    # 展开 loop body 后计数：1 个 loop + 512 个 body 子节点 = 513 > 512，
    # 只数顶层节点会被这种图绕过（P2-1）。
    oversized_body = {
        "nodes": [
            {
                "id": "loop",
                "kind": "loop",
                "max_iterations": 5,
                "body": [
                    {"id": f"child{i}", "kind": "tool", "tool_slug": "gromacs-md"}
                    for i in range(512)
                ],
            }
        ],
        "edges": [],
    }
    assert workflow_run_timeout_seconds(oversized_body) == 43_200

    # 5 个 MD 串行：5×4320min×1.2 = 1,555,200s，是合法长任务，不能被
    # 旧的 2×TASK_TIMEOUT_MAX_SECONDS（14 天）上限截断。
    serial_md = {
        "nodes": [
            {"id": name, "kind": "tool", "tool_slug": "gromacs-md"}
            for name in ("a", "b", "c", "d", "e")
        ],
        "edges": [
            {"source": "a", "target": "b"},
            {"source": "b", "target": "c"},
            {"source": "c", "target": "d"},
            {"source": "d", "target": "e"},
        ],
    }
    assert workflow_run_timeout_seconds(serial_md) == 1_555_200

    # loop 100 轮 × 72h × 1.2 = 31,104,000s（360 天），仍在 validation 允许
    # 的单个合法 loop 节点范围内，不能被截断。
    loop_100 = {
        "nodes": [
            {
                "id": "loop",
                "kind": "loop",
                "max_iterations": 100,
                "body": [{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
            }
        ],
        "edges": [],
    }
    assert workflow_run_timeout_seconds(loop_100) == 31_104_000

    # 上限本身仍然存在：512 个 7 天节点串行 = 512×604,800×1.2 ≈ 3.7 亿秒，
    # 必须封顶到 TASK_TIMEOUT_MAX_SECONDS × MAX_LOOP_ITERATIONS × 1.2 × 2
    # = 145,152,000s，避免持锁期间推出「数百年」预算。
    serial_512 = {
        "nodes": [
            {"id": f"n{i}", "kind": "tool", "tool_slug": "gromacs-md"}
            for i in range(512)
        ],
        "edges": [
            {"source": f"n{i}", "target": f"n{i + 1}"} for i in range(511)
        ],
    }
    assert workflow_run_timeout_seconds(serial_512) == 145_152_000


def test_timeout_prefers_real_tool_timeout_for_custom_slug() -> None:
    """P2-3：未登记 slug 不能按默认 60min 估，调用方传入真实时限后应按它推导。"""
    definition = {
        "nodes": [{"id": "custom", "kind": "tool", "tool_slug": "custom-long-md"}],
        "edges": [],
    }

    # 平台工具表未登记：默认 60min × 1.2 仍低于 12h 下限。
    assert workflow_run_timeout_seconds(definition) == 43_200

    # 数据库里的真实 resource_profile.timeout_minutes = 1440（24h）：
    # 1440min × 1.2 = 103,680s，不应再被 12h 误杀。
    assert (
        workflow_run_timeout_seconds(
            definition, tool_timeout_minutes={"custom-long-md": 1440}
        )
        == 103_680
    )


def test_timeout_reports_inner_exception_when_explicit_edges_unusable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3：降级路径的日志要带上内层异常（显式边为何不可用），不能只报外层。"""
    from app.services.workflow_run_timeout import workflow_run_timeout_decision

    definition = {
        "nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": [{"source": "a", "target": "ghost"}],
    }

    def failing_dependency_map(_definition):
        raise RuntimeError("dependency map unavailable")

    monkeypatch.setattr(
        "app.services.workflow_run_timeout.workflow_dependency_map",
        failing_dependency_map,
    )

    timeout_seconds, reason = workflow_run_timeout_decision(definition)

    assert timeout_seconds == 43_200
    assert reason is not None
    assert "dependency map failed" in reason
    assert "explicit edges unavailable" in reason
    assert "unknown node" in reason


@pytest.mark.asyncio
async def test_reconcile_keeps_long_running_md_run_alive(db_session: AsyncSession) -> None:
    """含 gromacs-md 的 run 在 13 小时时不得被判失败（Q-07 核心回归）。"""
    _, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=13),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "waiting_task"
    assert run.error_message is None


async def _create_child_task_for_run(
    db_session: AsyncSession,
    owner: User,
    run: WorkflowRun,
    *,
    status: str = TaskStatus.RUNNING.value,
    created_at=None,
    celery_task_id: str | None = None,
) -> Task:
    tool = Tool(
        owner_id=owner.id,
        name="MD Tool",
        slug="gromacs-md",
        status=ToolStatus.PUBLISHED.value,
        is_public=True,
    )
    db_session.add(tool)
    await db_session.flush()
    # 与 platform_tool_seeding 的 gromacs-md 口径一致（4320min）。缺了
    # resource_profile 会退回 Tool.timeout_sec 的默认 600s（10min），把
    # loop/map 预算整体压回 12h，让超时用例失去意义。
    version = ToolVersion(
        tool_id=tool.id,
        version="1.0.0",
        config={
            "type": "k8s_job",
            "resource_profile": {"timeout_minutes": 4320},
        },
    )
    db_session.add(version)
    await db_session.flush()
    # 超时推导读的是 current_version.config；不设置会退回 Tool.timeout_sec
    # 的默认 600s（10min），同样把预算压回 12h。
    tool.current_version_id = version.id
    await db_session.flush()
    task = Task(
        user_id=owner.id,
        tool_id=tool.id,
        tool_version_id=version.id,
        name="md-node-task",
        status=status,
        workflow_run_id=str(run.id),
        workflow_node_id="md",
        workflow_node_attempt=1,
        started_at=(
            utcnow() - timedelta(hours=1)
            if status == TaskStatus.RUNNING.value
            else None
        ),
        extra_data={"celery_task_id": celery_task_id} if celery_task_id else {},
    )
    if created_at is not None:
        task.created_at = created_at
    db_session.add(task)
    await db_session.commit()
    return task


@pytest.mark.asyncio
async def test_timed_out_running_child_is_terminated_without_releasing_lease(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2：RUNNING 子任务要 terminate 执行体，且不得提前归还租约。

    只改数据库状态不会停掉 worker：GPU 作业继续跑、配额却已归还 → 后续调度
    超卖。正确语义与 ``cancellation.py`` 一致：RUNNING 用
    ``revoke_task(terminate=True, signal="SIGTERM")``，只有非 running 才 release。
    """
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=100),
    )
    task = await _create_child_task_for_run(
        db_session,
        owner,
        run,
        created_at=utcnow() - timedelta(hours=100),
        celery_task_id="celery-running-1",
    )
    task_id = str(task.id)

    released: list[tuple[str, str]] = []
    revoked: list[tuple[str, bool]] = []

    async def record_release(task, *, reason, **kwargs):
        released.append((str(task.id), reason))
        return True

    def record_revoke(cls, celery_task_id, terminate=False, signal="SIGTERM"):
        revoked.append((celery_task_id, terminate))
        return True

    from app.tasks.queue_manager import TaskQueueManager

    monkeypatch.setattr(
        workflow_reconciliation_module,
        "use_direct_task_execution",
        lambda: False,
    )
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "release_task_resource_reservation",
        record_release,
    )
    monkeypatch.setattr(
        TaskQueueManager,
        "revoke_task",
        classmethod(record_revoke),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )
    await db_session.commit()

    assert processed == 1
    assert run.status == "failure"
    db_session.expire_all()
    row = (await db_session.execute(select(Task).where(Task.id == task_id))).scalar_one()
    assert row.status == TaskStatus.TIMEOUT.value
    assert "Workflow run timed out" in (row.error_message or "")
    assert revoked == [("celery-running-1", True)]
    # 关键断言：RUNNING 不归还租约（worker 退出时由执行器释放）。
    assert released == []


@pytest.mark.asyncio
async def test_timed_out_running_child_uses_direct_runner_without_release(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3：direct 执行模式没有 broker 消息，取消要交给 direct runner，同样不 release。"""
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=100),
    )
    task = await _create_child_task_for_run(
        db_session,
        owner,
        run,
        created_at=utcnow() - timedelta(hours=100),
    )
    task_id = str(task.id)

    released: list[str] = []
    canceled: list[str] = []

    async def record_release(task, *, reason, **kwargs):
        released.append(str(task.id))
        return True

    class RecordingRunner:
        def cancel_task(self, task_id: str) -> bool:
            canceled.append(task_id)
            return True

    monkeypatch.setattr(
        workflow_reconciliation_module,
        "use_direct_task_execution",
        lambda: True,
    )
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "direct_task_runner",
        RecordingRunner(),
    )
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "release_task_resource_reservation",
        record_release,
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )
    await db_session.commit()

    assert processed == 1
    assert run.status == "failure"
    assert canceled == [task_id]
    assert released == []


@pytest.mark.asyncio
async def test_reconcile_retried_run_uses_latest_child_activity(
    db_session: AsyncSession,
) -> None:
    """节点重试会保留 run.created_at：锚点必须跟着新子任务前移，不能立刻判死。

    回归 ``workflow_run_retry.prepare_workflow_node_retry`` 的行为：它把 run
    重置回 pending、清 finished_at，但不改 created_at。这里模拟「100 小时前
    创建、1 小时前重试」的 run——若仍按 created_at 计时会被直接判超时。
    """
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=100),
    )
    await _create_child_task_for_run(
        db_session,
        owner,
        run,
        created_at=utcnow() - timedelta(hours=1),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "waiting_task"
    assert run.error_message is None


@pytest.mark.asyncio
async def test_timed_out_run_marks_queued_child_task_timeout(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排队中的子任务也要落 TIMEOUT 并撤销 broker 消息，不能留给 worker 取走。"""
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "queued"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=100),
    )
    task = await _create_child_task_for_run(
        db_session,
        owner,
        run,
        status=TaskStatus.QUEUED.value,
        created_at=utcnow() - timedelta(hours=100),
        celery_task_id="celery-queued-1",
    )
    task_id = str(task.id)

    released: list[tuple[str, str]] = []
    revoked: list[tuple[str, bool]] = []

    async def record_release(task, *, reason, **kwargs):
        released.append((str(task.id), reason))
        return True

    def record_revoke(cls, celery_task_id, terminate=False, signal="SIGTERM"):
        revoked.append((celery_task_id, terminate))
        return True

    from app.tasks.queue_manager import TaskQueueManager

    monkeypatch.setattr(
        workflow_reconciliation_module,
        "use_direct_task_execution",
        lambda: False,
    )
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "release_task_resource_reservation",
        record_release,
    )
    monkeypatch.setattr(
        TaskQueueManager,
        "revoke_task",
        classmethod(record_revoke),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )
    await db_session.commit()

    assert processed == 1
    assert run.status == "failure"
    db_session.expire_all()
    row = (await db_session.execute(select(Task).where(Task.id == task_id))).scalar_one()
    assert row.status == TaskStatus.TIMEOUT.value
    # QUEUED：撤销消息但不 terminate；租约可以立即归还。
    assert revoked == [("celery-queued-1", False)]
    assert released == [(task_id, "workflow_run_timeout")]


@pytest.mark.asyncio
async def test_timed_out_child_cancels_remote_k8s_job(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2：k8s_job 子任务超时必须经执行网关取消远端 Job。

    SIGTERM / direct runner 只作用于 worker 进程，GPU 作业在集群的 Job 里；
    不调执行网关，Pod 会继续烧卡直到自己结束。这里断言取消走的是
    ``get_execution_service().cancel("k8s_job", external_id)``。
    """
    from app.execution.service import ExecutionService

    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=100),
    )
    task = await _create_child_task_for_run(
        db_session,
        owner,
        run,
        created_at=utcnow() - timedelta(hours=100),
        celery_task_id="celery-k8s-1",
    )
    task.extra_data = {**(task.extra_data or {}), "external_id": "job-42"}
    await db_session.commit()

    calls: list[tuple] = []

    class Adapter:
        async def cancel(self, execution_id):
            calls.append(("cancel", execution_id))

    monkeypatch.setattr(
        "app.execution.runtime.get_execution_service",
        lambda: ExecutionService({"k8s_job": Adapter()}),
    )
    # 不触碰 broker / 真实 direct runner：本用例只关心远端取消。
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "use_direct_task_execution",
        lambda: True,
    )
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "direct_task_runner",
        SimpleNamespace(cancel_task=lambda task_id: True),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "failure"
    assert calls == [("cancel", "job-42")]


@pytest.mark.asyncio
async def test_timed_out_child_records_remote_cancel_pending_on_failure(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2：远端取消失败不能阻断父 run 收口，但必须在子任务上留痕。"""
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=100),
    )
    task = await _create_child_task_for_run(
        db_session,
        owner,
        run,
        created_at=utcnow() - timedelta(hours=100),
        celery_task_id="celery-k8s-2",
    )
    task_id = str(task.id)

    async def failing_remote_cancel(db, *, task):
        raise RuntimeError("execution gateway down")

    monkeypatch.setattr(
        workflow_reconciliation_module,
        "_cancel_remote_tool_if_needed",
        failing_remote_cancel,
    )
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "use_direct_task_execution",
        lambda: True,
    )
    monkeypatch.setattr(
        workflow_reconciliation_module,
        "direct_task_runner",
        SimpleNamespace(cancel_task=lambda task_id: True),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )
    await db_session.commit()

    assert processed == 1
    assert run.status == "failure"
    db_session.expire_all()
    row = (await db_session.execute(select(Task).where(Task.id == task_id))).scalar_one()
    assert row.status == TaskStatus.TIMEOUT.value
    extra = row.extra_data or {}
    assert extra["remote_cancel_pending"] is True
    assert "execution gateway down" in extra["remote_cancel_error"]


@pytest.mark.asyncio
async def test_reconcile_continues_when_child_activity_query_raises(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1：子任务活动时间查询抛错不能让整批巡检中断。"""
    _, broken = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=2),
    )
    _, healthy = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=1),
    )
    broken_id = str(broken.id)
    healthy_id = str(healthy.id)

    async def failing_latest_child(db, *, run_id):
        if run_id == broken_id:
            raise RuntimeError("child activity query failed")
        return None

    monkeypatch.setattr(
        workflow_reconciliation_module,
        "_latest_child_task_created_at",
        failing_latest_child,
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 2
    statuses = dict(
        (
            await db_session.execute(
                select(WorkflowRun.id, WorkflowRun.status).where(
                    WorkflowRun.id.in_((broken_id, healthy_id))
                )
            )
        ).all()
    )
    assert statuses[broken_id] == "waiting_task"
    assert statuses[healthy_id] == "waiting_task"


@pytest.mark.asyncio
async def test_reconcile_keeps_multi_batch_map_run_alive(
    db_session: AsyncSession,
) -> None:
    """P1-1：map 的墙钟硬上限按「批次数 × 单件预算」算，不能按单件 × 2 误杀。

    100 件 / 并发 4 = 25 批 × 72h × 1.2 ≈ 90 天总预算；修复前 effective_timeout
    只有单件的 86.4h，硬上限 172.8h（7.2 天），这个 200h 的 run 会被判死。
    活动锚点由 1 小时前的子任务维持，按「距上次活动」不会超时。
    """
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running", "map_total": 100}},
        execution_order=["md"],
        nodes=[
            {
                "id": "md",
                "kind": "map",
                "tool_slug": "gromacs-md",
                "over": "workflow_input:ligands",
                "max_parallelism": 4,
            }
        ],
        created_at=utcnow() - timedelta(hours=200),
    )
    await _create_child_task_for_run(
        db_session,
        owner,
        run,
        status=TaskStatus.SUCCESS.value,
        created_at=utcnow() - timedelta(hours=1),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "waiting_task"
    assert run.error_message is None


@pytest.mark.asyncio
async def test_reconcile_keeps_five_round_loop_run_alive(
    db_session: AsyncSession,
) -> None:
    """P1-1：loop 预算按迭代次数计入后，5×72h 的 loop 不能被 14 天上限误杀。

    5 轮 × 72h × 1.2 = 1,555,200s（18 天）总预算，硬上限 36 天；修复前推导值
    被 2×TASK_TIMEOUT_MAX_SECONDS（14 天）截断，硬上限 28 天，这个 30 天的
    run 会被判死。
    """
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "running"}},
        execution_order=["md"],
        nodes=[
            {
                "id": "md",
                "kind": "loop",
                "max_iterations": 5,
                "body": [
                    {"id": "md-body", "kind": "tool", "tool_slug": "gromacs-md"}
                ],
            }
        ],
        created_at=utcnow() - timedelta(days=30),
    )
    await _create_child_task_for_run(
        db_session,
        owner,
        run,
        status=TaskStatus.SUCCESS.value,
        created_at=utcnow() - timedelta(hours=1),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "waiting_task"
    assert run.error_message is None


@pytest.mark.asyncio
async def test_reconcile_expires_single_node_run_past_hard_cap(
    db_session: AsyncSession,
) -> None:
    """P3-1：总墙钟硬上限本身仍要生效，不能因为放宽 loop/map 就失效。

    单 MD 预算 86.4h，硬上限 172.8h；锚点被 1 小时前的子任务维持，但 run
    已活 200h，超过硬上限必须收口。
    """
    owner, run = await _create_run(
        db_session,
        node_states={"md": {"status": "waiting_task"}},
        execution_order=["md"],
        nodes=[{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(hours=200),
    )
    await _create_child_task_for_run(
        db_session,
        owner,
        run,
        status=TaskStatus.SUCCESS.value,
        created_at=utcnow() - timedelta(hours=1),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "failure"
    assert "hard cap" in (run.error_message or "")


@pytest.mark.asyncio
async def test_reconcile_uses_db_timeout_for_unregistered_custom_tool(
    db_session: AsyncSession,
) -> None:
    """P2-3：自定义工具按库里真实的 resource_profile.timeout_minutes 推导预算。

    修复前未登记 slug 按默认 60min 估 → 13h 的 run 被 12h floor 误杀。
    """
    owner, run = await _create_run(
        db_session,
        node_states={"custom": {"status": "running"}},
        execution_order=["custom"],
        nodes=[{"id": "custom", "kind": "tool", "tool_slug": "custom-long-md"}],
        created_at=utcnow() - timedelta(hours=13),
    )
    tool = Tool(
        owner_id=owner.id,
        name="Custom Long Tool",
        slug="custom-long-md",
        status=ToolStatus.PUBLISHED.value,
        is_public=True,
    )
    db_session.add(tool)
    await db_session.flush()
    version = ToolVersion(
        tool_id=tool.id,
        version="1.0.0",
        config={
            "type": "k8s_job",
            "resource_profile": {"timeout_minutes": 1440},
        },
    )
    db_session.add(version)
    await db_session.flush()
    tool.current_version_id = version.id
    await db_session.commit()

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "waiting_task"
    assert run.error_message is None


@pytest.mark.asyncio
async def test_reconcile_leaves_fresh_run_untouched(db_session: AsyncSession) -> None:
    _, run = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(hours=1),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "waiting_task"
    assert run.error_message is None
    assert run.finished_at is None


@pytest.mark.asyncio
async def test_invalid_node_fails_without_aborting_other_nodes(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={"broken": {"status": "pending"}, "branch": {"status": "pending"}},
        execution_order=["broken", "branch"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {
                "id": "branch",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
        ],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 1
    assert run.node_states["broken"]["status"] == "failure"
    assert "not configured" in run.node_states["broken"]["error_message"]
    assert run.node_states["broken"]["finished_at"] is not None
    assert run.node_states["branch"]["status"] == "success"
    assert run.status == "waiting_task"
    # Another branch is still making progress; the run may not be closed while
    # that work is in flight.
    assert run.finished_at is None


@pytest.mark.asyncio
async def test_failed_branch_does_not_close_run_with_task_in_flight(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={
            "broken": {"status": "pending"},
            "slow": {"status": "waiting_task", "task_id": "task-1"},
        },
        execution_order=["broken", "slow"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {"id": "slow", "kind": "tool", "tool_slug": "slow-tool"},
        ],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    # The broken branch fails, but the sibling task is still running: closing
    # the run now would strand that task's result.
    assert scheduled == 0
    assert run.node_states["broken"]["status"] == "failure"
    assert run.node_states["slow"]["status"] == "waiting_task"
    assert run.status == "waiting_task"
    assert run.finished_at is None
    assert run.error_message is None


@pytest.mark.asyncio
async def test_active_pass_clears_stale_terminal_error(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        status="failure",
        node_states={
            "broken": {"status": "failure", "error_message": "boom"},
            "branch": {"status": "pending"},
        },
        execution_order=["broken", "branch"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {
                "id": "branch",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
        ],
    )
    run.error_message = "boom"
    run.finished_at = utcnow()
    await db_session.commit()

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    # A later branch made progress, so the run is active again; the previous
    # terminal error must not survive next to a cleared ``finished_at``.
    assert scheduled == 1
    assert run.node_states["branch"]["status"] == "success"
    assert run.status == "waiting_task"
    assert run.finished_at is None
    assert run.error_message is None


@pytest.mark.asyncio
async def test_retry_schedules_downstream_and_keeps_inactive_branch_skipped(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        status="failure",
        node_states={
            "prepare": {"status": "failure", "error_message": "prepare failed"},
            "branch": {"status": "success", "active_branch": "false"},
            "followup": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
            "optional": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
        },
        execution_order=["prepare", "branch", "followup", "optional"],
        nodes=[
            {"id": "prepare", "kind": "tool", "tool_slug": "missing-tool"},
            {
                "id": "branch",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
            {
                "id": "followup",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
            {"id": "optional", "kind": "tool", "tool_slug": "optional-tool"},
        ],
    )
    run.definition = {
        **run.definition,
        "edges": [
            {"source": "prepare", "target": "followup"},
            {"source": "prepare", "target": "optional"},
            {"source": "branch", "target": "optional", "branch": "true"},
        ],
    }
    await db_session.commit()

    prepare_workflow_node_retry(run, node_id="prepare")
    # The retry itself restores the ordinary downstream, but a node behind the
    # inactive branch must stay skipped instead of becoming unschedulable
    # ``pending``.
    assert run.node_states["followup"]["status"] == "pending"
    assert run.node_states["optional"]["status"] == "skipped"
    assert run.node_states["optional"]["skip_reason"] == "Branch 'true' not active"

    # Simulate the retried task finishing successfully, then sync the run.
    run.node_states = {
        **run.node_states,
        "prepare": {**run.node_states["prepare"], "status": "success"},
    }
    await db_session.commit()

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )
    assert scheduled == 1
    assert run.node_states["followup"]["status"] == "success"
    assert run.node_states["optional"]["status"] == "skipped"

    await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )
    # Without keeping the inactive-branch node skipped, the run would wait
    # forever for a ``pending`` node that scheduling can never accept.
    assert run.status == "success"
    assert run.finished_at is not None


@pytest.mark.asyncio
async def test_invalid_node_converges_run_to_failure(db_session: AsyncSession) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={"broken": {"status": "pending"}},
        execution_order=["broken"],
        nodes=[{"id": "broken", "kind": "tool", "tool_slug": "missing-tool"}],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 0
    assert run.status == "failure"
    assert run.finished_at is not None
    assert "not configured" in (run.error_message or "")


@pytest.mark.asyncio
async def test_failed_node_skips_downstream_and_converges_run(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={"broken": {"status": "pending"}, "after": {"status": "pending"}},
        execution_order=["broken", "after"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {"id": "after", "kind": "tool", "tool_slug": "never-runs"},
        ],
    )
    run.definition = {
        **run.definition,
        "edges": [{"source": "broken", "target": "after"}],
    }

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 0
    assert run.node_states["broken"]["status"] == "failure"
    # A node whose only upstream failed can never run; it must be recorded as
    # skipped so the run can converge instead of waiting for the 12h timeout.
    assert run.node_states["after"]["status"] == "skipped"
    assert "broken" in run.node_states["after"]["skip_reason"]
    assert run.status == "failure"
    assert run.finished_at is not None


@pytest.mark.asyncio
async def test_reconcile_continues_after_one_run_raises(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, broken = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=2),
    )
    _, healthy = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=1),
    )
    broken_id = str(broken.id)
    healthy_id = str(healthy.id)
    visited: list[str] = []

    async def fake_sync(db, *, current_user, run_id, schedule_task_fn):
        visited.append(str(run_id))
        if str(run_id) == broken_id:
            # Mimic a downstream failure that rolled the session back before
            # raising: the run object is expired and reading attributes would
            # raise MissingGreenlet in the async session.
            await db.rollback()
            raise RuntimeError("invalid node contract")

    monkeypatch.setattr(workflow_reconciliation_module, "sync_workflow_run", fake_sync)

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 2
    assert visited == [broken_id, healthy_id]


@pytest.mark.asyncio
async def test_reconcile_survives_dirty_definition_before_healthy_run(
    db_session: AsyncSession,
) -> None:
    """一行脏图（edges: null）不能让整批巡检失败，后面的健康 run 仍要处理。"""
    _, dirty = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        nodes=[{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(minutes=2),
    )
    # 历史/手工数据里的畸形 definition：预算推导必须内部兜底。
    dirty.definition = {
        "nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": None,
    }
    _, healthy = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=1),
    )
    dirty_id = str(dirty.id)
    healthy_id = str(healthy.id)
    await db_session.commit()

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 2
    statuses = dict(
        (
            await db_session.execute(
                select(WorkflowRun.id, WorkflowRun.status).where(
                    WorkflowRun.id.in_((dirty_id, healthy_id))
                )
            )
        ).all()
    )
    assert statuses[dirty_id] == "waiting_task"
    assert statuses[healthy_id] == "waiting_task"


@pytest.mark.asyncio
async def test_reconcile_survives_non_object_edges_before_healthy_run(
    db_session: AsyncSession,
) -> None:
    """非对象边触发 12h 兜底，后续健康 run 仍要处理且不能变终态（Q-31）。"""
    _, dirty = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        nodes=[{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(minutes=2),
    )
    # workflow_edges 会静默过滤的非对象边；预算推导必须内部兜底为 12h。
    dirty.definition = {
        "nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": ["not an edge"],
    }
    _, healthy = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=1),
    )
    dirty_id = str(dirty.id)
    healthy_id = str(healthy.id)
    await db_session.commit()

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 2
    statuses = dict(
        (
            await db_session.execute(
                select(WorkflowRun.id, WorkflowRun.status).where(
                    WorkflowRun.id.in_((dirty_id, healthy_id))
                )
            )
        ).all()
    )
    assert statuses[dirty_id] == "waiting_task"
    assert statuses[healthy_id] == "waiting_task"


@pytest.mark.asyncio
async def test_reconcile_warns_once_on_structural_timeout_fallback(
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """畸形 definition 触发 12h 兜底时必须留下可定位的 warning（Q-07d）。

    warning 内容要含 run_id 与校验原因；同一 run 的同一原因只告警一次，
    之后每轮巡检降级为 debug，避免刷屏。
    """
    _, dirty = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        nodes=[{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(minutes=2),
    )
    dirty.definition = {
        "nodes": [{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": None,
    }
    dirty_id = str(dirty.id)
    await db_session.commit()

    reconciler_logger = workflow_reconciliation_module.logger.name
    with caplog.at_level(logging.DEBUG, logger=reconciler_logger):
        processed = await reconcile_waiting_workflow_runs(
            db_session,
            batch_size=10,
            schedule_task_fn=_noop_schedule,
        )

    assert processed == 1
    fallback_warnings = [
        record
        for record in caplog.records
        if record.name == reconciler_logger
        and record.levelno == logging.WARNING
        and "timeout derivation fell back" in record.getMessage()
    ]
    assert len(fallback_warnings) == 1
    message = fallback_warnings[0].getMessage()
    assert dirty_id in message
    assert "edges must be a list" in message
    assert "43200s" in message

    # 第二轮巡检命中同一条 run、同一原因：不再 warning，只留 debug。
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=reconciler_logger):
        processed = await reconcile_waiting_workflow_runs(
            db_session,
            batch_size=10,
            schedule_task_fn=_noop_schedule,
        )

    assert processed == 1
    repeated_warnings = [
        record
        for record in caplog.records
        if record.name == reconciler_logger
        and record.levelno == logging.WARNING
        and "timeout derivation fell back" in record.getMessage()
    ]
    repeated_debugs = [
        record
        for record in caplog.records
        if record.name == reconciler_logger
        and record.levelno == logging.DEBUG
        and "still fell back" in record.getMessage()
    ]
    assert repeated_warnings == []
    assert len(repeated_debugs) == 1
    assert dirty_id in repeated_debugs[0].getMessage()


@pytest.mark.asyncio
async def test_reconcile_does_not_warn_for_derivable_definition(
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """合法画布按关键路径推导，不应产生兜底 warning。"""
    _, healthy = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        nodes=[{"id": "a", "kind": "tool", "tool_slug": "gromacs-md"}],
        created_at=utcnow() - timedelta(minutes=1),
    )
    await db_session.commit()

    reconciler_logger = workflow_reconciliation_module.logger.name
    with caplog.at_level(logging.WARNING, logger=reconciler_logger):
        processed = await reconcile_waiting_workflow_runs(
            db_session,
            batch_size=10,
            schedule_task_fn=_noop_schedule,
        )

    assert processed == 1
    assert [
        record
        for record in caplog.records
        if record.name == reconciler_logger
        and "timeout derivation fell back" in record.getMessage()
    ] == []


def test_cancel_leaves_blocked_node_untouched() -> None:
    run = SimpleNamespace(
        status="waiting_task",
        node_states={
            "blocked_node": {"status": "blocked", "blocked_reason": "no input"},
            "running_node": {"status": "running", "task_id": "task-running"},
        },
        finished_at=None,
        error_message=None,
    )

    task_ids = mark_workflow_run_canceled(run, finished_at="2026-10-29T00:00:00")

    assert task_ids == ["task-running"]
    assert run.status == "canceled"
    assert run.node_states["blocked_node"]["status"] == "blocked"
    assert run.node_states["running_node"]["status"] == "canceled"


def test_skip_propagation_does_not_override_blocked_node() -> None:
    node_states = {"blocked_node": {"status": "blocked", "blocked_reason": "no input"}}

    mark_unreachable_nodes_skipped(node_states, "blocked_node", "unreachable branch")

    assert node_states["blocked_node"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_loop_failure_waits_for_live_body_before_converging(
    db_session: AsyncSession,
) -> None:
    _, run = await _create_run(
        db_session,
        node_states={"loop": {"status": "waiting_task"}},
        execution_order=["loop"],
        nodes=[
            {
                "id": "loop",
                "kind": "loop",
                "body": [
                    {"id": "a", "tool_slug": "a"},
                    {"id": "b", "tool_slug": "b"},
                ],
            }
        ],
    )
    db_session.add_all(
        [
            Task(
                id="task-a",
                tool_id="tool-1",
                tool_version_id="version-1",
                status=TaskStatus.FAILURE.value,
                error_message="body a failed",
            ),
            Task(
                id="task-b",
                tool_id="tool-1",
                tool_version_id="version-1",
                status=TaskStatus.RUNNING.value,
            ),
        ]
    )
    await db_session.commit()

    state = {
        "status": "waiting_task",
        "loop_iteration": 1,
        "loop_body_states": {
            "a": {"task_id": "task-a", "status": "waiting_task"},
            "b": {"task_id": "task-b", "status": "waiting_task"},
        },
    }
    node_states = {"loop": state}
    node = run.definition["nodes"][0]

    changed = await reconcile_loop_body(
        db_session,
        node_id="loop",
        node=node,
        state=state,
        node_states=node_states,
        run=run,
    )

    # ``a`` already failed, but ``b`` is still running: closing the loop now
    # would let the run converge, and a retry could dispatch ``b`` a second
    # time while the original task is still alive.
    assert changed is False
    assert node_states["loop"]["status"] == "waiting_task"

    task_b = await db_session.get(Task, "task-b")
    task_b.status = TaskStatus.SUCCESS.value
    await db_session.commit()

    changed = await reconcile_loop_body(
        db_session,
        node_id="loop",
        node=node,
        state=node_states["loop"],
        node_states=node_states,
        run=run,
    )

    assert changed is True
    assert node_states["loop"]["status"] == "failure"


@pytest.mark.asyncio
async def test_loop_body_without_task_converges_to_failure(
    db_session: AsyncSession,
) -> None:
    _, run = await _create_run(
        db_session,
        node_states={"loop": {"status": "waiting_task"}},
        execution_order=["loop"],
        nodes=[
            {
                "id": "loop",
                "kind": "loop",
                "body": [{"id": "a", "tool_slug": "a"}],
            }
        ],
    )

    state = {
        "status": "waiting_task",
        "loop_body_states": {"a": {"status": "pending"}},
    }
    node_states = {"loop": state}

    changed = await reconcile_loop_body(
        db_session,
        node_id="loop",
        node=run.definition["nodes"][0],
        state=state,
        node_states=node_states,
        run=run,
    )

    # The scheduler only enters a loop while pending, so a body without a task
    # can never be dispatched; waiting for it would stall until the 12h timeout.
    assert changed is True
    assert node_states["loop"]["status"] == "failure"
    body_state = node_states["loop"]["loop_body_states"]["a"]
    assert body_state["status"] == "failure"
    assert body_state["error_message"] == "Loop body task was not scheduled"
