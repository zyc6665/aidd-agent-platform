"""Phase C 迁移 20261220_03：固定结构签名、归属账本与全链回归测试（SQLite）。"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = ROOT / "apps" / "api"
ALEMBIC_INI = BACKEND_ROOT / "alembic.ini"
MIGRATION_FILE = (
    BACKEND_ROOT / "alembic" / "versions" / "20261220_03_phase_c_platform.py"
)
REVISION = "20261220_03"
PREVIOUS_REVISION = "20261220_02"
BASELINE_REVISION = "20260624_01"
OWNERSHIP_TABLE = "arch_v2_table_ownership"
C_TABLES = (
    "analysis_specs",
    "analysis_attempts",
    "method_versions",
    "release_manifests",
    "project_memories",
    "memory_edges",
    "model_deployments",
    "model_routes",
    "sim_events",
    "sim_heads",
    "sim_impacts",
)


def _run_alembic(*args: str, db_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def _copy_db(template: Path, tmp_path: Path, name: str) -> Path:
    target = tmp_path / name
    shutil.copy2(template, target)
    return target


def _load_migration_module():
    spec = importlib.util.spec_from_file_location("phase_c_migration_fixture", MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def _columns(db_path: Path, table_name: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table_name}")')}
    finally:
        conn.close()


def _alembic_version(db_path: Path) -> str | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _ledger_rows(
    db_path: Path,
    target_revision: str = REVISION,
) -> list[tuple[str, str, str, str]] | None:
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if OWNERSHIP_TABLE not in tables:
            return None
        return sorted(
            conn.execute(
                f"SELECT revision, object_type, object_name, ownership "
                f"FROM {OWNERSHIP_TABLE} WHERE revision = ? "
                "ORDER BY object_type, object_name",
                (target_revision,),
            ).fetchall()
        )
    finally:
        conn.close()


def _snapshot(db_path: Path) -> dict[str, object]:
    conn = sqlite3.connect(db_path)
    try:
        schema = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        counts = {
            table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in tables
        }
        version = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        return {"schema": schema, "counts": counts, "version": version}
    finally:
        conn.close()


def _table_ddl(source_db: Path, table_name: str) -> str:
    conn = sqlite3.connect(source_db)
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        assert row is not None and row[0], table_name
        return row[0]
    finally:
        conn.close()


def _index_sqls(source_db: Path, table_name: str) -> list[str]:
    conn = sqlite3.connect(source_db)
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='index' AND tbl_name=? AND sql IS NOT NULL ORDER BY name",
                (table_name,),
            )
        ]
    finally:
        conn.close()


@pytest.fixture(scope="module")
def head_template(tmp_path_factory) -> Path:
    db_path = tmp_path_factory.mktemp("phase_c_head") / "head.db"
    result = _run_alembic("upgrade", "head", db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    return db_path


@pytest.fixture(scope="module")
def phase_b_template(head_template: Path, tmp_path_factory) -> Path:
    db_path = tmp_path_factory.mktemp("phase_c_phase_b") / "phase_b.db"
    shutil.copy2(head_template, db_path)
    result = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    assert _alembic_version(db_path) == PREVIOUS_REVISION
    return db_path


@pytest.fixture(scope="module")
def clean_template(phase_b_template: Path, tmp_path_factory) -> Path:
    """Phase B 状态且无归属账本（模拟没有 baseline 记录的干净迁移路径）。"""
    db_path = tmp_path_factory.mktemp("phase_c_clean") / "clean.db"
    shutil.copy2(phase_b_template, db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f'DROP TABLE IF EXISTS "{OWNERSHIP_TABLE}"')
        conn.commit()
    finally:
        conn.close()
    assert _ledger_rows(db_path) is None
    return db_path


def test_baseline_path_accepts_and_cleans_phase_c(
    head_template: Path,
    tmp_path: Path,
) -> None:
    head_like = _copy_db(head_template, tmp_path, "baseline_full.db")
    c_columns = {table_name: _columns(head_like, table_name) for table_name in C_TABLES}

    c_rows = _ledger_rows(head_like, REVISION)
    assert c_rows is not None
    assert len(c_rows) == len(C_TABLES) + 1
    c_objects = {(row[1], row[2]): row[3] for row in c_rows}
    for table_name in C_TABLES:
        assert c_objects[("table", table_name)] == "baseline"
    assert c_objects[("table", OWNERSHIP_TABLE)] == "baseline"

    baseline_rows = _ledger_rows(head_like, BASELINE_REVISION)
    assert baseline_rows is not None
    baseline_objects = {(row[1], row[2]): row[3] for row in baseline_rows}
    for table_name in C_TABLES:
        assert baseline_objects[("table", table_name)] == "baseline"
        for column_name in c_columns[table_name]:
            assert baseline_objects[("column", f"{table_name}.{column_name}")] == "baseline"

    downgrade = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=head_like)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    tables = _table_names(head_like)
    assert not set(C_TABLES) & tables
    assert OWNERSHIP_TABLE in tables
    assert _ledger_rows(head_like, REVISION) == []
    baseline_after = _ledger_rows(head_like, BASELINE_REVISION)
    assert baseline_after is not None
    baseline_objects_after = {(row[1], row[2]): row[3] for row in baseline_after}
    for table_name in C_TABLES:
        assert ("table", table_name) not in baseline_objects_after
        for column_name in c_columns[table_name]:
            assert ("column", f"{table_name}.{column_name}") not in baseline_objects_after
    assert baseline_objects_after[("table", "research_branches")] == "baseline"

    reupgrade = _run_alembic("upgrade", "head", db_path=head_like)
    assert reupgrade.returncode == 0, reupgrade.stderr or reupgrade.stdout
    assert set(C_TABLES) <= _table_names(head_like)
    re_rows = _ledger_rows(head_like, REVISION)
    assert re_rows is not None
    re_objects = {(row[1], row[2]): row[3] for row in re_rows}
    for table_name in C_TABLES:
        assert re_objects[("table", table_name)] == "migration"
    assert re_objects[("table", OWNERSHIP_TABLE)] == "baseline"
    assert _alembic_version(head_like) == "20261220_04"


def test_clean_migration_path_records_migration_and_downgrades(
    clean_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(clean_template, tmp_path, "clean.db")
    assert not set(C_TABLES) & _table_names(db_path)
    assert OWNERSHIP_TABLE not in _table_names(db_path)

    upgrade = _run_alembic("upgrade", "head", db_path=db_path)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert set(C_TABLES) <= _table_names(db_path)
    assert OWNERSHIP_TABLE in _table_names(db_path)
    c_rows = _ledger_rows(db_path, REVISION)
    assert c_rows is not None
    assert len(c_rows) == len(C_TABLES) + 1
    assert {row[3] for row in c_rows} == {"migration"}
    assert _alembic_version(db_path) == "20261220_04"

    downgrade = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert not set(C_TABLES) & _table_names(db_path)
    assert OWNERSHIP_TABLE not in _table_names(db_path)
    assert _alembic_version(db_path) == PREVIOUS_REVISION


def test_reupgrade_preserves_migration_ownership(
    clean_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(clean_template, tmp_path, "reupgrade.db")
    first = _run_alembic("upgrade", "head", db_path=db_path)
    assert first.returncode == 0, first.stderr or first.stdout
    ledger_before = _ledger_rows(db_path, REVISION)
    assert ledger_before is not None
    assert {row[3] for row in ledger_before} == {"migration"}

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (PREVIOUS_REVISION,)
        )
        conn.commit()
    finally:
        conn.close()

    second = _run_alembic("upgrade", "head", db_path=db_path)
    assert second.returncode == 0, second.stderr or second.stdout
    assert _ledger_rows(db_path, REVISION) == ledger_before

    downgrade = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert not set(C_TABLES) & _table_names(db_path)
    assert OWNERSHIP_TABLE not in _table_names(db_path)


def test_external_prebuilt_table_rejected_before_any_ddl(
    phase_b_template: Path,
    head_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(phase_b_template, tmp_path, "external_table.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(_table_ddl(head_template, "analysis_specs"))
        for index_sql in _index_sqls(head_template, "analysis_specs"):
            conn.execute(index_sql)
        conn.execute(
            "INSERT INTO analysis_specs "
            "(id, campaign_id, revision, branch_id, grant_ref, input_refs, "
            "code_ref, code_digest, image_digest, entrypoint_id, cpu_seconds, "
            "memory_mib, wall_seconds, output_mib, pids, network, input_mode, "
            "output_slot, output_schema_ref, checks, purpose, parent_analysis_ref, "
            "created_at, updated_at) "
            "VALUES ('spec-external', 'C1', 1, 'branch-1', NULL, '[]', "
            "'code-ref', 'code-digest', 'image-digest', 'entry-1', 0, 0, 0, 0, 0, "
            "'disabled', 'read_only', 'out', 'schema-ref', '[]', 'purpose', NULL, "
            "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        )
        conn.commit()
    finally:
        conn.close()
    before = _snapshot(db_path)

    result = _run_alembic("upgrade", "head", db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "外部预建" in output or "归属凭据" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == PREVIOUS_REVISION
    assert set(C_TABLES) & _table_names(db_path) == {"analysis_specs"}
    assert _ledger_rows(db_path, REVISION) == []


_FK_ON_RUNNER = r"""
import sqlalchemy.ext.asyncio as sa_async
from sqlalchemy import event

_orig = sa_async.async_engine_from_config


def _patched(*args, **kwargs):
    engine = _orig(*args, **kwargs)

    @event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


sa_async.async_engine_from_config = _patched

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

cfg = Config("alembic.ini")
command.upgrade(cfg, "head")
command.downgrade(cfg, "base")
command.upgrade(cfg, "head")
print("PHASE_C_FK_ON_OK")
"""


def test_sqlite_foreign_keys_on_full_chain(tmp_path: Path) -> None:
    db_path = tmp_path / "fk_on_chain.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    result = subprocess.run(
        [sys.executable, "-c", _FK_ON_RUNNER],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "PHASE_C_FK_ON_OK" in result.stdout
    assert _alembic_version(db_path) == "20261220_04"


def test_minimal_history_schema_without_users_upgrade_downgrade(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "minimal_no_users.db"
    conn = sqlite3.connect(db_path)
    try:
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
    finally:
        conn.close()

    upgrade = _run_alembic("upgrade", "head", db_path=db_path)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert set(C_TABLES) <= _table_names(db_path)
    assert _alembic_version(db_path) == "20261220_04"

    downgrade = _run_alembic("downgrade", "20261207_03", db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert not set(C_TABLES) & _table_names(db_path)
    assert "prediction_result" not in _table_names(db_path)


def test_phase_c_models_match_migration_expected_columns():
    from app.models import platform as models

    module = _load_migration_module()
    mapping = {
        models.AnalysisSpec: "analysis_specs",
        models.AnalysisAttempt: "analysis_attempts",
        models.MethodVersion: "method_versions",
        models.ReleaseManifest: "release_manifests",
        models.ProjectMemory: "project_memories",
        models.MemoryEdge: "memory_edges",
        models.ModelDeployment: "model_deployments",
        models.ModelRoute: "model_routes",
        models.SimEvent: "sim_events",
        models.SimHead: "sim_heads",
        models.SimImpact: "sim_impacts",
    }
    assert set(module.TABLE_NAMES) == set(mapping.values())
    for model, table_name in mapping.items():
        assert {column.name for column in model.__table__.columns} == set(
            module.EXPECTED_COLUMNS[table_name]
        )


def test_phase_c_asyncpg_text_and_json_normalization() -> None:
    import sqlalchemy as sa
    from sqlalchemy.dialects.postgresql import JSONB, asyncpg

    module = _load_migration_module()
    dialect = asyncpg.dialect()
    assert module._normalize_type(sa.Text(), dialect) == "TEXT"
    assert module._normalize_type(sa.String(), dialect) == "TEXT"
    assert module._normalize_type("TEXT", dialect) == "TEXT"
    assert module._normalize_type(sa.String(64), dialect) == "VARCHAR(64)"
    assert module._normalize_type(sa.JSON(), dialect) == "JSON"
    assert module._normalize_type(JSONB(), dialect) == "JSONB"
    assert module._normalize_type(sa.JSON(), dialect) != module._normalize_type(
        JSONB(), dialect
    )
    expected = module._expected_column_signature(
        module.MODEL_TABLES["analysis_specs"].c.purpose, dialect
    )
    reflected = module._reflected_column_signature(
        {
            "name": "purpose",
            "type": sa.Text(),
            "nullable": False,
            "default": None,
        },
        dialect,
    )
    assert expected == reflected
