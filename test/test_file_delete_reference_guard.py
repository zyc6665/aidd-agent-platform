"""文件删除的引用守卫与删除顺序测试（Q-01）。

回归背景：``DELETE /files/{id}`` 原先先 ``delete_stored_content`` 再删数据库行。
一旦数据库删除失败，行还在、字节已丢，产物/任务指向一个空壳；批量删除也不看
``ArtifactVersionFile`` / ``TaskInput.file_ids`` / ``TaskOutput.file_ids`` 引用。

本文件锁定修复后的契约：

* 仍被产物版本或任务引用的文件 → 409，且对象字节原样保留；
* 正常删除 → 数据库行消失、对象清理、重复删除 404；
* 批量删除中被引用的文件记入 ``failed_ids``，其余照常删除，不留悬空对象。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.dependencies import get_current_user, get_current_user_optional
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.activities import ImportBatch
from app.models.artifacts import Artifact, ArtifactVersion, ArtifactVersionFile
from app.models.files import File as FileModel, FileSourceType
from app.models.projects import Organization, Project, ProjectMember
from app.models.statistics import FileStatistics
from app.models.tasks import TaskInput
from app.models.users import User, UserRole, UserStatus


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, autoflush=False
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def owner(db_session: AsyncSession) -> User:
    user = User(
        email="delete-owner@example.test",
        password_hash="hashed",
        display_name="owner",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    db_session.add(user)
    await db_session.commit()
    return user


@pytest_asyncio.fixture
async def project(db_session: AsyncSession, owner: User) -> Project:
    organization = Organization(name="Delete Lab", slug="delete-lab")
    db_session.add(organization)
    await db_session.flush()
    project = Project(
        name="Delete Project",
        organization_id=organization.id,
        created_by=owner.id,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(
        ProjectMember(project_id=project.id, user_id=owner.id, role="owner")
    )
    await db_session.commit()
    return project


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, owner: User):
    async def override_get_db():
        yield db_session

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        if authorization == "Bearer owner-token":
            return owner
        raise HTTPException(status_code=401, detail="未提供认证凭证")

    async def override_get_current_user_optional() -> User:
        # 下载路由用 optional 依赖；测试里直接固定为 owner，便于走真实下载接口。
        return owner

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_user_optional] = (
        override_get_current_user_optional
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _seed_file(
    db: AsyncSession,
    tmp_path: Path,
    project: Project,
    owner: User,
    *,
    name: str,
) -> tuple[FileModel, Path]:
    blob = tmp_path / f"{name}.blob"
    blob.write_bytes(b"payload-" + name.encode())
    record = FileModel(
        owner_id=owner.id,
        project_id=project.id,
        filename=f"{name}.sdf",
        content_type="chemical/x-sdf",
        size_bytes=blob.stat().st_size,
        sha256=hashlib.sha256(name.encode()).hexdigest(),
        source_type=FileSourceType.UPLOAD.value,
        storage_backend="local",
        storage_path=str(blob),
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record, blob


async def _seed_import_batch_reference(
    db: AsyncSession, project: Project, file: FileModel
) -> ImportBatch:
    """登记一条以 ``file_id`` 引用该文件的导入批次。"""
    batch = ImportBatch(
        project_id=project.id,
        file_id=file.id,
        batch_no="batch-file-reference",
        business_type="ACTIVITY",
        status="SUCCEEDED",
    )
    db.add(batch)
    await db.commit()
    await db.refresh(batch)
    return batch


async def _seed_artifact_reference(
    db: AsyncSession, project: Project, owner: User, file: FileModel
) -> ArtifactVersionFile:
    artifact = Artifact(
        project_id=project.id,
        created_by=owner.id,
        artifact_type="dataset",
        semantic_type="dataset",
        name="delete-guard-artifact",
    )
    db.add(artifact)
    await db.flush()
    version = ArtifactVersion(
        artifact_id=artifact.id,
        created_by=owner.id,
        version=1,
        filename="delete-guard.csv",
        size_bytes=file.size_bytes,
        sha256=file.sha256,
        storage_key=file.storage_path,
        status="available",
    )
    db.add(version)
    await db.flush()
    link = ArtifactVersionFile(
        artifact_version_id=version.id,
        role="primary",
        file_id=file.id,
        is_primary=True,
    )
    db.add(link)
    await db.commit()
    return link


@pytest.mark.asyncio
async def test_delete_referenced_by_artifact_version_returns_409_and_keeps_object(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="artifact-referenced"
    )
    await _seed_artifact_reference(db_session, project, owner, record)

    response = await api_client.delete(
        f"/api/v1/files/{record.id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 409
    assert "引用" in response.json()["message"]
    assert blob.exists(), "被引用的文件绝不能在拒绝删除前先清掉对象"
    retained = await db_session.get(FileModel, record.id)
    assert retained is not None
    assert retained.deleted_at is None


@pytest.mark.asyncio
async def test_delete_referenced_by_task_input_returns_409(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="task-referenced"
    )
    db_session.add(TaskInput(task_id="task-1", params={}, file_ids=[record.id]))
    await db_session.commit()

    response = await api_client.delete(
        f"/api/v1/files/{record.id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 409
    assert "TaskInput" in response.json()["detail"]["reference_sources"]
    assert blob.exists()


@pytest.mark.asyncio
async def test_delete_referenced_by_import_batch_returns_409_and_keeps_object(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    """``import_batch.file_id`` 也必须进入引用守卫。

    回归背景：文件引用检查原先只覆盖产物版本 / 任务输入输出 / 任务快照，
    漏掉导入批次。带 ``file_id`` 的批次文件会被单文件删除放行，先软删再清掉
    对象字节，批次从此指向不存在的文件。修复后必须在软删与对象清理之前 409。
    """
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="import-batch-referenced"
    )
    await _seed_import_batch_reference(db_session, project, record)

    response = await api_client.delete(
        f"/api/v1/files/{record.id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 409, response.text
    assert "ImportBatch" in response.json()["detail"]["reference_sources"]
    assert blob.exists(), "被导入批次引用的文件绝不能在拒绝前清掉对象字节"
    retained = await db_session.get(FileModel, record.id)
    assert retained is not None
    assert retained.deleted_at is None, "409 时软删必须尚未落库"


@pytest.mark.asyncio
async def test_delete_unreferenced_file_removes_row_and_object_then_404(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="plain-delete"
    )

    response = await api_client.delete(
        f"/api/v1/files/{record.id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 200
    assert not blob.exists(), "正常删除必须清掉对象字节"
    assert await db_session.get(FileModel, record.id) is None

    # 重复删除：行已经不存在，返回 404（而不是幂等 200）。
    again = await api_client.delete(
        f"/api/v1/files/{record.id}",
        headers={"Authorization": "Bearer owner-token"},
    )
    assert again.status_code == 404


@pytest.mark.asyncio
async def test_batch_delete_skips_referenced_and_removes_the_rest(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    referenced, referenced_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-referenced"
    )
    await _seed_artifact_reference(db_session, project, owner, referenced)
    first, first_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-ok-1"
    )
    second, second_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-ok-2"
    )

    response = await api_client.post(
        "/api/v1/files/batch-delete",
        headers={"Authorization": "Bearer owner-token"},
        json=[referenced.id, first.id, second.id],
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["deleted_count"] == 2
    assert payload["failed_ids"] == [referenced.id]

    # 被引用者原样保留（行 + 对象），其余行与对象都消失，不留悬空对象。
    assert referenced_blob.exists()
    assert await db_session.get(FileModel, referenced.id) is not None
    assert not first_blob.exists() and not second_blob.exists()
    assert await db_session.get(FileModel, first.id) is None
    assert await db_session.get(FileModel, second.id) is None


@pytest.mark.asyncio
async def test_batch_delete_reports_missing_ids_as_failed(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-existing"
    )

    response = await api_client.post(
        "/api/v1/files/batch-delete",
        headers={"Authorization": "Bearer owner-token"},
        json=[record.id, "missing-file-id"],
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["deleted_count"] == 1
    assert payload["failed_ids"] == ["missing-file-id"]
    assert not blob.exists()
    assert (await db_session.scalars(select(FileModel))).all() == []


async def _download_once(client: httpx.AsyncClient, file_id: str) -> None:
    response = await client.get(
        f"/api/v1/files/{file_id}/download",
        headers={"Authorization": "Bearer owner-token"},
    )
    assert response.status_code == 200, response.text


async def _statistics_count(db: AsyncSession, file_id: str) -> int:
    row = await db.get(FileStatistics, file_id)
    return 1 if row is not None else 0


@pytest.mark.asyncio
async def test_delete_file_with_statistics_after_real_download(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    """真实使用序列：先下载（生成 FileStatistics），再删除。

    回归点：``File.statistics`` 没有 cascade，而 ``FileStatistics.file_id``
    是主键外键；删行时 SQLAlchemy 会尝试把子行外键置 NULL 并抛
    AssertionError，导致「对象已删、行残留、接口 500」。
    """
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="downloaded-then-deleted"
    )
    await _download_once(api_client, record.id)
    assert await _statistics_count(db_session, record.id) == 1

    response = await api_client.delete(
        f"/api/v1/files/{record.id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 200, response.text
    assert not blob.exists()
    assert await db_session.get(FileModel, record.id) is None
    assert await _statistics_count(db_session, record.id) == 0


@pytest.mark.asyncio
async def test_batch_delete_mixed_with_downloaded_file(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
) -> None:
    """批删里混一条已下载过（有 FileStatistics）的文件，不应再 500。"""
    downloaded, downloaded_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-downloaded"
    )
    plain, plain_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-plain"
    )
    await _download_once(api_client, downloaded.id)
    assert await _statistics_count(db_session, downloaded.id) == 1

    response = await api_client.post(
        "/api/v1/files/batch-delete",
        headers={"Authorization": "Bearer owner-token"},
        json=[downloaded.id, plain.id],
    )

    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload == {"deleted_count": 2, "failed_ids": []}
    assert not downloaded_blob.exists() and not plain_blob.exists()
    assert await db_session.get(FileModel, downloaded.id) is None
    assert await db_session.get(FileModel, plain.id) is None
    assert await _statistics_count(db_session, downloaded.id) == 0


@pytest.mark.asyncio
async def test_batch_delete_isolates_row_failure(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """某一条硬删失败只进 failed_ids，不能整批回滚其它已清对象的行。"""
    from app.api.v1 import files as files_module

    broken, broken_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-broken"
    )
    healthy, healthy_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="batch-healthy"
    )
    broken_id = str(broken.id)
    healthy_id = str(healthy.id)

    original_delete_statistics = files_module._delete_statistics_row

    async def flaky_delete_statistics(db: AsyncSession, file: FileModel) -> None:
        if str(file.id) == broken_id:
            raise RuntimeError("模拟硬删失败")
        await original_delete_statistics(db, file)

    monkeypatch.setattr(
        files_module, "_delete_statistics_row", flaky_delete_statistics
    )

    response = await api_client.post(
        "/api/v1/files/batch-delete",
        headers={"Authorization": "Bearer owner-token"},
        json=[broken_id, healthy_id],
    )

    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload["deleted_count"] == 1
    assert payload["failed_ids"] == [broken_id]

    # 成功那条行与对象都消失；失败那条保留软删行（对象已清，生命周期任务可重试删行）。
    assert await db_session.get(FileModel, healthy_id) is None
    assert not healthy_blob.exists()
    retained = await db_session.get(FileModel, broken_id)
    assert retained is not None
    assert retained.deleted_at is not None
    assert not broken_blob.exists()


def _install_reference_after_check(
    monkeypatch: pytest.MonkeyPatch,
    db_session: AsyncSession,
    file_id: str,
    *,
    after_call: int = 0,
) -> None:
    """在第 ``after_call`` 次引用检查返回后插入一条任务引用，复现 TOCTOU 窗口。

    单删路径的检查顺序是：路由初检（0）→ 软删前复查（1）→ 删对象前复查（2）。
    """
    from app.api.v1 import files as files_module

    original = files_module._referenced_sources
    calls = 0

    async def racing_reference_check(
        db: AsyncSession, files: list[FileModel]
    ) -> dict[str, list[str]]:
        nonlocal calls
        result = await original(db, files)
        if calls == after_call:
            db.add(
                TaskInput(
                    task_id=f"race-task-{after_call}",
                    params={},
                    file_ids=[file_id],
                )
            )
            await db.commit()
        calls += 1
        return result

    monkeypatch.setattr(
        files_module, "_referenced_sources", racing_reference_check
    )


@pytest.mark.asyncio
async def test_delete_rechecks_reference_before_soft_delete(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """初检通过后、软删提交前插入引用 → 409 且零状态变更（文件仍可见）。"""
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="race-single"
    )
    record_id = str(record.id)
    _install_reference_after_check(
        monkeypatch, db_session, record_id, after_call=0
    )

    response = await api_client.delete(
        f"/api/v1/files/{record_id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["detected_at"] == "before_soft_delete"
    assert blob.exists(), "发现新引用时必须先保住对象字节"
    retained = await db_session.get(FileModel, record_id)
    assert retained is not None and retained.deleted_at is None, (
        "409 时软删必须尚未落库，否则文件已从列表/下载消失"
    )
    # 文件仍然可见、可下载：409 不能带来任何副作用。
    # rollback 会 expire 会话内的 ORM 对象（真实请求此时已结束），先恢复再走下载。
    await db_session.refresh(owner)
    await _download_once(api_client, record_id)
    # 引用与文件行都还在：没有留下悬挂引用。
    race_input = await db_session.scalar(
        select(TaskInput).where(TaskInput.task_id == "race-task-0")
    )
    assert race_input is not None
    assert record_id in race_input.file_ids


@pytest.mark.asyncio
async def test_delete_rechecks_reference_before_object_delete(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """软删提交后、删对象前插入引用 → 409，且对象字节必须仍在。

    顺序若改回「删对象 → 复查」，此用例会因 ``blob.exists()`` 失败：复查命中时
    字节已不可恢复，409 文案与事实相反。
    """
    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="race-before-object"
    )
    record_id = str(record.id)
    _install_reference_after_check(
        monkeypatch, db_session, record_id, after_call=1
    )

    response = await api_client.delete(
        f"/api/v1/files/{record_id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["detected_at"] == "before_object_delete"
    assert blob.exists(), "复查必须在删对象之前，否则字节已丢、只剩软删空壳"
    retained = await db_session.get(FileModel, record_id)
    assert retained is not None and retained.deleted_at is not None
    race_input = await db_session.scalar(
        select(TaskInput).where(TaskInput.task_id == "race-task-1")
    )
    assert race_input is not None
    assert record_id in race_input.file_ids


@pytest.mark.asyncio
async def test_batch_delete_rechecks_reference_inserted_after_initial_guard(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """批删同样在硬删前复查：被并发引用者进 failed_ids，另一条正常删除。"""
    racing, racing_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="race-batch"
    )
    healthy, healthy_blob = await _seed_file(
        db_session, tmp_path, project, owner, name="race-batch-ok"
    )
    racing_id = str(racing.id)
    healthy_id = str(healthy.id)
    _install_reference_after_check(
        monkeypatch, db_session, racing_id
    )

    response = await api_client.post(
        "/api/v1/files/batch-delete",
        headers={"Authorization": "Bearer owner-token"},
        json=[racing_id, healthy_id],
    )

    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload["deleted_count"] == 1
    assert payload["failed_ids"] == [racing_id]
    assert racing_blob.exists(), "发现新引用时必须先保住对象字节"
    retained = await db_session.get(FileModel, racing_id)
    assert retained is not None and retained.deleted_at is not None
    assert await db_session.get(FileModel, healthy_id) is None
    assert not healthy_blob.exists()


@pytest.mark.asyncio
async def test_delete_converts_hard_delete_integrity_error_to_409(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    owner: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """硬删阶段的外键错误必须是 409 + 保留软删，不能向用户抛 500。"""
    from app.api.v1 import files as files_module
    from sqlalchemy.exc import IntegrityError

    record, blob = await _seed_file(
        db_session, tmp_path, project, owner, name="fk-race"
    )
    record_id = str(record.id)

    async def raise_integrity_error(db: AsyncSession, file: FileModel) -> None:
        raise IntegrityError("DELETE FROM files", {}, Exception("simulated fk"))

    monkeypatch.setattr(
        files_module, "_delete_statistics_row", raise_integrity_error
    )

    response = await api_client.delete(
        f"/api/v1/files/{record_id}",
        headers={"Authorization": "Bearer owner-token"},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "foreign_key_reference"
    assert not blob.exists()
    retained = await db_session.get(FileModel, record_id)
    assert retained is not None and retained.deleted_at is not None


@pytest.mark.asyncio
async def test_batch_delete_rejects_more_than_limit(
    api_client: httpx.AsyncClient,
) -> None:
    """批删封顶 500 条，避免超长 SQL / 过多绑定参数。"""
    from app.api.v1.files import MAX_BATCH_DELETE_FILES

    response = await api_client.post(
        "/api/v1/files/batch-delete",
        headers={"Authorization": "Bearer owner-token"},
        json=[f"file-{index}" for index in range(MAX_BATCH_DELETE_FILES + 1)],
    )

    assert response.status_code == 422
    assert str(MAX_BATCH_DELETE_FILES) in response.json()["message"]


@pytest.mark.asyncio
async def test_batch_delete_rejects_duplicate_ids_over_limit(
    api_client: httpx.AsyncClient,
) -> None:
    """上限按请求体原始条数判断，重复 ID 不能去重后绕过。"""
    from app.api.v1.files import MAX_BATCH_DELETE_FILES

    response = await api_client.post(
        "/api/v1/files/batch-delete",
        headers={"Authorization": "Bearer owner-token"},
        json=[f"file-{MAX_BATCH_DELETE_FILES}"] * (MAX_BATCH_DELETE_FILES + 1),
    )

    assert response.status_code == 422
    assert str(MAX_BATCH_DELETE_FILES) in response.json()["message"]
