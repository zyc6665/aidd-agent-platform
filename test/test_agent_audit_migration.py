"""``agent_audit_events`` 迁移的列签名校验与安全回滚。

覆盖契约：

1. ``upgrade -> downgrade -> upgrade`` 幂等往返，且 ``downgrade`` 可完全回退；
2. 同名表已存在且列签名一致时，``upgrade`` 幂等跳过、``downgrade`` 正常删表；
3. 同名表列签名不一致时：``upgrade`` fail-fast 不创建/不修改表，
   ``downgrade`` 拒绝删除并保持原表不变。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_TIMEOUT_SECONDS = int(
    os.getenv("AIDD_ALEMBIC_TEST_TIMEOUT_SECONDS", "600")
)

TABLE = "agent_audit_events"
EXPECTED_COLUMNS = {
    "id",
    "session_id",
    "project_id",
    "plan_id",
    "kind",
    "actor_user_id",
    "payload",
    "prev_hash",
    "event_hash",
    "created_at",
    "updated_at",
}
MISMATCHED_COLUMNS = (
    "id",
    "session_id",
    "legacy_flag",
)


def _run_alembic(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=ALEMBIC_TIMEOUT_SECONDS,
    )


def _alembic_env(db_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    return env


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }


def _columns(db_path: Path, table: str = TABLE) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")}


def _version(db_path: Path) -> str | None:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    return None if row is None else row[0]


def _create_matching_table(db_path: Path) -> None:
    columns_ddl = ", ".join(
        f"{name} VARCHAR(36)" + (" PRIMARY KEY" if name == "id" else "")
        for name in sorted(EXPECTED_COLUMNS)
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"CREATE TABLE {TABLE} ({columns_ddl})")


def _create_mismatched_table(db_path: Path) -> None:
    columns_ddl = ", ".join(
        f"{name} VARCHAR(36)" + (" PRIMARY KEY" if name == "id" else "")
        for name in MISMATCHED_COLUMNS
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"CREATE TABLE {TABLE} ({columns_ddl})")


def test_upgrade_downgrade_upgrade_roundtrip_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "agent_audit_roundtrip.db"
    env = _alembic_env(db_path)

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert TABLE in _tables(db_path)
    assert _columns(db_path) == EXPECTED_COLUMNS
    assert _version(db_path) == "20261220_01"

    downgrade = _run_alembic("downgrade", "20261210_01", env=env)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert TABLE not in _tables(db_path)
    assert _version(db_path) == "20261210_01"

    upgrade_again = _run_alembic("upgrade", "head", env=env)
    assert upgrade_again.returncode == 0, upgrade_again.stderr or upgrade_again.stdout
    assert TABLE in _tables(db_path)
    assert _columns(db_path) == EXPECTED_COLUMNS
    assert _version(db_path) == "20261220_01"


def test_matching_existing_table_is_skipped_on_upgrade_and_dropped_on_downgrade(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "agent_audit_matching.db"
    env = _alembic_env(db_path)

    base = _run_alembic("upgrade", "20261210_01", env=env)
    assert base.returncode == 0, base.stderr or base.stdout
    _create_matching_table(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"INSERT INTO {TABLE} (id) VALUES ('keep-me')")

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert _version(db_path) == "20261220_01"
    assert _columns(db_path) == EXPECTED_COLUMNS
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f"SELECT id FROM {TABLE}").fetchall()
    assert rows == [("keep-me",)]

    downgrade = _run_alembic("downgrade", "20261210_01", env=env)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert TABLE not in _tables(db_path)
    assert _version(db_path) == "20261210_01"


def test_upgrade_fails_fast_when_existing_table_signature_mismatches(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "agent_audit_upgrade_mismatch.db"
    env = _alembic_env(db_path)

    base = _run_alembic("upgrade", "20261210_01", env=env)
    assert base.returncode == 0, base.stderr or base.stdout
    _create_mismatched_table(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"INSERT INTO {TABLE} (id) VALUES ('external')")

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode != 0
    output = f"{upgrade.stderr}\n{upgrade.stdout}"
    assert TABLE in output
    assert "列签名不一致" in output
    assert _columns(db_path) == set(MISMATCHED_COLUMNS)
    assert _version(db_path) == "20261210_01"
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f"SELECT id FROM {TABLE}").fetchall()
    assert rows == [("external",)]


def test_downgrade_refuses_to_drop_table_with_mismatched_signature(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "agent_audit_downgrade_mismatch.db"
    env = _alembic_env(db_path)

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout

    with sqlite3.connect(db_path) as conn:
        conn.execute(f"DROP TABLE {TABLE}")
    _create_mismatched_table(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"INSERT INTO {TABLE} (id) VALUES ('external')")

    downgrade = _run_alembic("downgrade", "20261210_01", env=env)
    assert downgrade.returncode != 0
    output = f"{downgrade.stderr}\n{downgrade.stdout}"
    assert TABLE in output
    assert "列签名不一致" in output
    assert TABLE in _tables(db_path)
    assert _columns(db_path) == set(MISMATCHED_COLUMNS)
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f"SELECT id FROM {TABLE}").fetchall()
    assert rows == [("external",)]
    assert _version(db_path) == "20261220_01"
