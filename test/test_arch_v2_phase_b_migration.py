"""Phase B 迁移 20261220_02 完整结构签名与归属账本测试（SQLite）。

覆盖：
- 归属修正迁移 20261220_01a：为受管表写入 baseline 表/列归属行，downgrade 清理
  受管 baseline 行但保留账本表；
- baseline 预建路径：升级记账 baseline，回滚到 20261220_01a 保留对象，
  继续 downgrade base 由 baseline 清空；
- 迁移创建路径：Phase A 状态缺失 7 表/扩展列/账本时升级创建并记账 migration；
- 负例：research_branches.paused 错类型、缺唯一约束、错类型/nullable/default/index
  在 upgrade 与 downgrade 中均于任何 DDL/数据变动前报错；
- 无账本记录但对象存在时 downgrade 拒绝删除。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = ROOT / "apps" / "api"
ALEMBIC_INI = BACKEND_ROOT / "alembic.ini"
MIGRATION_FILE = (
    BACKEND_ROOT / "alembic" / "versions" / "20261220_02_phase_b_collaboration.py"
)
PHASE_A_REVISION = "20261220_01"
CORRECTION_REVISION = "20261220_01a"
REVISION = "20261220_02"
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
    "partial_index",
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


def _foreign_keys(db_path: Path, table_name: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return sorted(
            tuple(row)
            for row in conn.execute(f'PRAGMA foreign_key_list("{table_name}")')
        )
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
    if scenario in {"wrong_index", "partial_index"}:
        return table_ddl
    raise AssertionError(f"未知负例场景：{scenario}")


SCENARIO_TABLES = {
    "paused_text": "research_branches",
    "missing_unique": "agent_deliveries",
    "wrong_type": "plan_deltas",
    "wrong_nullable": "review_issues",
    "wrong_default": "review_issues",
    "wrong_index": "agent_deliveries",
    "partial_index": "agent_deliveries",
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
        if scenario == "partial_index":
            conn.execute(
                "CREATE INDEX ix_agent_deliveries_digest "
                "ON agent_deliveries (digest) WHERE 0"
            )
        elif scenario != "wrong_index":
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
        if scenario == "partial_index":
            conn.execute('DROP INDEX IF EXISTS "ix_agent_deliveries_digest"')
            conn.execute(
                "CREATE INDEX ix_agent_deliveries_digest "
                "ON agent_deliveries (digest) WHERE 0"
            )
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
    result = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    return db_path


@pytest.fixture(scope="module")
def phase_a_template(head_template: Path, tmp_path_factory) -> Path:
    """版本停在 Phase A（20261220_01）且不含 B 表/扩展列/账本表的 state。"""
    db_path = tmp_path_factory.mktemp("phase_b_phase_a") / "phase_a.db"
    shutil.copy2(head_template, db_path)
    result = _run_alembic("downgrade", PHASE_A_REVISION, db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    _remove_phase_b_objects(db_path)
    assert _alembic_version(db_path) == PHASE_A_REVISION
    return db_path


@pytest.fixture(scope="module")
def correction_template(phase_a_template: Path, tmp_path_factory) -> Path:
    """修正迁移 20261220_01a 已执行、但 B 尚未执行且扩展列缺失的状态。"""
    db_path = tmp_path_factory.mktemp("phase_b_correction") / "correction.db"
    shutil.copy2(phase_a_template, db_path)
    result = _run_alembic("upgrade", CORRECTION_REVISION, db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    assert _alembic_version(db_path) == CORRECTION_REVISION
    return db_path


@pytest.fixture(scope="module")
def correction_full_template(head_template: Path, tmp_path_factory) -> Path:
    """从 head 降级到修正迁移后状态：扩展列/B 表均已清理且账本无 B 表行。"""
    db_path = tmp_path_factory.mktemp("phase_b_correction_full") / "correction_full.db"
    shutil.copy2(head_template, db_path)
    result = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    assert _alembic_version(db_path) == CORRECTION_REVISION
    return db_path


def test_baseline_create_all_path_records_baseline_and_reupgrades(
    head_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(head_template, tmp_path, "baseline.db")
    ledger = _ledger_rows(db_path)
    assert ledger is not None
    assert len(ledger) == len(ALL_TARGET_OBJECTS)
    assert {(row[1], row[2]) for row in ledger} == ALL_TARGET_OBJECTS
    assert {row[3] for row in ledger} == {"baseline"}

    baseline_ledger = _ledger_rows(db_path, "20260624_01")
    assert baseline_ledger is not None
    baseline_objects = {(row[1], row[2]): row[3] for row in baseline_ledger}
    target_columns = {
        table_name: _columns(db_path, table_name) for table_name in NEW_TABLES
    }
    research_branch_columns = _columns(db_path, "research_branches")
    ownership_columns = _columns(db_path, OWNERSHIP_TABLE)
    for table_name in NEW_TABLES:
        assert baseline_objects[("table", table_name)] == "baseline"
        for column_name in target_columns[table_name]:
            assert (
                baseline_objects[("column", f"{table_name}.{column_name}")]
                == "baseline"
            )
    assert baseline_objects[("table", "research_branches")] == "baseline"
    for column_name in research_branch_columns:
        assert (
            baseline_objects[("column", f"research_branches.{column_name}")]
            == "baseline"
        )
    assert baseline_objects[("table", OWNERSHIP_TABLE)] == "baseline"
    for column_name in ownership_columns:
        assert (
            baseline_objects[("column", f"{OWNERSHIP_TABLE}.{column_name}")]
            == "baseline"
        )

    downgrade_01 = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert downgrade_01.returncode == 0, downgrade_01.stderr or downgrade_01.stdout
    tables = _table_names(db_path)
    assert not set(NEW_TABLES) & tables
    assert OWNERSHIP_TABLE in tables
    assert set(EXT_COLUMNS) <= _columns(db_path, "research_branches")
    assert _ledger_rows(db_path) == []
    baseline_after = _ledger_rows(db_path, "20260624_01")
    assert baseline_after is not None
    baseline_objects_after = {
        (row[1], row[2]): row[3] for row in baseline_after
    }
    for table_name in NEW_TABLES:
        assert ("table", table_name) not in baseline_objects_after
        for column_name in target_columns[table_name]:
            assert (
                ("column", f"{table_name}.{column_name}")
                not in baseline_objects_after
            )
    assert baseline_objects_after[("table", "research_branches")] == "baseline"
    for column_name in research_branch_columns:
        assert (
            baseline_objects_after[("column", f"research_branches.{column_name}")]
            == "baseline"
        )
    assert baseline_objects_after[("table", OWNERSHIP_TABLE)] == "baseline"
    assert _alembic_version(db_path) == CORRECTION_REVISION

    reupgrade = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert reupgrade.returncode == 0, reupgrade.stderr or reupgrade.stdout
    assert set(NEW_TABLES) <= _table_names(db_path)
    assert set(EXT_COLUMNS) <= _columns(db_path, "research_branches")
    b_rows = _ledger_rows(db_path)
    assert b_rows is not None
    b_objects = {(row[1], row[2]): row[3] for row in b_rows}
    for table_name in NEW_TABLES:
        assert b_objects[("table", table_name)] == "migration"
    for column_name in EXT_COLUMNS:
        assert (
            b_objects[("column", f"research_branches.{column_name}")]
            == "baseline"
        )
    assert b_objects[("table", OWNERSHIP_TABLE)] == "baseline"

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

    upgrade = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert set(NEW_TABLES) <= _table_names(db_path)
    assert OWNERSHIP_TABLE in _table_names(db_path)
    assert set(EXT_COLUMNS) <= _columns(db_path, "research_branches")
    ledger = _ledger_rows(db_path)
    assert ledger is not None
    assert len(ledger) == len(ALL_TARGET_OBJECTS)
    assert {(row[1], row[2]) for row in ledger} == ALL_TARGET_OBJECTS
    b_objects = {(row[1], row[2]): row[3] for row in ledger}
    for table_name in NEW_TABLES:
        assert b_objects[("table", table_name)] == "migration"
    for column_name in EXT_COLUMNS:
        assert (
            b_objects[("column", f"research_branches.{column_name}")]
            == "migration"
        )
    assert b_objects[("table", OWNERSHIP_TABLE)] == "baseline"
    assert _alembic_version(db_path) == REVISION

    downgrade = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    tables = _table_names(db_path)
    assert not set(NEW_TABLES) & tables
    assert OWNERSHIP_TABLE in tables
    assert not set(EXT_COLUMNS) & _columns(db_path, "research_branches")
    assert {"campaigns", "research_branches"} <= tables
    assert _alembic_version(db_path) == CORRECTION_REVISION

    downgrade_a = _run_alembic("downgrade", PHASE_A_REVISION, db_path=db_path)
    assert downgrade_a.returncode == 0, downgrade_a.stderr or downgrade_a.stdout
    assert _alembic_version(db_path) == PHASE_A_REVISION
    assert _ledger_rows(db_path, "20260624_01") == []
    assert OWNERSHIP_TABLE in _table_names(db_path)


@pytest.mark.parametrize("scenario", NEGATIVE_SCENARIOS)
def test_upgrade_rejects_malformed_structure_before_any_ddl(
    correction_template: Path,
    head_template: Path,
    tmp_path: Path,
    scenario: str,
) -> None:
    db_path = _copy_db(correction_template, tmp_path, f"upgrade_{scenario}.db")
    _apply_malformed_for_upgrade(db_path, scenario, head_template)
    _insert_sentinel_campaign(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "结构签名" in output or "拒绝执行" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == CORRECTION_REVISION
    assert OWNERSHIP_TABLE in _table_names(db_path)
    assert _ledger_rows(db_path) == []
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

    result = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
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

    result = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "归属账本" in output or "归属" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == REVISION


def _load_migration_module():
    spec = importlib.util.spec_from_file_location("phase_b_migration_fixture", MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _FakePGInspector:
    """仅实现迁移读取接口的 PG 反射替身；get_columns 不提供 primary_key 键。"""

    def __init__(self, signature: dict, *, pk_columns: list[str] | None = None) -> None:
        self.signature = signature
        self.pk_columns = (
            pk_columns if pk_columns is not None else list(signature["primary_key"])
        )
        self.bind = None

    @staticmethod
    def _pg_type(type_name: str) -> str:
        return {
            "DATETIME": "TIMESTAMP WITHOUT TIME ZONE",
        }.get(type_name, type_name)

    def get_columns(self, table_name: str) -> list[dict]:
        columns = []
        for name, column in self.signature["columns"].items():
            raw_default = column["server_default"]
            if raw_default is not None:
                if column["type"] == "JSONB" or column["type"] == "JSON":
                    raw_default = f"'{raw_default}'::jsonb"
                elif column["type"] == "INTEGER":
                    raw_default = f"'{raw_default}'::integer"
                elif column["type"].startswith("VARCHAR"):
                    raw_default = f"'{raw_default}'::character varying"
            columns.append(
                {
                    "name": name,
                    "type": self._pg_type(column["type"]),
                    "nullable": column["nullable"],
                    "default": raw_default,
                }
            )
        return columns

    def get_pk_constraint(self, table_name: str) -> dict:
        return {"constrained_columns": list(self.pk_columns), "name": None}

    def get_unique_constraints(self, table_name: str) -> list[dict]:
        return [
            {"name": name, "column_names": list(columns)}
            for name, columns in self.signature["unique_constraints"]
        ]

    def get_indexes(self, table_name: str) -> list[dict]:
        return [
            {
                "name": name,
                "column_names": list(columns),
                "unique": unique,
                "dialect_options": {},
            }
            for name, columns, unique, details in self.signature["indexes"]
            if not details
        ]

    def get_foreign_keys(self, table_name: str) -> list[dict]:
        return [
            {
                "constrained_columns": list(local_columns),
                "referred_table": referred_table,
                "referred_columns": list(referred_columns),
                "options": {"ondelete": ondelete},
            }
            for local_columns, referred_table, referred_columns, ondelete in self.signature[
                "foreign_keys"
            ]
        ]


def test_pg_dialect_expected_signature_pk_and_json_types() -> None:
    from sqlalchemy.dialects import postgresql, sqlite

    module = _load_migration_module()
    pg = postgresql.dialect()
    lite = sqlite.dialect()
    pg_expected = module._expected_table_signature(
        module.MODEL_TABLES["agent_deliveries"], pg
    )
    lite_expected = module._expected_table_signature(
        module.MODEL_TABLES["agent_deliveries"], lite
    )
    assert pg_expected["primary_key"] == ("id",)
    assert pg_expected["columns"]["payload"]["type"] == "JSONB"
    assert lite_expected["primary_key"] == ("id",)
    assert lite_expected["columns"]["payload"]["type"] == "JSON"

    pg_actual = module._reflected_table_signature(
        _FakePGInspector(pg_expected), "agent_deliveries", pg
    )
    assert module._diff_table_signatures(pg_expected, pg_actual) == []

    bad_pk_actual = module._reflected_table_signature(
        _FakePGInspector(pg_expected, pk_columns=["wrong"]),
        "agent_deliveries",
        pg,
    )
    pk_diffs = module._diff_table_signatures(pg_expected, bad_pk_actual)
    assert any("主键不一致" in diff for diff in pk_diffs), pk_diffs

    expected_pk_order = {
        "columns": {},
        "primary_key": ("a", "b"),
        "unique_constraints": set(),
        "indexes": set(),
        "foreign_keys": set(),
    }
    actual_pk_order = {
        "columns": {},
        "primary_key": ("b", "a"),
        "unique_constraints": set(),
        "indexes": set(),
        "foreign_keys": set(),
    }
    assert any(
        "主键不一致" in diff
        for diff in module._diff_table_signatures(expected_pk_order, actual_pk_order)
    )

    class _PartialIndexInspector(_FakePGInspector):
        def get_indexes(self, table_name: str) -> list[dict]:
            indexes = super().get_indexes(table_name)
            if indexes:
                indexes[0] = {
                    **indexes[0],
                    "dialect_options": {"postgresql_where": "digest IS NOT NULL"},
                }
            return indexes

    partial_actual = module._reflected_table_signature(
        _PartialIndexInspector(pg_expected), "agent_deliveries", pg
    )
    partial_diffs = module._diff_table_signatures(pg_expected, partial_actual)
    assert any("索引" in diff for diff in partial_diffs), partial_diffs


def test_reupgrade_preserves_migration_ownership_and_cleans_all(
    phase_a_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(phase_a_template, tmp_path, "reupgrade.db")
    first = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert first.returncode == 0, first.stderr or first.stdout
    ledger_before = _ledger_rows(db_path)
    assert ledger_before is not None
    first_objects = {(row[1], row[2]): row[3] for row in ledger_before}
    for table_name in NEW_TABLES:
        assert first_objects[("table", table_name)] == "migration"
    for column_name in EXT_COLUMNS:
        assert (
            first_objects[("column", f"research_branches.{column_name}")]
            == "migration"
        )
    assert first_objects[("table", OWNERSHIP_TABLE)] == "baseline"

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (CORRECTION_REVISION,)
        )
        conn.commit()
    finally:
        conn.close()

    second = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert second.returncode == 0, second.stderr or second.stdout
    assert _ledger_rows(db_path) == ledger_before

    downgrade = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    tables = _table_names(db_path)
    assert not set(NEW_TABLES) & tables
    assert OWNERSHIP_TABLE in tables
    assert not set(EXT_COLUMNS) & _columns(db_path, "research_branches")


def _install_matching_delivery_table(db_path: Path, template_head: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(_table_ddl(template_head, "agent_deliveries"))
        for index_sql in _index_sqls(template_head, "agent_deliveries"):
            conn.execute(index_sql)
        conn.commit()
    finally:
        conn.close()


def test_upgrade_rejects_external_matching_table_after_correction(
    correction_template: Path,
    head_template: Path,
    tmp_path: Path,
) -> None:
    # 修正迁移已执行后（账本无该表 baseline 行）外部再建同名匹配表，B 必须拒绝
    db_path = _copy_db(correction_template, tmp_path, "external_upgrade.db")
    _install_matching_delivery_table(db_path, head_template)
    _insert_sentinel_campaign(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "外部" in output or "预建" in output or "归属凭据" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == CORRECTION_REVISION
    assert OWNERSHIP_TABLE in _table_names(db_path)
    assert _ledger_rows(db_path) == []
    assert set(NEW_TABLES) & _table_names(db_path) == {"agent_deliveries"}


def test_downgrade_rejects_external_matching_table_after_correction(
    correction_template: Path,
    head_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(correction_template, tmp_path, "external_downgrade.db")
    _install_matching_delivery_table(db_path, head_template)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (REVISION,)
        )
        conn.commit()
    finally:
        conn.close()
    _insert_sentinel_campaign(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert (
        "归属账本" in output
        or "无法证明" in output
        or "外部预建" in output
        or "归属凭据" in output
    ), output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == REVISION
    assert set(NEW_TABLES) & _table_names(db_path) == {"agent_deliveries"}


_FK_ON_RUNNER = r"""
import json
import sys

import sqlalchemy.ext.asyncio as sa_async
from sqlalchemy import event

_orig_async_engine_from_config = sa_async.async_engine_from_config
ddl_log = []


def _patched_async_engine_from_config(*args, **kwargs):
    engine = _orig_async_engine_from_config(*args, **kwargs)

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_ddl(
        conn, cursor, statement, parameters, context, executemany
    ):
        upper = statement.lstrip().upper()
        if upper.startswith(("DROP TABLE", "ALTER TABLE", "CREATE TABLE")):
            ddl_log.append(" ".join(statement.split()))

    return engine


sa_async.async_engine_from_config = _patched_async_engine_from_config

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

cfg = Config("alembic.ini")
for step in sys.argv[1:]:
    action, target = step.split(":", 1)
    if action == "upgrade":
        command.upgrade(cfg, target)
    elif action == "downgrade":
        command.downgrade(cfg, target)
    else:
        raise SystemExit(f"unknown action: {action}")
print("DDL_LOG=" + json.dumps(ddl_log, ensure_ascii=False))
"""


def test_sqlite_foreign_keys_on_full_chain_and_downgrade_order(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fk_on_chain.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _FK_ON_RUNNER,
            f"upgrade:{REVISION}",
            "downgrade:base",
            f"upgrade:{REVISION}",
        ],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    log_lines = [
        line for line in result.stdout.splitlines() if line.startswith("DDL_LOG=")
    ]
    assert log_lines, result.stdout
    ddl_log = json.loads(log_lines[-1][len("DDL_LOG=") :])
    dropped_tables = []
    for statement in ddl_log:
        match = re.match(
            r'DROP TABLE(?:\s+IF EXISTS)?\s+"?([A-Za-z0-9_]+)"?',
            statement,
            re.IGNORECASE,
        )
        if match:
            dropped_tables.append(match.group(1))
    expected_drop_order = [
        "plan_deltas",
        "review_issues",
        "wait_members",
        "agent_waitpoints",
        "agent_deliveries",
        "agent_delegations",
        "branch_dependencies",
    ]
    positions = [dropped_tables.index(name) for name in expected_drop_order]
    assert positions == sorted(positions), dropped_tables
    assert max(positions) < dropped_tables.index("research_branches")


def test_phase_b_models_persistence_round_trip(tmp_path: Path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    import app.models  # noqa: F401  注册全部模型
    from app.database.base import Base
    from app.models.collaboration import (
        AgentDelegation,
        AgentDelivery,
        AgentWaitpoint,
        PlanDelta,
        ReviewIssue,
        WaitMember,
    )

    engine = create_engine(f"sqlite:///{(tmp_path / 'roundtrip.db').as_posix()}")
    Base.metadata.create_all(engine)
    deadline = datetime(2027, 1, 20, 8, 0, 0)

    with Session(engine) as session:
        delegation = AgentDelegation(
            campaign_id="C1",
            delegation_key="dk-1",
            attempt=2,
            question_digest="q-digest",
            input_digest="i-digest",
            revision=3,
            cycle=2,
            branch_id="branch-1",
            control_epoch=4,
            source_turn="T1",
            target_thread=None,
            role="reviewer",
            role_version="r3",
            scope_ref="scope:review",
            deliverable="ReviewReport@1",
            deadline=deadline,
            question="哪些入选理由无法回到本轮证据？",
            input_refs=["evidence:E1"],
            allowed_actions=["read", "report"],
            grant_ref="G1",
            state="pending",
        )
        delivery = AgentDelivery(
            campaign_id="C1",
            task="task-1",
            digest="delivery-digest",
            source_epoch=2,
            snapshot_ref="snapshot-1",
            usable=False,
            reason="过期材料",
            payload={"keys": ["row-1", "row-2"]},
        )
        waitpoint = AgentWaitpoint(
            campaign_id="C1",
            thread_id="TH1",
            turn="T1",
            generation=1,
            policy="quorum",
            quorum=2,
            state="waiting",
        )
        session.add_all([delegation, delivery, waitpoint])
        session.flush()
        member = WaitMember(
            waitpoint_id=waitpoint.id,
            task="task-1",
            required=True,
            state="pending",
        )
        issue = ReviewIssue(
            campaign_id="C1",
            recommendation_id="R1",
            recommendation_version=2,
            evidence_snapshot_id="ES1",
            candidate_ref="candidate-1",
            kind="value_conflict",
            blocking_scope="route.optimize",
            reason="原始值冲突需重算",
            filed_by="reviewer-1",
            refs=["evidence:E1"],
            status="open",
        )
        delta = PlanDelta(
            campaign_id="C1",
            base_revision=1,
            cycle=2,
            affected=["branch-a"],
            reuse_refs=["evidence:E1"],
            invalidated_refs=["evidence:E2"],
            cost_bound=3,
            decision="proposed",
            plan_digest="plan-digest-1",
            gaps=["缺失关键证据"],
            decision_impact="若结果不同将改选候选",
            stop_conditions=["预算不足停止"],
            alternative_method_refs=["method-2"],
            authorization_ref="G1",
        )
        session.add_all([member, issue, delta])
        session.commit()
        delegation_id = delegation.id
        delivery_id = delivery.id
        waitpoint_id = waitpoint.id
        issue_id = issue.id
        delta_id = delta.id

    with Session(engine) as session:
        read_delegation = session.get(AgentDelegation, delegation_id)
        assert read_delegation is not None
        assert read_delegation.question_digest == "q-digest"
        assert read_delegation.input_digest == "i-digest"
        assert read_delegation.revision == 3
        assert read_delegation.cycle == 2
        assert read_delegation.branch_id == "branch-1"
        assert read_delegation.control_epoch == 4
        assert read_delegation.target_thread is None
        assert read_delegation.deadline == deadline
        assert read_delegation.input_refs == ["evidence:E1"]
        assert read_delegation.allowed_actions == ["read", "report"]

        read_delivery = session.get(AgentDelivery, delivery_id)
        assert read_delivery is not None
        assert read_delivery.payload == {"keys": ["row-1", "row-2"]}
        assert read_delivery.usable is False
        assert read_delivery.reason == "过期材料"

        read_waitpoint = session.get(AgentWaitpoint, waitpoint_id)
        assert read_waitpoint is not None
        assert read_waitpoint.quorum == 2
        read_members = (
            session.query(WaitMember)
            .filter(WaitMember.waitpoint_id == waitpoint_id)
            .all()
        )
        assert len(read_members) == 1
        assert read_members[0].task == "task-1"
        assert read_members[0].required is True

        read_issue = session.get(ReviewIssue, issue_id)
        assert read_issue is not None
        assert read_issue.recommendation_version == 2
        assert read_issue.evidence_snapshot_id == "ES1"
        assert read_issue.reason == "原始值冲突需重算"
        assert read_issue.filed_by == "reviewer-1"
        assert read_issue.refs == ["evidence:E1"]

        read_delta = session.get(PlanDelta, delta_id)
        assert read_delta is not None
        assert read_delta.gaps == ["缺失关键证据"]
        assert read_delta.decision_impact == "若结果不同将改选候选"
        assert read_delta.stop_conditions == ["预算不足停止"]
        assert read_delta.alternative_method_refs == ["method-2"]
        assert read_delta.authorization_ref == "G1"
        assert read_delta.invalidated_refs == ["evidence:E2"]


def _create_external_complete_schema_with_data(db_path: Path) -> None:
    """直接用 Base.metadata.create_all 建完整 ORM schema 并写入 B 表数据。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    import app.models  # noqa: F401  注册全部模型
    from app.database.base import Base
    from app.models.collaboration import AgentDelivery, PlanDelta

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            AgentDelivery(
                campaign_id="external-campaign",
                task="external-task",
                digest="external-digest",
                source_epoch=1,
                usable=True,
                payload={"external": True},
            )
        )
        session.add(
            PlanDelta(
                campaign_id="external-campaign",
                base_revision=1,
                cycle=1,
                affected=["external-branch"],
                cost_bound=5,
                plan_digest="external-plan",
            )
        )
        session.commit()
    engine.dispose()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS alembic_version "
            "(version_num VARCHAR(32) NOT NULL)"
        )
        conn.execute("DELETE FROM alembic_version")
        conn.execute(
            "INSERT INTO alembic_version (version_num) VALUES (?)",
            (CORRECTION_REVISION,),
        )
        conn.commit()
    finally:
        conn.close()


def _external_data_snapshot(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        deliveries = conn.execute(
            "SELECT id, campaign_id, task, digest, payload FROM agent_deliveries "
            "ORDER BY id"
        ).fetchall()
        deltas = conn.execute(
            "SELECT id, campaign_id, base_revision, cycle, plan_digest "
            "FROM plan_deltas ORDER BY id"
        ).fetchall()
        return deliveries + deltas
    finally:
        conn.close()


def test_external_complete_schema_with_data_rejected_without_ddl(
    correction_full_template: Path,
    tmp_path: Path,
) -> None:
    # 修正迁移已执行（B 表无 baseline/本 revision 记录）后，外部完整 ORM schema
    # 预建 B 表并写入数据；B 升级/降级均必须在任何 DDL 前拒绝且数据不变。
    db_path = _copy_db(correction_full_template, tmp_path, "external_complete.db")
    _create_external_complete_schema_with_data(db_path)
    before = _snapshot(db_path)
    data_before = _external_data_snapshot(db_path)
    assert len(data_before) == 2

    upgrade = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert upgrade.returncode != 0, upgrade.stdout
    output = upgrade.stdout + upgrade.stderr
    assert "外部预建" in output or "无 baseline" in output or "归属凭据" in output, output
    assert _snapshot(db_path) == before
    assert _external_data_snapshot(db_path) == data_before
    assert _alembic_version(db_path) == CORRECTION_REVISION

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (REVISION,)
        )
        conn.commit()
    finally:
        conn.close()
    before_downgrade = _snapshot(db_path)
    downgrade = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert downgrade.returncode != 0, downgrade.stdout
    output = downgrade.stdout + downgrade.stderr
    assert "归属账本" in output or "无法证明" in output, output
    assert _snapshot(db_path) == before_downgrade
    assert _external_data_snapshot(db_path) == data_before
    assert _alembic_version(db_path) == REVISION


def _install_extension_columns_without_ledger(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            'ALTER TABLE research_branches ADD COLUMN "controller" VARCHAR(64)'
        )
        conn.execute(
            'ALTER TABLE research_branches ADD COLUMN "paused" '
            "BOOLEAN NOT NULL DEFAULT 0"
        )
        conn.execute(
            'ALTER TABLE research_branches ADD COLUMN "required" '
            "BOOLEAN NOT NULL DEFAULT 0"
        )
        conn.execute(
            'ALTER TABLE research_branches ADD COLUMN "input_digest" VARCHAR(128)'
        )
        conn.execute(
            'ALTER TABLE research_branches ADD COLUMN "route_state" '
            "JSON NOT NULL DEFAULT '{}'"
        )
        conn.commit()
    finally:
        conn.close()


def test_external_extension_columns_without_baseline_ledger_rejected(
    correction_template: Path,
    tmp_path: Path,
) -> None:
    # correction 在扩展列缺失时已执行（基线列行不含扩展列），随后外部新增扩展列
    db_path = _copy_db(correction_template, tmp_path, "external_extensions.db")
    _install_extension_columns_without_ledger(db_path)
    _insert_sentinel_campaign(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "外部预建" in output or "归属凭据" in output or "无 baseline" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == CORRECTION_REVISION
    assert OWNERSHIP_TABLE in _table_names(db_path)
    assert _ledger_rows(db_path) == []
    assert not set(NEW_TABLES) & _table_names(db_path)


_UNRELATED_MODEL_RUNNER = r"""
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from app.database.base import Base
import app.models  # noqa: F401

cfg = Config("alembic.ini")
command.upgrade(cfg, "20261220_01a")
sa.Table(
    "_unrelated_unmigrated_test_table",
    Base.metadata,
    sa.Column("id", sa.String(36), primary_key=True),
)
command.upgrade(cfg, "20261220_02")
command.downgrade(cfg, "20261220_01a")
command.upgrade(cfg, "20261220_02")
print("UNRELATED_MODEL_OK")
"""


def test_unrelated_live_metadata_model_does_not_break_phase_b_migration(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "unrelated_model.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    result = subprocess.run(
        [sys.executable, "-c", _UNRELATED_MODEL_RUNNER],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "UNRELATED_MODEL_OK" in result.stdout
    assert _alembic_version(db_path) == REVISION


def test_minimal_history_schema_without_users_upgrade_and_downgrade(
    tmp_path: Path,
) -> None:
    """最小历史 schema（无 users 表）下 B 升降级与 batch 删列不因 FK 反射失败。"""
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

    upgrade_a = _run_alembic("upgrade", "20261220_01", db_path=db_path)
    assert upgrade_a.returncode == 0, upgrade_a.stderr or upgrade_a.stdout
    fk_before = _foreign_keys(db_path, "research_branches")
    assert fk_before, "research_branches 应有外键 campaigns.id"

    upgrade = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    tables = _table_names(db_path)
    assert "prediction_result" in tables
    assert "research_branches" in tables
    assert set(EXT_COLUMNS) <= _columns(db_path, "research_branches")

    downgrade_b = _run_alembic("downgrade", CORRECTION_REVISION, db_path=db_path)
    assert downgrade_b.returncode == 0, downgrade_b.stderr or downgrade_b.stdout
    assert _alembic_version(db_path) == CORRECTION_REVISION
    assert "research_branches" in _table_names(db_path)
    assert not set(EXT_COLUMNS) & _columns(db_path, "research_branches")
    assert _foreign_keys(db_path, "research_branches") == fk_before

    downgrade_history = _run_alembic("downgrade", "20261207_03", db_path=db_path)
    assert downgrade_history.returncode == 0, (
        downgrade_history.stderr or downgrade_history.stdout
    )
    assert "prediction_result" not in _table_names(db_path)


def test_correction_downgrade_clears_managed_baseline_rows(
    head_template: Path,
    tmp_path: Path,
) -> None:
    db_path = _copy_db(head_template, tmp_path, "correction_cleanup.db")
    downgrade = _run_alembic("downgrade", PHASE_A_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert _alembic_version(db_path) == PHASE_A_REVISION
    assert _ledger_rows(db_path, "20260624_01") == []
    assert OWNERSHIP_TABLE in _table_names(db_path)
    assert "research_branches" in _table_names(db_path)

    upgrade_correction = _run_alembic(
        "upgrade", CORRECTION_REVISION, db_path=db_path
    )
    assert upgrade_correction.returncode == 0, (
        upgrade_correction.stderr or upgrade_correction.stdout
    )
    baseline_rows = _ledger_rows(db_path, "20260624_01")
    assert baseline_rows is not None
    baseline_objects = {(row[1], row[2]): row[3] for row in baseline_rows}
    assert baseline_objects[("table", "research_branches")] == "baseline"
    for column_name in _columns(db_path, "research_branches"):
        assert (
            baseline_objects[("column", f"research_branches.{column_name}")]
            == "baseline"
        )


def test_missing_single_column_credential_rejects_upgrade(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "missing_column_credential.db"
    upgrade_a = _run_alembic(
        "upgrade", CORRECTION_REVISION, db_path=db_path
    )
    assert upgrade_a.returncode == 0, upgrade_a.stderr or upgrade_a.stdout
    baseline_rows = _ledger_rows(db_path, "20260624_01")
    assert baseline_rows is not None
    baseline_objects = {(row[1], row[2]): row[3] for row in baseline_rows}
    assert baseline_objects[("table", "research_branches")] == "baseline"
    assert (
        baseline_objects[("column", "research_branches.paused")] == "baseline"
    )

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "DELETE FROM arch_v2_table_ownership "
            "WHERE revision = ? AND object_type = 'column' AND object_name = ?",
            ("20260624_01", "research_branches.paused"),
        )
        conn.commit()
    finally:
        conn.close()
    _insert_sentinel_campaign(db_path)
    before = _snapshot(db_path)

    result = _run_alembic("upgrade", REVISION, db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "paused" in output
    assert (
        "归属凭据" in output or "无 baseline" in output or "外部预建" in output
    ), output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == CORRECTION_REVISION
    assert _ledger_rows(db_path) == []


def test_asyncpg_text_normalization_and_reflected_signatures() -> None:
    import sqlalchemy as sa
    from sqlalchemy.dialects.postgresql import JSONB, asyncpg

    module = _load_migration_module()
    dialect = asyncpg.dialect()

    assert module._normalize_type(sa.Text(), dialect) == "TEXT"
    assert module._normalize_type(sa.String(), dialect) == "TEXT"
    assert module._normalize_type("TEXT", dialect) == "TEXT"
    assert module._normalize_type("CLOB", dialect) == "TEXT"
    assert module._normalize_type(sa.String(64), dialect) == "VARCHAR(64)"
    assert module._normalize_type(sa.String(64), dialect) != "TEXT"

    # JSON 与 JSONB 在 asyncpg 下仍区分
    assert module._normalize_type(sa.JSON(), dialect) == "JSON"
    assert module._normalize_type(JSONB(), dialect) == "JSONB"
    assert module._normalize_type(sa.JSON(), dialect) != module._normalize_type(
        JSONB(), dialect
    )
    assert (
        module._expected_column_signature(
            module.MODEL_TABLES["agent_deliveries"].c.payload, dialect
        )["type"]
        == "JSONB"
    )

    # Text 期望签名（asyncpg dialect_impl -> VARCHAR）与 PG 反射 TEXT 一致
    cases = (
        ("agent_delegations", "question", False),
        ("agent_deliveries", "reason", True),
        ("plan_deltas", "decision_impact", True),
    )
    for table_name, column_name, nullable in cases:
        expected = module._expected_column_signature(
            module.MODEL_TABLES[table_name].c[column_name], dialect
        )
        reflected = module._reflected_column_signature(
            {
                "name": column_name,
                "type": sa.Text(),
                "nullable": nullable,
                "default": None,
            },
            dialect,
        )
        assert expected["type"] == "TEXT"
        assert reflected["type"] == "TEXT"
        assert expected == reflected, (table_name, column_name, expected, reflected)
