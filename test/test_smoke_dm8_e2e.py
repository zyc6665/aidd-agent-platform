"""scripts/smoke_dm8_e2e.py 的 stamp 前结构闸门回归（Issue #385）。

表全齐但缺必需索引时，冒烟必须在基线建表步骤中止，绝不能把库 stamp 成 head。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = PROJECT_ROOT / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import smoke_dm8_e2e as smoke  # noqa: E402

import app.models  # noqa: E402,F401  注册全部模型
from app.database.base import Base  # noqa: E402

KEY_INDEX = "ix_prediction_result_proj_cand_metric_created"
GIN_INDEX = "ix_candidates_attrs_gin"


def _sync_url(db_path: Path) -> str:
    return f"sqlite:///{db_path.as_posix()}"


def _build_full_schema(db_path: Path, *drop_indexes: str) -> None:
    """按模型建全部表，再删掉指定索引，模拟「表全齐但缺索引」的库。"""
    engine = create_engine(_sync_url(db_path))
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            for name in drop_indexes:
                conn.execute(text(f"DROP INDEX {name}"))
    finally:
        engine.dispose()


def test_required_indexes_include_key_index_and_skip_pg_gin() -> None:
    required = smoke._required_model_indexes()
    assert any(KEY_INDEX in names for names in required.values())
    assert all(GIN_INDEX not in names for names in required.values())


def test_smoke_aborts_without_stamp_when_key_index_missing(
    tmp_path, monkeypatch, capsys
) -> None:
    db_path = tmp_path / "smoke_missing_index.db"
    _build_full_schema(db_path, KEY_INDEX)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    monkeypatch.delenv("SMOKE_BASE_URL", raising=False)
    alembic_calls: list[tuple[str, ...]] = []

    def _record(ctx, *args):
        alembic_calls.append(args)
        return ""

    monkeypatch.setattr(smoke, "_alembic", _record)

    rc = smoke.main(["--allow-non-dm8", "--skip-http"])
    out = capsys.readouterr().out

    assert rc == 1
    assert "[FAIL] DM8 基线建表" in out
    assert KEY_INDEX in out
    assert "[ABORT]" in out
    assert alembic_calls == []

    engine = create_engine(_sync_url(db_path))
    try:
        tables = {name.lower() for name in inspect(engine).get_table_names()}
    finally:
        engine.dispose()
    # 表全齐（缺的只是索引），且没有写入 alembic_version
    assert {name.lower() for name in Base.metadata.tables} <= tables
    assert "alembic_version" not in tables


def _key_index_table() -> str:
    for table in Base.metadata.tables.values():
        if any(index.name == KEY_INDEX for index in table.indexes):
            return table.name
    raise AssertionError(f"模型里找不到 {KEY_INDEX}")


def test_required_key_index_columns_are_ordered() -> None:
    required = smoke._required_model_indexes()
    assert required[_key_index_table().lower()][KEY_INDEX] == (
        "project_id",
        "candidate_id",
        "metric_code",
        "created_at",
    )
    # 表达式索引只核对存在，不核对字段
    assert required["users"]["uq_users_username_lower"] is None


def test_smoke_aborts_without_stamp_when_key_index_has_wrong_columns(
    tmp_path, monkeypatch, capsys
) -> None:
    """同名索引只含 (project_id,) 时判为定义不符：中止且不写 alembic_version。"""
    db_path = tmp_path / "smoke_wrong_columns.db"
    _build_full_schema(db_path, KEY_INDEX)
    engine = create_engine(_sync_url(db_path))
    try:
        with engine.begin() as conn:
            conn.execute(
                text(f"CREATE INDEX {KEY_INDEX} ON {_key_index_table()} (project_id)")
            )
        assert smoke._missing_model_indexes(engine) == [
            f"{_key_index_table().lower()}.{KEY_INDEX}（字段 ('project_id',) ≠ 期望 "
            "('project_id', 'candidate_id', 'metric_code', 'created_at')）"
        ]
    finally:
        engine.dispose()

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    monkeypatch.delenv("SMOKE_BASE_URL", raising=False)
    alembic_calls: list[tuple[str, ...]] = []

    def _record(ctx, *args):
        alembic_calls.append(args)
        return ""

    monkeypatch.setattr(smoke, "_alembic", _record)
    rc = smoke.main(["--allow-non-dm8", "--skip-http"])
    out = capsys.readouterr().out

    assert rc == 1
    assert "[FAIL] DM8 基线建表" in out
    assert "字段不符" in out and KEY_INDEX in out
    assert "[ABORT]" in out
    assert alembic_calls == []
    engine = create_engine(_sync_url(db_path))
    try:
        tables = {name.lower() for name in inspect(engine).get_table_names()}
    finally:
        engine.dispose()
    assert "alembic_version" not in tables


def test_stamp_gate_rejects_index_dropped_after_schema_step(tmp_path) -> None:
    db_path = tmp_path / "smoke_gate.db"
    _build_full_schema(db_path)
    ctx = smoke.SmokeContext(
        argparse.Namespace(), f"sqlite+aiosqlite:///{db_path.as_posix()}", None
    )
    ctx.schema_ready = True
    smoke._assert_schema_complete_before_stamp(ctx)  # 齐全时放行

    engine = create_engine(_sync_url(db_path))
    try:
        with engine.begin() as conn:
            conn.execute(text(f"DROP INDEX {KEY_INDEX}"))
    finally:
        engine.dispose()
    with pytest.raises(smoke.SmokeFailure, match=KEY_INDEX):
        smoke._assert_schema_complete_before_stamp(ctx)


def test_expression_index_found_via_catalog_and_missing_detected(tmp_path) -> None:
    """表达式索引（lower(username)）反射拿不到，要靠系统目录复核；真缺时仍报缺。"""
    db_path = tmp_path / "smoke_expr.db"
    _build_full_schema(db_path)
    engine = create_engine(_sync_url(db_path))
    try:
        assert smoke._missing_model_indexes(engine) == []
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX uq_users_username_lower"))
        assert smoke._missing_model_indexes(engine) == ["users.uq_users_username_lower"]
    finally:
        engine.dispose()


def test_missing_pg_gin_index_is_not_required(tmp_path) -> None:
    db_path = tmp_path / "smoke_gin.db"
    _build_full_schema(db_path, GIN_INDEX)
    engine = create_engine(_sync_url(db_path))
    try:
        assert smoke._missing_model_indexes(engine) == []
    finally:
        engine.dispose()
