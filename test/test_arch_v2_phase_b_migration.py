"""Phase B 迁移 20261220_02 完整结构签名与归属账本测试（SQLite）。

覆盖：
- baseline create_all 预建路径：升级记账 preexisting，回滚到 20261220_01 保留对象，
  继续 downgrade base 由 baseline 清空；
- 迁移创建路径：Phase A 状态缺失 7 表/扩展列/账本时升级创建并记账 migration，
  回滚到 20261220_01 删除迁移创建对象；
- 负例：research_branches.paused 错类型、缺唯一约束、错类型/nullable/default/index
  在 upgrade 与 downgrade 中均于任何 DDL/数据变动前报错；
- 无账本记录但对象存在时 downgrade 拒绝删除。
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = ROOT / "apps" / "api"
ALEMBIC_INI = BACKEND_ROOT / "alembic.ini"
REVISION = "20261220_02"
PREVIOUS_REVISION = "20261220_01"
OWNERSHIP_TABLE = "arch_v2_table_ownership"
NEW_TABLES = (
    "branch_dependencies",
    "agent_delegations",
    "agent_deliveries",
    "agent_waitpoints",
    "wait_members",
    "review_issues",
    "plan_deltas",
)
EXT_COLUMNS = ("controller", "paused", "required", "input_digest", "route_state")
ALL_TARGET_OBJECTS = {
    ("table", name) for name in NEW_TABLES
} | {("column", f"research_branches.{name}") for name in EXT_COLUMNS} | {
    ("table", OWNERSHIP_TABLE)
}

NEGATIVE_SCENARIOS = (
    "paused_text",
    "missing_unique",
    "wrong_type",
    "wrong_nullable",
    "wrong_default",
    "wrong_index",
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


def _ledger_rows(db_path: Path) -> list[tuple[str, str, str, str]] | None:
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
                f"FROM {OWNERSHIP_TABLE} ORDER BY object_type, object_name"
            ).fetchall()
        )
    finally:
        conn.close()


def _insert_sentinel_campaign(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO campaigns "
            "(id, project_id, owner_id, status, current_revision, event_seq, "
            "current_rec_id, created_at, updated_at) "
            "VALUES ('sentinel-campaign', 'sentinel-project', 'sentinel-user', "
            "'draft', 1, 0, NULL, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        )
        conn.commit()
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
        sentinel = (
            conn.execute(
                "SELECT COUNT(*) FROM campaigns WHERE id='sentinel-campaign'"
            ).fetchone()[0]
            if "campaigns" in tables
            else 0
        )
        return {
            "schema": schema,
            "counts": counts,
            "version": version,
            "sentinel": sentinel,
        }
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


def _mutated_ddl(scenario: str, table_ddl: str) -> str:
    if scenario == "paused_text":
        new_ddl, count = re.subn(
            r"paused BOOLEAN DEFAULT \(0\) NOT NULL", "paused TEXT", table_ddl
        )
        assert count == 1, table_ddl
        return new_ddl
    if scenario == "missing_unique":
        new_ddl, count = re.subn(
            r",\s*CONSTRAINT uq_agent_deliveries_campaign_task_digest UNIQUE \([^)]*\)",
            "",
            table_ddl,
        )
        assert count == 1, table_ddl
        return new_ddl
    if scenario == "wrong_type":
        new_ddl, count = re.subn(
            r"cost_bound INTEGER DEFAULT '0' NOT NULL",
            "cost_bound VARCHAR(32) DEFAULT '0' NOT NULL",
            table_ddl,
        )
        assert count == 1, table_ddl
        return new_ddl
    if scenario == "wrong_nullable":
        new_ddl, count = re.subn(
            r"kind VARCHAR\(64\) NOT NULL", "kind VARCHAR(64)", table_ddl
        )
        assert count == 1, table_ddl
        return new_ddl
    if scenario == "wrong_default":
        new_ddl, count = re.subn(
            r"status VARCHAR\(32\) DEFAULT 'open' NOT NULL",
            "status VARCHAR(32) DEFAULT 'closed' NOT NULL",
            table_ddl,
        )
        assert count == 1, table_ddl
        return new_ddl
    if scenario == "wrong_index":
        return table_ddl
    raise AssertionError(f"未知负例场景：{scenario}")


SCENARIO_TABLES = {
    "paused_text": "research_branches",
    "missing_unique": "agent_deliveries",
    "wrong_type": "plan_deltas",
    "wrong_nullable": "review_issues",
    "wrong_default": "review_issues",
    "wrong_index": "agent_deliveries",
}


def _apply_malformed_for_upgrade(
    db_path: Path,
    scenario: str,
    template_head: Path,
) -> None:
    """在 Phase A 状态（无 B 表/扩展列）上仅放一个结构错误的既有对象。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        if scenario == "paused_text":
            conn.execute('ALTER TABLE research_branches ADD COLUMN "paused" TEXT')
            conn.commit()
            return
        table_name = SCENARIO_TABLES[scenario]
        ddl = _mutated_ddl(scenario, _table_ddl(template_head, table_name))
        conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        conn.execute(ddl)
        if scenario != "wrong_index":
            for index_sql in _index_sqls(template_head, table_name):
                conn.execute(index_sql)
        conn.commit()
    finally:
        conn.close()


def _apply_malformed_for_downgrade(
    db_path: Path,
    scenario: str,
    template_head: Path,
) -> None:
    """在 head 状态上把某个目标对象改成结构错误形态。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        if scenario == "wrong_index":
            conn.execute('DROP INDEX IF EXISTS "ix_agent_deliveries_digest"')
            conn.commit()
            return
        table_name = SCENARIO_TABLES[scenario]
        ddl = _mutated_ddl(scenario, _table_ddl(template_head, table_name))
        conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        conn.execute(ddl)
        for index_sql in _index_sqls(template_head, table_name):
            conn.execute(index_sql)
        conn.commit()
    finally:
        conn.close()


def _remove_phase_b_objects(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        for table_name in (*NEW_TABLES, OWNERSHIP_TABLE):
            conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        columns = {row[1] for row in conn.execute("PRAGMA table_info(research_branches)")}
        for column_name in EXT_COLUMNS:
            if column_name in columns:
                conn.execute(
                    f'ALTER TABLE research_branches DROP COLUMN "{column_name}"'
                )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def head_template(tmp_path_factory) -> Path:
    db_path = tmp_path_factory.mktemp("phase_b_head") / "head.db"
    result = _run_alembic("upgrade", "head", db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    return db_path


@pytest.fixture(scope="module")
def phase_a_template(head_template: Path, tmp_path_factory) -> Path:
    """版本停在 20261220_01 且不含 B 表/扩展列/账本表的 Phase A 状态。"""
    db_path = tmp_path_factory.mktemp("phase_b_phase_a") / "phase_a.db"
    shutil.copy2(head_template, db_path)
    result = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    _remove_phase_b_objects(db_path)
    assert _alembic_version(db_path) == PREVIOUS_REVISION
    return db_path


def test_baseline_create_all_path_records_preexisting_and_preserves_on_downgrade(
    head_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(head_template, tmp_path, "baseline.db")
    ledger = _ledger_rows(db_path)
    assert ledger is not None
    assert len(ledger) == len(ALL_TARGET_OBJECTS)
    assert {(row[1], row[2]) for row in ledger} == ALL_TARGET_OBJECTS
    assert {row[3] for row in ledger} == {"preexisting"}

    downgrade_01 = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert downgrade_01.returncode == 0, downgrade_01.stderr or downgrade_01.stdout
    tables = _table_names(db_path)
    assert set(NEW_TABLES) <= tables
    assert OWNERSHIP_TABLE in tables
    assert set(EXT_COLUMNS) <= _columns(db_path, "research_branches")
    assert _ledger_rows(db_path) == []
    assert _alembic_version(db_path) == PREVIOUS_REVISION

    downgrade_base = _run_alembic("downgrade", "base", db_path=db_path)
    assert downgrade_base.returncode == 0, downgrade_base.stderr or downgrade_base.stdout
    remaining = _table_names(db_path)
    assert not (set(NEW_TABLES) | {OWNERSHIP_TABLE}) & remaining
    assert "campaigns" not in remaining
    assert "research_branches" not in remaining


def test_migration_creation_path_records_migration_and_cleans_on_downgrade(
    phase_a_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(phase_a_template, tmp_path, "creation.db")
    assert not (set(NEW_TABLES) | {OWNERSHIP_TABLE}) & _table_names(db_path)
    assert not set(EXT_COLUMNS) & _columns(db_path, "research_branches")

    upgrade = _run_alembic("upgrade", "head", db_path=db_path)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert set(NEW_TABLES) <= _table_names(db_path)
    assert OWNERSHIP_TABLE in _table_names(db_path)
    assert set(EXT_COLUMNS) <= _columns(db_path, "research_branches")
    ledger = _ledger_rows(db_path)
    assert ledger is not None
    assert len(ledger) == len(ALL_TARGET_OBJECTS)
    assert {(row[1], row[2]) for row in ledger} == ALL_TARGET_OBJECTS
    assert {row[3] for row in ledger} == {"migration"}
    assert _alembic_version(db_path) == REVISION

    downgrade = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    tables = _table_names(db_path)
    assert not (set(NEW_TABLES) | {OWNERSHIP_TABLE}) & tables
    assert not set(EXT_COLUMNS) & _columns(db_path, "research_branches")
    assert {"campaigns", "research_branches"} <= tables
    assert _alembic_version(db_path) == PREVIOUS_REVISION


@pytest.mark.parametrize("scenario", NEGATIVE_SCENARIOS)
def test_upgrade_rejects_malformed_structure_before_any_ddl(
    phase_a_template: Path,
    head_template: Path,
    tmp_path: Path,
    scenario: str,
) -> None:
    db_path = _copy_db(phase_a_template, tmp_path, f"upgrade_{scenario}.db")
    _apply_malformed_for_upgrade(db_path, scenario, head_template)
    _insert_sentinel_campaign(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("upgrade", "head", db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "结构签名" in output or "拒绝执行" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == PREVIOUS_REVISION
    assert OWNERSHIP_TABLE not in _table_names(db_path)
    if scenario == "paused_text":
        assert set(EXT_COLUMNS) & _columns(db_path, "research_branches") == {"paused"}
    else:
        assert not set(EXT_COLUMNS) & _columns(db_path, "research_branches")


@pytest.mark.parametrize("scenario", NEGATIVE_SCENARIOS)
def test_downgrade_rejects_malformed_structure_before_any_ddl(
    head_template: Path,
    tmp_path: Path,
    scenario: str,
) -> None:
    db_path = _copy_db(head_template, tmp_path, f"downgrade_{scenario}.db")
    _apply_malformed_for_downgrade(db_path, scenario, head_template)
    _insert_sentinel_campaign(db_path)
    ledger_before = _ledger_rows(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "结构签名" in output or "拒绝回滚" in output, output
    assert _snapshot(db_path) == before
    assert _ledger_rows(db_path) == ledger_before
    assert _alembic_version(db_path) == REVISION


def test_downgrade_rejects_objects_without_ledger_records(
    head_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(head_template, tmp_path, "no_ledger.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"DELETE FROM {OWNERSHIP_TABLE}")
        conn.commit()
    finally:
        conn.close()
    _insert_sentinel_campaign(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "归属账本" in output or "归属" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == REVISION
