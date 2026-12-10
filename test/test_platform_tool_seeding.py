"""启动期平台工具 seeding 测试（app/services/platform_tool_seeding.py）。

覆盖任务要求的 4 个断言点：
1. 库里没有 active admin → 返回 skipped=["no-owner"] 且不抛异常、库无变化；
2. 有 admin → 建出全部缺失工具，再调一次 created 为空、工具数不变（幂等）；
3. 工具已存在但版本落后 → 走 UPDATE 还原，而不是重复 INSERT 新行；
4. SEED_PLATFORM_TOOLS_ON_STARTUP=False → 启动期不执行。
"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - 注册全部 ORM 模型，保证 create_all 建全表
from app.config import settings
from app.database.base import Base
from app.models.tools import Tool, ToolVersion
from app.models.users import User, UserRole, UserStatus
from app.services.platform_tool_seeding import (
    REQUIRED_TOOL_SLUGS,
    build_platform_tool_specs,
    seed_platform_tools,
    seed_platform_tools_on_startup,
)


# 显式列出扩展后应种出的全部 slug（防止 REQUIRED_TOOL_SLUGS 自身写错时测试自我印证）。
EXPECTED_TOOL_SLUGS = frozenset(
    {
        "lvpocket-pocket-prediction",
        "molp-pc-property-prediction",
        "msign-affinity-prediction",
        "pocket2mol-pocket-ligand-generation",
        "autodock-vina-docking",
        "boltz2-structure-prediction",
        "boltz2-affinity-prediction",
        "therapainter-peptide-prediction",
        "gromacs-md",
        "gmx-mmpbsa",
    }
)


@pytest_asyncio.fixture
async def seed_db(tmp_path):
    """文件型 SQLite 隔离库（同 test_artifact_gc.py 的做法，避免跨 loop 连接问题）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'seed.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        yield session, factory
    await engine.dispose()


async def _add_admin(db) -> User:
    user = User(
        email="seed-admin@example.com",
        password_hash="hashed",
        display_name="seed-admin",
        role=UserRole.ADMIN.value,
        status=UserStatus.ACTIVE.value,
    )
    db.add(user)
    await db.commit()
    return user


async def _count(db, model) -> int:
    return (await db.execute(select(func.count()).select_from(model))).scalar_one()


@pytest.mark.asyncio
async def test_no_admin_returns_skipped_without_raising(seed_db, monkeypatch):
    db, _factory = seed_db
    monkeypatch.setattr(settings, "AIDD_SYSTEM_USER_ID", None)

    before = await _count(db, Tool)
    assert before == 0

    result = await seed_platform_tools(db)
    await db.commit()

    assert result == {"created": [], "existing": [], "skipped": ["no-owner"]}
    assert await _count(db, Tool) == 0


@pytest.mark.asyncio
async def test_seeds_missing_tools_then_is_idempotent(seed_db, monkeypatch):
    db, _factory = seed_db
    monkeypatch.setattr(settings, "AIDD_SYSTEM_USER_ID", None)
    await _add_admin(db)

    # REQUIRED_TOOL_SLUGS 本身要等于这份显式清单（扩展后应为 10 个）。
    assert set(REQUIRED_TOOL_SLUGS) == EXPECTED_TOOL_SLUGS

    first = await seed_platform_tools(db)
    await db.commit()
    assert set(first["created"]) == EXPECTED_TOOL_SLUGS
    assert first["existing"] == []

    count_after_first = await _count(db, Tool)
    assert count_after_first == len(EXPECTED_TOOL_SLUGS)
    # 必备工具全部以 published 状态落库
    rows = (await db.execute(select(Tool.slug, Tool.status))).all()
    assert {slug for slug, _ in rows} == EXPECTED_TOOL_SLUGS
    assert all(status == "published" for _, status in rows)

    second = await seed_platform_tools(db)
    await db.commit()
    assert second["created"] == []
    assert set(second["existing"]) == EXPECTED_TOOL_SLUGS
    assert await _count(db, Tool) == count_after_first


@pytest.mark.asyncio
async def test_outdated_tool_is_updated_not_duplicated(seed_db, monkeypatch):
    db, _factory = seed_db
    monkeypatch.setattr(settings, "AIDD_SYSTEM_USER_ID", None)
    await _add_admin(db)
    await seed_platform_tools(db)
    await db.commit()

    slug = "msign-affinity-prediction"
    tool = (await db.execute(select(Tool).where(Tool.slug == slug))).scalar_one()
    version_id = tool.current_version_id
    version = (
        await db.execute(select(ToolVersion).where(ToolVersion.id == version_id))
    ).scalar_one()
    # 人为把版本与契约改旧，模拟「已存在但落后」的库
    version.version = "0.9.0"
    version.config = {"type": "legacy"}
    await db.commit()

    count_before = await _count(db, Tool)
    result = await seed_platform_tools(db)
    await db.commit()

    assert result["created"] == []
    assert slug in result["existing"]
    assert await _count(db, Tool) == count_before  # 没有新增行

    await db.refresh(version)
    assert version.version == "1.2.0"
    assert version.config.get("type") == "k8s_job"
    assert "tool_package_manifest" in version.config


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slug", "expected_version"),
    [
        ("autodock-vina-docking", "1.1.0"),
        # 20261127_01：镜像 1.1.0（蛋白-小分子复合物 MD + ProLIF/MDTraj 相互作用分析）
        ("gromacs-md", "1.1.0"),
        ("boltz2-affinity-prediction", "1.0.0"),
    ],
)
async def test_outdated_new_tool_is_updated_not_duplicated(
    seed_db, monkeypatch, slug, expected_version
):
    """新增工具（含 gromacs 多工具迁移中的一条）版本落后时也走原地 UPDATE。"""
    db, _factory = seed_db
    monkeypatch.setattr(settings, "AIDD_SYSTEM_USER_ID", None)
    await _add_admin(db)
    await seed_platform_tools(db)
    await db.commit()

    tool = (await db.execute(select(Tool).where(Tool.slug == slug))).scalar_one()
    version = (
        await db.execute(select(ToolVersion).where(ToolVersion.id == tool.current_version_id))
    ).scalar_one()
    version.version = "0.9.0"
    version.config = {"type": "legacy"}
    await db.commit()

    count_before = await _count(db, Tool)
    result = await seed_platform_tools(db)
    await db.commit()

    assert result["created"] == []
    assert slug in result["existing"]
    assert await _count(db, Tool) == count_before  # 没有新增行

    await db.refresh(version)
    assert version.version == expected_version
    assert version.config.get("type") == "k8s_job"
    assert "tool_package_manifest" in version.config


@pytest.mark.asyncio
async def test_startup_flag_false_skips_execution(seed_db, monkeypatch):
    db, factory = seed_db
    monkeypatch.setattr(settings, "AIDD_SYSTEM_USER_ID", None)
    monkeypatch.setattr(settings, "SEED_PLATFORM_TOOLS_ON_STARTUP", False)
    # 让启动入口若能跑到也会命中这个隔离库；断言不执行即无任何工具落库。
    monkeypatch.setattr("app.database.session.async_session_factory", factory)

    await _add_admin(db)

    result = await seed_platform_tools_on_startup()
    assert result is None
    assert await _count(db, Tool) == 0


def _load_molp_112_migration():
    migration_path = (
        Path(__file__).resolve().parents[1]
        / "apps" / "api"
        / "alembic"
        / "versions"
        / "20261202_01_molp_pc_smiles_header_image.py"
    )
    spec = importlib.util.spec_from_file_location("_molp_digest_guard", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_molp_digest(config: dict, digest: str) -> None:
    assert config["image"].endswith(f"@{digest}")
    manifest = config["tool_package_manifest"]
    for slot in ("primary", "fallback"):
        entry = manifest["runtime"]["artifacts"][slot]
        assert entry["image_digest"] == digest
        assert entry["image"].endswith(f"@{digest}")
    for variant in manifest.get("variants") or []:
        if variant.get("image"):
            assert variant["image"].endswith(f"@{digest}")


def test_seeded_molp_pc_pins_smiles_header_112_digest() -> None:
    module = _load_molp_112_migration()
    specs = {item.slug: item for item in build_platform_tool_specs()}
    tool_spec = specs[module.SLUG]
    config = tool_spec.config

    assert tool_spec.version == module.NEW_VERSION
    assert tool_spec.changelog == module.NEW_CHANGELOG
    _assert_molp_digest(config, module.NEW_DIGEST)
    assert module.OLD_DIGEST not in json.dumps(config)


def test_molp_pc_smiles_header_migration_round_trip(tmp_path) -> None:
    curr_mod = _load_molp_112_migration()
    db_path = tmp_path / "molp_mig.db"
    engine = sa.create_engine(f"sqlite:///{db_path}")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    seeded_config = {
        "image": f"10.202.2.228:30500/aidd/compute-molp-pc@{curr_mod.OLD_DIGEST}",
        "description": f"built from {curr_mod.OLD_DIGEST}",
        "tool_package_manifest": {
            "runtime": {
                "artifacts": {
                    "primary": {
                        "image": f"10.202.2.228:30500/aidd/compute-molp-pc@{curr_mod.OLD_DIGEST}",
                        "image_digest": curr_mod.OLD_DIGEST,
                    },
                    "fallback": {
                        "image": f"10.202.2.228:30500/aidd/compute-molp-pc@{curr_mod.OLD_DIGEST}",
                        "image_digest": curr_mod.OLD_DIGEST,
                    },
                }
            },
            "variants": [
                {
                    "name": "nvidia-cuda",
                    "image": f"10.202.2.228:30500/aidd/compute-molp-pc@{curr_mod.OLD_DIGEST}",
                }
            ],
        },
    }

    with engine.begin() as conn:
        conn.execute(
            sa.text("CREATE TABLE tools (id TEXT PRIMARY KEY, slug TEXT NOT NULL, current_version_id TEXT)")
        )
        conn.execute(
            sa.text(
                "CREATE TABLE tool_versions "
                "(id TEXT PRIMARY KEY, version TEXT, changelog TEXT, config TEXT, updated_at DATETIME)"
            )
        )
        conn.execute(
            sa.text("INSERT INTO tools (id, slug, current_version_id) VALUES ('t1', :slug, 'v1')"),
            {"slug": curr_mod.SLUG},
        )
        conn.execute(
            sa.text(
                "INSERT INTO tool_versions (id, version, changelog, config, updated_at) "
                "VALUES ('v1', :ver, :cl, :cfg, :now)"
            ),
            {
                "ver": curr_mod.PREV_VERSION,
                "cl": curr_mod.OLD_CHANGELOG,
                "cfg": json.dumps(seeded_config),
                "now": now,
            },
        )

        orig_op = curr_mod.op
        curr_mod.op = Operations(MigrationContext.configure(conn))
        try:
            curr_mod.upgrade()
            row_up = conn.execute(
                sa.text("SELECT version, changelog, config, updated_at FROM tool_versions WHERE id='v1'")
            ).one()
            config_up = json.loads(row_up[2])
            assert row_up[0] == curr_mod.NEW_VERSION
            assert row_up[1] == curr_mod.NEW_CHANGELOG
            _assert_molp_digest(config_up, curr_mod.NEW_DIGEST)
            assert config_up["description"] == f"built from {curr_mod.OLD_DIGEST}"

            # 幂等验证：二次 upgrade 不重复改写
            curr_mod.upgrade()
            row_up2 = conn.execute(
                sa.text("SELECT version, changelog, config, updated_at FROM tool_versions WHERE id='v1'")
            ).one()
            assert tuple(row_up2) == tuple(row_up)

            curr_mod.downgrade()
            row_down = conn.execute(
                sa.text("SELECT version, changelog, config FROM tool_versions WHERE id='v1'")
            ).one()
            config_down = json.loads(row_down[2])
            assert row_down[0] == curr_mod.PREV_VERSION
            assert row_down[1] == curr_mod.OLD_CHANGELOG
            _assert_molp_digest(config_down, curr_mod.OLD_DIGEST)
            assert config_down["description"] == f"built from {curr_mod.OLD_DIGEST}"
        finally:
            curr_mod.op = orig_op

    engine.dispose()


@pytest.mark.asyncio
async def test_newer_db_tool_version_is_not_downgraded(seed_db, monkeypatch):
    db, _factory = seed_db
    monkeypatch.setattr(settings, "AIDD_SYSTEM_USER_ID", None)
    await _add_admin(db)
    await seed_platform_tools(db)
    await db.commit()

    slug = "pocket2mol-pocket-ligand-generation"
    tool = (await db.execute(select(Tool).where(Tool.slug == slug))).scalar_one()
    version = (
        await db.execute(select(ToolVersion).where(ToolVersion.id == tool.current_version_id))
    ).scalar_one()

    newer_digest = f"sha256:{'9' * 64}"
    updated_config = json.loads(json.dumps(version.config))
    updated_config["image"] = f"10.202.2.228:30500/aidd/compute-pocket2mol@{newer_digest}"
    version.version = "9.9.9"
    version.changelog = "newer-branch-adaptor"
    version.config = updated_config
    await db.commit()

    count_before = await _count(db, Tool)
    result = await seed_platform_tools(db)
    await db.commit()

    assert result["created"] == []
    assert slug in result["existing"]
    assert await _count(db, Tool) == count_before

    await db.refresh(version)
    assert version.version == "9.9.9"
    assert version.changelog == "newer-branch-adaptor"
    assert version.config["image"].endswith(f"@{newer_digest}")


@pytest.mark.asyncio
async def test_newer_version_with_broken_legacy_config_is_still_repaired(seed_db, monkeypatch):
    db, _factory = seed_db
    monkeypatch.setattr(settings, "AIDD_SYSTEM_USER_ID", None)
    await _add_admin(db)
    await seed_platform_tools(db)
    await db.commit()

    slug = "molp-pc-property-prediction"
    tool = (await db.execute(select(Tool).where(Tool.slug == slug))).scalar_one()
    version = (
        await db.execute(select(ToolVersion).where(ToolVersion.id == tool.current_version_id))
    ).scalar_one()

    version.version = "9.9.9"
    version.config = {"type": "legacy"}
    await db.commit()

    result = await seed_platform_tools(db)
    await db.commit()

    assert slug in result["existing"]
    await db.refresh(version)
    assert version.version == "1.1.2"
    assert version.config.get("type") == "k8s_job"
    assert "tool_package_manifest" in version.config
