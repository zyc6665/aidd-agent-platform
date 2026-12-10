"""重计算导入期间事件循环仍可服务健康检查（Q-04）。

回归背景：镜像导入的解压/哈希、化合物导入的 RDKit 规范化与 Tanimoto 扫描都在
async 函数里同步执行，一条 16GB 镜像或一万行分子库就能把事件循环钉住，健康
探针随之超时。修复后这些段落全部走 ``asyncio.to_thread``。

测试用「慢 describe_smiles」模拟 RDKit 长任务：若仍在事件循环里跑，
``asyncio.sleep(0.2)`` 会被拖到 2 秒后才返回，健康检查也会被拖慢。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - 注册全部表
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.projects import Organization, Project
from app.models.users import User, UserRole, UserStatus
from app.services import domain_compounds
from app.services.domain_compounds import import_compounds


@pytest_asyncio.fixture
async def session_factory(tmp_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'q04.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def seeded(session_factory) -> tuple[User, Project]:
    async with session_factory() as session:
        user = User(
            email="q04@example.test",
            password_hash="hashed",
            display_name="q04",
            role=UserRole.USER.value,
            status=UserStatus.ACTIVE.value,
        )
        session.add(user)
        await session.flush()
        organization = Organization(name="Q04 Lab", slug="q04-lab")
        session.add(organization)
        await session.flush()
        project = Project(
            name="Q04 Project",
            organization_id=organization.id,
            created_by=user.id,
        )
        session.add(project)
        await session.commit()
        return user, project


async def _health_latency(client: httpx.AsyncClient) -> float:
    """请求一次 /system/health，返回墙钟耗时。"""
    started = time.perf_counter()
    response = await client.get("/api/v1/system/health")
    elapsed = time.perf_counter() - started
    assert response.status_code == 200
    return elapsed


@pytest.mark.asyncio
async def test_health_probe_stays_responsive_during_slow_compound_import(
    session_factory,
    seeded: tuple[User, Project],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, project = seeded
    import_session: AsyncSession = session_factory()

    original_describe = domain_compounds.describe_smiles

    def slow_describe(smiles: str):
        # 模拟 RDKit 在单条大分子上的长耗时（2 秒足够超过健康检查阈值）。
        time.sleep(2.0)
        return original_describe(smiles)

    monkeypatch.setattr(domain_compounds, "describe_smiles", slow_describe)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    import_task: asyncio.Task | None = None
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            # 先空跑一次：健康检查自身有固定开销（Alembic 迁移头扫描等），
            # 用热身后的耗时作为基线，避免把接口固有成本误判成事件循环堵塞。
            baseline_elapsed = await _health_latency(client)

            import_task = asyncio.create_task(
                import_compounds(
                    import_session,
                    project=project,
                    user=user,
                    content=b"smiles,name\nCCO,ethanol\n",
                    filename="molecules.csv",
                )
            )

            # 慢计算若占着事件循环，这个 0.2 秒的 sleep 会被拖到 2 秒。
            sleep_started = time.perf_counter()
            await asyncio.sleep(0.2)
            sleep_elapsed = time.perf_counter() - sleep_started
            assert sleep_elapsed < 1.0, (
                f"导入阻塞了事件循环：asyncio.sleep(0.2) 实际耗时 {sleep_elapsed:.2f}s"
            )

            health_elapsed = await _health_latency(client)
            # 导入线程此时仍在 2 秒慢计算里；探针能在它结束前返回，才说明
            # 事件循环没被占住（堵塞时探针只能等导入跑完）。
            assert not import_task.done(), "健康探针直到导入结束才返回，事件循环被阻塞"
            assert health_elapsed < baseline_elapsed + 1.0, (
                f"慢导入期间 /system/health 耗时 {health_elapsed:.2f}s"
                f"（基线 {baseline_elapsed:.2f}s）"
            )

            outcome = await import_task
            import_task = None
            await import_session.commit()
            assert outcome.success == 1
    finally:
        # 断言失败时后台导入可能还在跑；先收尾任务再关 session，否则会抛
        # IllegalStateChangeError 把真正的超时断言盖掉。
        if import_task is not None and not import_task.done():
            import_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await import_task
        app.dependency_overrides.clear()
        await import_session.close()


# ---------------------------------------------------------------------------
# 镜像导入：并发探针 + 取消回归
# ---------------------------------------------------------------------------


def _build_docker_archive(path: Path) -> None:
    """最小 docker save 归档：manifest.json + config.json + 一个 layer。"""
    manifest = [
        {
            "Config": "config.json",
            "RepoTags": ["aidd/test:v1"],
            "Layers": ["layer.tar"],
        }
    ]
    config = {"os": "linux", "architecture": "amd64"}
    payloads = {
        "manifest.json": json.dumps(manifest).encode(),
        "config.json": json.dumps(config).encode(),
        "layer.tar": b"layer-data",
    }
    with tarfile.open(path, "w") as archive:
        for name, payload in payloads.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))


class _FakeRegistryClient:
    """绕过真实 Registry：只验证导入编排，不发起网络请求。"""

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def ensure_blob(self, *args, **kwargs) -> None:
        return None

    async def put_manifest(self, *args, **kwargs) -> str:
        return "sha256:" + "a" * 64


@pytest.mark.asyncio
async def test_health_probe_stays_responsive_during_slow_image_import(
    session_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import image_asset_import as image_module

    archive_path = tmp_path / "image.tar"
    _build_docker_archive(archive_path)
    original_digest = image_module._digest_file

    def slow_digest(path: Path):
        # 模拟 16GB 归档逐层 sha256 的长耗时。
        time.sleep(2.0)
        return original_digest(path)

    monkeypatch.setattr(image_module, "_digest_file", slow_digest)
    monkeypatch.setattr(image_module, "RegistryClient", _FakeRegistryClient)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    import_task: asyncio.Task | None = None
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            baseline_elapsed = await _health_latency(client)

            import_task = asyncio.create_task(
                image_module.import_image_archive(
                    archive_path,
                    repository="aidd/test",
                    tag="v1",
                    archive_sha256="0" * 64,
                    archive_size_bytes=archive_path.stat().st_size,
                )
            )

            sleep_started = time.perf_counter()
            await asyncio.sleep(0.2)
            sleep_elapsed = time.perf_counter() - sleep_started
            assert sleep_elapsed < 1.0, (
                f"镜像导入阻塞了事件循环：asyncio.sleep(0.2) 耗时 {sleep_elapsed:.2f}s"
            )

            health_elapsed = await _health_latency(client)
            assert not import_task.done(), "健康探针直到镜像导入结束才返回"
            assert health_elapsed < baseline_elapsed + 1.0, (
                f"慢镜像导入期间 /system/health 耗时 {health_elapsed:.2f}s"
                f"（基线 {baseline_elapsed:.2f}s）"
            )

            result = await import_task
            import_task = None
            assert result["repository"] == "aidd/test"
            assert result["platform"] == "linux/amd64"
    finally:
        if import_task is not None and not import_task.done():
            import_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await import_task
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_cancel_waits_for_writer_thread_before_removing_temp_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消发生在 to_thread 中时，必须先等线程写完再删暂存目录。

    修复前：协程在 to_thread 被取消 → TemporaryDirectory.__exit__ 立刻删目录
    → 线程醒来写文件抛 FileNotFoundError。修复后：取消路径等待线程退出。
    """
    from app.services import image_asset_import as image_module

    archive_path = tmp_path / "image.tar"
    _build_docker_archive(archive_path)
    original_digest = image_module._digest_file
    state = {"started": False, "finished": False, "error": None}

    def slow_digest(path: Path):
        state["started"] = True
        time.sleep(0.6)
        try:
            # 暂存目录若被提前删除，这里就是修复前会抛 FileNotFoundError 的位置。
            (path.parent / "late-write.txt").write_text("written")
            state["finished"] = True
        except Exception as exc:  # noqa: BLE001 - 记录下来供断言
            state["error"] = exc
            raise
        return original_digest(path)

    monkeypatch.setattr(image_module, "_digest_file", slow_digest)
    monkeypatch.setattr(image_module, "RegistryClient", _FakeRegistryClient)

    task = asyncio.create_task(
        image_module.import_image_archive(
            archive_path,
            repository="aidd/test",
            tag="v1",
            archive_sha256="0" * 64,
            archive_size_bytes=archive_path.stat().st_size,
        )
    )
    for _ in range(200):
        if state["started"]:
            break
        await asyncio.sleep(0.01)
    assert state["started"], "导入没有进入 _digest_file 线程"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 修复前 task 会先返回，线程在已删除目录里失败；给它时间暴露。
    await asyncio.sleep(1.0)
    assert state["error"] is None, f"线程在暂存目录被删后出错: {state['error']!r}"
    assert state["finished"] is True


@pytest.mark.asyncio
async def test_double_cancel_still_waits_for_writer_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消等待期间再次 cancel，不能打断等待、提前删掉线程正在写的目录。"""
    from app.services import image_asset_import as image_module

    archive_path = tmp_path / "image.tar"
    _build_docker_archive(archive_path)
    original_digest = image_module._digest_file
    original_mkdtemp = image_module.mkdtemp
    state = {"started": False, "finished": False, "error": None}
    staging: dict[str, Path] = {}

    def recording_mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, **kwargs)
        staging["dir"] = Path(path)
        return path

    def slow_digest(path: Path):
        state["started"] = True
        time.sleep(0.6)
        try:
            (path.parent / "late-write.txt").write_text("written")
            state["finished"] = True
        except Exception as exc:  # noqa: BLE001 - 记录下来供断言
            state["error"] = exc
            raise
        return original_digest(path)

    monkeypatch.setattr(image_module, "mkdtemp", recording_mkdtemp)
    monkeypatch.setattr(image_module, "_digest_file", slow_digest)
    monkeypatch.setattr(image_module, "RegistryClient", _FakeRegistryClient)

    task = asyncio.create_task(
        image_module.import_image_archive(
            archive_path,
            repository="aidd/test",
            tag="v1",
            archive_sha256="0" * 64,
            archive_size_bytes=archive_path.stat().st_size,
        )
    )
    for _ in range(200):
        if state["started"]:
            break
        await asyncio.sleep(0.01)
    assert state["started"], "导入没有进入 _digest_file 线程"

    task.cancel()
    await asyncio.sleep(0.15)  # 让第一次取消进入「等待线程退出」的分支
    assert not task.done(), "线程还没写完，任务不应提前结束"
    task.cancel()  # 二次取消：不能打断等待

    with pytest.raises(asyncio.CancelledError):
        await task

    # 旧实现里线程此时还在跑、会写已删除的目录；给它时间把错误暴露出来。
    await asyncio.sleep(1.0)
    assert state["error"] is None, f"线程在暂存目录被删后出错: {state['error']!r}"
    assert state["finished"] is True
    assert not (staging["dir"] / "late-write.txt").exists()
    assert not staging["dir"].exists()


@pytest.mark.asyncio
async def test_cancel_around_temp_dir_creation_leaves_no_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """暂存目录创建前后收到取消，不能留下无人清理的临时目录。"""
    from app.services import image_asset_import as image_module

    archive_path = tmp_path / "image.tar"
    _build_docker_archive(archive_path)
    original_mkdtemp = image_module.mkdtemp
    original_prepare = image_module._prepare_archive_for_random_access
    staging: dict[str, Path] = {}

    def slow_mkdtemp(*args, **kwargs):
        # 模拟创建耗时：取消可能正好落在紧接着的 await 上。
        time.sleep(0.3)
        path = original_mkdtemp(*args, **kwargs)
        staging["dir"] = Path(path)
        return path

    def slow_prepare(*args, **kwargs):
        # 给测试留出「目录已创建、导入刚进入第一个 await」的取消窗口。
        time.sleep(0.3)
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(image_module, "mkdtemp", slow_mkdtemp)
    monkeypatch.setattr(
        image_module, "_prepare_archive_for_random_access", slow_prepare
    )
    monkeypatch.setattr(image_module, "RegistryClient", _FakeRegistryClient)

    task = asyncio.create_task(
        image_module.import_image_archive(
            archive_path,
            repository="aidd/test",
            tag="v1",
            archive_sha256="0" * 64,
            archive_size_bytes=archive_path.stat().st_size,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 旧实现（mkdtemp 在线程池）里创建线程此时才结束，泄漏会在这之后暴露。
    await asyncio.sleep(0.5)
    assert staging.get("dir") is not None, "导入没有创建暂存目录"
    assert not staging["dir"].exists(), "取消后留下了未清理的暂存目录"


# 子进程脚本：占住单线程执行器 → 导入的线程任务只能排队 → 用
# shutdown(cancel_futures=True) 把底层 future 直接取消（不是完成）。
# 旧实现在 ``while True`` 里对已取消 future 反复 ``await shield(...)``，每次
# 都立刻重抛 CancelledError 且不 yield，事件循环被纯 CPU 空转钉死；这种空转
# 无法在进程内用 wait_for 超时，所以脚本由外层 subprocess 超时兜底。
_SHUTDOWN_CANCEL_SCRIPT = r"""
import asyncio
import io
import json
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.services import image_asset_import as image_module


def _build_archive(path):
    manifest = [
        {
            "Config": "config.json",
            "RepoTags": ["aidd/test:v1"],
            "Layers": ["layer.tar"],
        }
    ]
    payloads = {
        "manifest.json": json.dumps(manifest).encode(),
        "config.json": json.dumps({"os": "linux", "architecture": "amd64"}).encode(),
        "layer.tar": b"layer-data",
    }
    with tarfile.open(path, "w") as archive:
        for name, payload in payloads.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))


class _FakeRegistryClient:
    def __init__(self, *args, **kwargs):
        pass

    async def ensure_blob(self, *args, **kwargs):
        return None

    async def put_manifest(self, *args, **kwargs):
        return "sha256:" + "a" * 64


async def _main():
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = threading.Event()
    # 占住唯一的工作线程，让导入的第一个线程任务只能排队。
    loop.run_in_executor(executor, release.wait, 10.0)

    with tempfile.TemporaryDirectory() as temp_dir:
        archive = Path(temp_dir) / "image.tar"
        _build_archive(archive)
        image_module.RegistryClient = _FakeRegistryClient
        original_mkdtemp = image_module.mkdtemp
        staging = {}

        def _recording_mkdtemp(*args, **kwargs):
            path = original_mkdtemp(*args, **kwargs)
            staging["dir"] = Path(path)
            return path

        image_module.mkdtemp = _recording_mkdtemp
        task = asyncio.create_task(
            image_module.import_image_archive(
                archive,
                repository="aidd/test",
                tag="v1",
                archive_sha256="0" * 64,
                archive_size_bytes=archive.stat().st_size,
            )
        )
        await asyncio.sleep(0.3)
        assert not task.done(), "导入没有进入排队状态"

        started = time.perf_counter()
        executor.shutdown(wait=False, cancel_futures=True)
        try:
            await task
        except BaseException:
            pass
        elapsed = time.perf_counter() - started
        leaked = int(staging["dir"].exists())
        release.set()
        print(
            f"elapsed={elapsed:.3f} cancelled={task.cancelled()} leaked={leaked}"
        )


asyncio.run(_main())
"""


def test_cancelled_future_does_not_spin_the_waiting_loop() -> None:
    """底层 future 被取消时，取消后的等待循环必须退出而不是空转（Q-04c）。

    ``done()`` 的终态包括成功、异常和取消。``shutdown(cancel_futures=True)``
    把排队 future 取消后，``await shield(future)`` 会立即重抛
    ``CancelledError``；若循环条件写成 ``while True``，就永远出不去。
    """
    backend_dir = Path(__file__).resolve().parents[1] / "apps" / "api"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(backend_dir)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _SHUTDOWN_CANCEL_SCRIPT],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=8,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("底层 future 被取消后等待循环仍在空转（子进程 8 秒未退出）")

    assert completed.returncode == 0, completed.stderr
    match = re.search(
        r"elapsed=([0-9.]+) cancelled=(True|False) leaked=(\d+)",
        completed.stdout,
    )
    assert match, f"子进程输出不符合预期: {completed.stdout!r}"
    elapsed = float(match.group(1))
    assert elapsed < 2.0, f"future 被取消后 {elapsed:.2f}s 才退出"
    assert match.group(3) == "0", "执行器关闭后暂存目录没有被清理"
    assert match.group(2) == "True", "清理收尾后取消语义没有保留"


@pytest.mark.asyncio
async def test_temp_dir_cleanup_failure_is_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """rmtree 删不掉时要留 warning（路径 + 原因），不能静默泄漏暂存目录。"""
    from app.services import image_asset_import as image_module

    archive_path = tmp_path / "image.tar"
    _build_docker_archive(archive_path)
    original_mkdtemp = image_module.mkdtemp
    real_rmtree = shutil.rmtree
    staging: dict[str, Path] = {}

    def recording_mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, **kwargs)
        staging["dir"] = Path(path)
        return path

    def failing_rmtree(path, *args, **kwargs):
        raise PermissionError(13, "目录被占用", str(path))

    monkeypatch.setattr(image_module, "mkdtemp", recording_mkdtemp)
    monkeypatch.setattr(image_module, "RegistryClient", _FakeRegistryClient)
    monkeypatch.setattr(image_module.shutil, "rmtree", failing_rmtree)
    try:
        with caplog.at_level(logging.WARNING):
            result = await image_module.import_image_archive(
                archive_path,
                repository="aidd/test",
                tag="v1",
                archive_sha256="0" * 64,
                archive_size_bytes=archive_path.stat().st_size,
            )
    finally:
        # 用例故意让 rmtree 失败，这里用保存的原函数删掉自己的暂存目录。
        real_rmtree(staging["dir"], ignore_errors=True)

    assert result["repository"] == "aidd/test"
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert any(str(staging["dir"]) in message for message in messages), messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cleanup_fails", [False, True], ids=["cleanup-ok", "cleanup-fail"]
)
async def test_cancelled_cleanup_future_does_not_leak_temp_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cleanup_fails: bool,
) -> None:
    """清理 future 入队后被 shutdown 取消，必须同步兜底并重抛取消（Q-30）。

    ``_run_blocking`` 的同步兜底只在 ``run_in_executor`` 入队抛
    ``RuntimeError`` 时生效。若清理调用已成功排队，随后
    ``shutdown(cancel_futures=True)`` 把它取消，``await`` 会抛
    ``CancelledError``；``finally`` 不兜底就会静默泄漏暂存目录，调用方也拿
    不到取消语义。本用例占住执行器，让清理 future 只能排队再被取消。
    """
    from app.services import image_asset_import as image_module

    archive_path = tmp_path / "image.tar"
    _build_docker_archive(archive_path)

    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = threading.Event()
    # 占住唯一工作线程，让 finally 里的清理 future 只能排队。
    loop.run_in_executor(executor, release.wait, 10.0)

    original_mkdtemp = image_module.mkdtemp
    real_run_blocking = image_module._run_blocking
    real_rmtree = shutil.rmtree
    staging: dict[str, Path] = {}
    cleanup_enqueued = threading.Event()

    def recording_mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, **kwargs)
        staging["dir"] = Path(path)
        return path

    def failing_rmtree(path, *args, **kwargs):
        raise PermissionError(13, "目录被占用", str(path))

    async def controlled_run_blocking(func, /, *args, **kwargs):
        if func is image_module._remove_tree:
            cleanup_enqueued.set()
            return await real_run_blocking(func, *args, **kwargs)
        # 前面重活同步跑，占住执行器只为让清理 future 排队后被取消。
        return func(*args, **kwargs)

    monkeypatch.setattr(image_module, "mkdtemp", recording_mkdtemp)
    monkeypatch.setattr(image_module, "RegistryClient", _FakeRegistryClient)
    monkeypatch.setattr(image_module, "_run_blocking", controlled_run_blocking)
    if cleanup_fails:
        monkeypatch.setattr(image_module.shutil, "rmtree", failing_rmtree)

    task = asyncio.create_task(
        image_module.import_image_archive(
            archive_path,
            repository="aidd/test",
            tag="v1",
            archive_sha256="0" * 64,
            archive_size_bytes=archive_path.stat().st_size,
        )
    )
    try:
        for _ in range(500):
            if cleanup_enqueued.is_set() or task.done():
                break
            await asyncio.sleep(0.01)
        assert cleanup_enqueued.is_set(), "清理 future 没有成功入队"

        executor.shutdown(wait=False, cancel_futures=True)
        with caplog.at_level(logging.WARNING):
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        release.set()
        executor.shutdown(wait=True)
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    try:
        if cleanup_fails:
            messages = [
                record.getMessage()
                for record in caplog.records
                if record.levelno == logging.WARNING
            ]
            assert any(
                str(staging["dir"]) in message for message in messages
            ), messages
        else:
            assert not staging["dir"].exists(), "取消后留下了未清理的暂存目录"
    finally:
        # 用例失败（例如反向验证）时也别把测试暂存目录留在 %TEMP%。
        real_rmtree(staging["dir"], ignore_errors=True)
