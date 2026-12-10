"""同 attempt 重投时产物落盘必须幂等（Q-06b）。

审核复现：worker 在「执行器已写文件、任务事务未提交」时丢失，消息重投后
同一 attempt 从 RUNNING 续接并再次执行。续接本身不再报错，但随机文件 ID 让
第二次执行又写了一份内容相同的文件，存储里留下两份、库里只有一条记录。

本用例走真实 worker 入口与 ``PythonScriptExecutor``：第一次在收完产物之后
模拟 worker 丢失，第二次重投同一 attempt，断言存储里只有一份产物、库中一条
``TaskOutput``，且任务正常收尾为 SUCCESS。
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.config import settings  # noqa: E402
from app.database import session  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.models import tasks as _task_models  # noqa: F401,E402
from app.models.files import File, FileSourceType  # noqa: E402
from app.models.tasks import Task, TaskOutput, TaskStatus  # noqa: E402
from app.models.tools import Tool, ToolVersion  # noqa: E402
from app.tasks.executors.python_script import PythonScriptExecutor  # noqa: E402
from app.worker import tasks as worker  # noqa: E402


class SimulatedWorkerLoss(BaseException):
    """模拟 worker 进程在提交事务前消失。"""


@pytest_asyncio.fixture
async def db_session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield session_factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_redelivered_attempt_reuses_output_file(
    db_session_factory, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(session, "async_session_factory", db_session_factory)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setenv("TASK_WORK_DIR", str(tmp_path / "task-work"))
    monkeypatch.setattr(
        "app.tasks.executors.base.get_file_path",
        lambda file_id, filename: tmp_path / "artifact-storage" / file_id / filename,
    )
    monkeypatch.setattr("app.tasks.worker_capability.load_worker_capability", lambda: None)
    for function in (
        "notify_task_status",
        "notify_task_log",
        "notify_task_complete",
        "harvest_task_runtime_logs",
        "write_back_domain_results",
    ):
        monkeypatch.setattr(worker, function, AsyncMock())

    async with db_session_factory() as db:
        tool = Tool(owner_id="review-owner", name="Review fixture", slug="redelivery-review")
        db.add(tool)
        await db.flush()
        version = ToolVersion(
            tool_id=tool.id,
            version="1.0.0",
            config={
                "type": "python_script",
                "script_content": (
                    "import sys\nfrom pathlib import Path\n"
                    "(Path(sys.argv[sys.argv.index('--output-dir') + 1]) / 'artifact.txt')"
                    ".write_text('same attempt output')\n"
                ),
            },
        )
        db.add(version)
        await db.flush()
        task = Task(
            user_id="review-owner",
            tool_id=tool.id,
            tool_version_id=version.id,
            status=TaskStatus.QUEUED.value,
            extra_data={"execution_attempt_id": "review-attempt"},
        )
        db.add(task)
        await db.commit()
        task_id, version_id = task.id, version.id

    original_collect = PythonScriptExecutor._collect_output_files
    collected: list[str] = []

    async def crash_after_first_write(self):
        ids = await original_collect(self)
        assert len(ids) == 1
        collected.extend(ids)
        if len(collected) == 1:
            raise SimulatedWorkerLoss()
        return ids

    monkeypatch.setattr(PythonScriptExecutor, "_collect_output_files", crash_after_first_write)

    with pytest.raises(SimulatedWorkerLoss):
        await worker._execute_tool_task_impl_inner(task_id, version_id, "review-attempt")

    async with db_session_factory() as db:
        assert (await db.get(Task, task_id)).status == TaskStatus.RUNNING.value

    # 重投同一 attempt：从 RUNNING 续接，不能留下第二份物理产物。
    outcome = await worker._execute_tool_task_impl_inner(task_id, version_id, "review-attempt")
    assert outcome["success"] is True

    async with db_session_factory() as db:
        assert (await db.get(Task, task_id)).status == TaskStatus.SUCCESS.value
        outputs = (
            await db.scalars(select(TaskOutput).where(TaskOutput.task_id == task_id))
        ).all()
        file_rows = (await db.scalars(select(File))).all()

    physical_files = list((tmp_path / "artifact-storage").glob("*/artifact.txt"))
    assert len(outputs) == 1
    assert len(file_rows) == 1
    assert len(physical_files) == 1
    assert physical_files[0].read_text() == "same attempt output"


@pytest.mark.asyncio
async def test_message_without_attempt_cannot_resume_task_owned_by_new_attempt(
    db_session_factory, monkeypatch
) -> None:
    """任务已有 attempt-2 时，一条 attempt=None 的 RUNNING 消息必须被丢弃。

    P1 回归：此前 ``attempt_id is None`` 被无条件放行，这条迟到消息会原地续接
    新 attempt 的任务，并在结尾无条件提交、覆盖新 attempt 的产物。
    """
    monkeypatch.setattr(session, "async_session_factory", db_session_factory)
    monkeypatch.setattr(
        "app.tasks.executor.TaskExecutor.execute",
        AsyncMock(side_effect=AssertionError("attempt 不匹配的消息不得进入执行器")),
    )

    async with db_session_factory() as db:
        task = Task(
            user_id="user-1",
            tool_id="tool-1",
            tool_version_id="version-1",
            status=TaskStatus.RUNNING.value,
            extra_data={"execution_attempt_id": "attempt-2"},
        )
        db.add(task)
        await db.commit()
        task_id = task.id

    outcome = await worker._execute_tool_task_impl_inner(task_id, "version-1", None)

    assert outcome["stale"] is True
    async with db_session_factory() as db:
        stored = await db.get(Task, task_id)
        assert stored.status == TaskStatus.RUNNING.value
        assert stored.extra_data["execution_attempt_id"] == "attempt-2"


def _patch_local_storage(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(
        "app.files.writer.get_file_path",
        lambda file_id, filename: tmp_path / "artifact-storage" / file_id / filename,
    )
    monkeypatch.setattr("app.files.writer.ensure_storage_dir", lambda: None)


@pytest.mark.asyncio
async def test_molecule_scoring_artifact_reuses_deterministic_file_id(
    db_session_factory, tmp_path, monkeypatch
) -> None:
    """同 attempt 重投时分子评分产物覆盖同一对象，不再多落一份物理文件。"""
    from app.tasks.molecule_scoring import _store_artifact

    _patch_local_storage(monkeypatch, tmp_path)
    task = SimpleNamespace(
        id="task-post-score",
        user_id="user-1",
        extra_data={"execution_attempt_id": "attempt-1"},
    )

    async with db_session_factory() as db:
        first = await _store_artifact(
            db,
            task=task,
            filename="molecule_scores.csv",
            content=b"rank,smiles\n1,CCO\n",
            relative_path="artifacts/molecule_scores.csv",
        )
        await db.commit()
        second = await _store_artifact(
            db,
            task=task,
            filename="molecule_scores.csv",
            content=b"rank,smiles\n1,CCO\n",
            relative_path="artifacts/molecule_scores.csv",
        )
        await db.commit()
        rows = (await db.scalars(select(File))).all()

    physical_files = list(
        (tmp_path / "artifact-storage").glob("*/molecule_scores.csv")
    )
    assert str(first.id) == str(second.id)
    assert len(rows) == 1
    assert len(physical_files) == 1


@pytest.mark.asyncio
async def test_legacy_generated_artifact_reuses_deterministic_file_id(
    db_session_factory, tmp_path, monkeypatch
) -> None:
    """legacy 标准化后处理产物同样按 attempt 幂等（issue #315）。"""
    from app.tasks.legacy_standardization import _persist_generated_output_file

    _patch_local_storage(monkeypatch, tmp_path)
    task = SimpleNamespace(
        id="task-legacy",
        extra_data={"execution_attempt_id": "attempt-1"},
    )
    seed = SimpleNamespace(project_id=None, owner_id="user-1")

    async with db_session_factory() as db:
        refs = []
        for _ in range(2):
            refs.append(
                await _persist_generated_output_file(
                    db,
                    task=task,
                    output_file_ids=[],
                    seed_records={"seed": seed},
                    relative_path="artifacts/properties/metadata.json",
                    content=b'{"row_count": 1}',
                    content_type="application/json",
                )
            )
            await db.commit()
        rows = (await db.scalars(select(File))).all()

    physical_files = list(
        (tmp_path / "artifact-storage").glob("*/artifacts__properties__metadata.json")
    )
    assert refs[0] is not None and refs[1] is not None
    assert refs[0]["sha256"] == refs[1]["sha256"]
    assert len(rows) == 1
    assert len(physical_files) == 1


@pytest.mark.asyncio
async def test_store_file_bytes_upserts_existing_deterministic_id(
    db_session_factory, tmp_path, monkeypatch
) -> None:
    """同 file_id 第二次写入按 upsert 处理：不抛错、不删物理文件、只有一份。"""
    from app.files.writer import store_file_bytes

    _patch_local_storage(monkeypatch, tmp_path)
    file_id = "deterministic-file-id"

    async with db_session_factory() as db:
        first = await store_file_bytes(
            db,
            file_id=file_id,
            content=b"first",
            filename="artifact.txt",
            content_type="text/plain",
            source_type=FileSourceType.TOOL_OUTPUT,
            owner_id="user-1",
        )
        await db.commit()
        second = await store_file_bytes(
            db,
            file_id=file_id,
            content=b"second",
            filename="artifact.txt",
            content_type="text/plain",
            source_type=FileSourceType.TOOL_OUTPUT,
            owner_id="user-1",
        )
        await db.commit()
        rows = (await db.scalars(select(File))).all()

    physical_files = list((tmp_path / "artifact-storage").glob("*/artifact.txt"))
    assert str(first.id) == str(second.id) == file_id
    assert len(rows) == 1
    assert rows[0].sha256 == hashlib.sha256(b"second").hexdigest()
    assert len(physical_files) == 1
    assert physical_files[0].read_bytes() == b"second"
