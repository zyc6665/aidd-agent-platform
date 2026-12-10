"""达梦 8（DM8）方言适配与异步会话兼容层测试。

本文件覆盖 Phase 1 的三块能力：

1. ``app.config`` 的 DM8 URL 识别/规范化与生产环境校验；
2. ``app.database.types`` 的跨方言类型（PG DDL 不变、DM8/SQLite 可用）；
3. ``app.database.dm8_async`` 的同步驱动异步代理（用同步 SQLite 引擎等价验证）。

不依赖真实 DM8 客户端库，CI 与普通开发机可直接运行。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    bindparam,
    create_engine,
    event,
    func,
    inspect,
    literal,
    select,
    text,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Connection, mock
from sqlalchemy.exc import CompileError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import NullPool, StaticPool
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.sql import elements as sa_elements


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.config import (  # noqa: E402
    Settings,
    is_dm8_url,
    is_postgresql_url,
    resolve_database_url,
)
from app.database import session as session_module  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.dm8_async import (  # noqa: E402
    Dm8AsyncConnectionAdapter,
    Dm8AsyncEngineAdapter,
    Dm8AsyncSessionAdapter,
    Dm8BufferedResult,
)
from app.database.errors import is_unique_violation_error  # noqa: E402
from app.database.json_paths import json_string_path  # noqa: E402
from app.database.types import (  # noqa: E402
    PortableJSON,
    PortableStringArray,
    PortableUUID,
    install_dm8_json_processors,
)
import app.models  # noqa: F401,E402  # 注册全部 59 张 ORM 表
from app.common.time import utcnow  # noqa: E402
from app.models.artifacts import ArtifactLineage  # noqa: E402
from app.models.compounds import Candidate  # noqa: E402
from app.models.idempotency import IdempotencyKey  # noqa: E402
from app.models.uploads import UploadPart, UploadSession  # noqa: E402
from app.services import artifact_writer as artifact_writer_service  # noqa: E402
from app.services import idempotency as idempotency_service  # noqa: E402
from app.services import uploads as uploads_service  # noqa: E402


class _MockDm8Dialect(sqlite.dialect):
    """最小 DM8 方言替身：只改 dialect name，用于验证类型编译分支。"""

    name = "dm"


def _production_settings(**overrides: Any) -> Settings:
    """生产环境最小合法配置；仅覆盖 DATABASE_URL 时复用。"""
    kwargs: dict[str, Any] = {
        "ENVIRONMENT": "production",
        "DEBUG": False,
        "CORS_ORIGINS": ["https://aidd.invalid"],
        "JWT_SECRET_KEY": "j" * 40,
        "SETTINGS_ENCRYPTION_KEY": "e" * 40,
        "DATABASE_URL": "postgresql+asyncpg://scitool:secret@postgres:5432/scitool",
        "STORAGE_BACKEND": "minio",
        "MINIO_ENDPOINT": "minio:9000",
        "MINIO_ACCESS_KEY": "minio-user",
        "MINIO_SECRET_KEY": "minio-password",
        "CACHE_BACKEND": "redis",
        "REDIS_HOST": "redis",
        "REDIS_PASSWORD": "redis-password",
        "CELERY_BROKER_URL": "redis://:redis-password@redis:6379/1",
        "CELERY_RESULT_BACKEND": "redis://:redis-password@redis:6379/2",
        "TASK_EXECUTION_BACKEND": "celery",
        "COOKIE_SECURE": True,
        "ALLOWED_HOSTS": ["aidd.local"],
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


# ---------------------------------------------------------------------------
# 1. URL 识别 / 规范化 / 生产环境校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "dm+dmPython://user:password@10.0.0.8:5236/DRP",
        "dm://user:password@10.0.0.8:5236/DRP",
        "dameng://user:password@10.0.0.8:5236/DRP",
        "DM+DMPYTHON://user:password@10.0.0.8:5236/DRP",
    ],
)
def test_is_dm8_url_supports_dm_schemes(url: str) -> None:
    assert is_dm8_url(url) is True
    assert is_postgresql_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:password@localhost:5432/scitool",
        "postgresql+asyncpg://user:password@localhost:5432/scitool",
        "sqlite+aiosqlite:///:memory:",
        "sqlite:///./storage/scitool.db",
        "mysql://user:password@localhost/db",
        "",
    ],
)
def test_is_dm8_url_rejects_non_dm_urls(url: str) -> None:
    assert is_dm8_url(url) is False


def test_is_postgresql_url_accepts_only_supported_postgresql_schemes() -> None:
    assert is_postgresql_url("postgresql://u:password@h/db") is True
    assert is_postgresql_url("postgresql+asyncpg://u:password@h/db") is True
    assert (
        is_postgresql_url("PostgreSQL+AsyncPG://u:password@h/db") is True
    )
    assert is_postgresql_url("postgresql+psycopg2://u:password@h/db") is False
    assert is_postgresql_url("postgresql+psycopg://u:password@h/db") is False
    assert is_postgresql_url("postgresql+pg8000://u:password@h/db") is False
    assert is_postgresql_url("sqlite:///./x.db") is False


@pytest.mark.parametrize("driver", ["psycopg2", "psycopg", "pg8000"])
def test_resolve_database_url_rejects_non_asyncpg_postgresql_driver(
    driver: str,
) -> None:
    with pytest.raises(ValueError, match="asyncpg"):
        resolve_database_url(
            f"postgresql+{driver}://u:{{password}}@h:5432/db"
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "dm+dmPython://u:password@h:5236/DRP",
            "dm+dmPython://u:password@h:5236/DRP",
        ),
        (
            "dm://u:password@h:5236/DRP",
            "dm+dmPython://u:password@h:5236/DRP",
        ),
        (
            "dameng://u:password@h:5236/DRP",
            "dm+dmPython://u:password@h:5236/DRP",
        ),
        (
            "DM://u:password@h:5236/DRP",
            "dm+dmPython://u:password@h:5236/DRP",
        ),
        (
            "postgresql://u:password@h:5432/db",
            "postgresql+asyncpg://u:password@h:5432/db",
        ),
        (
            "postgresql+asyncpg://u:password@h:5432/db",
            "postgresql+asyncpg://u:password@h:5432/db",
        ),
        (
            "PostgreSQL+AsyncPG://u:password@h:5432/db",
            "postgresql+asyncpg://u:password@h:5432/db",
        ),
        ("sqlite+aiosqlite:///:memory:", "sqlite+aiosqlite:///:memory:"),
    ],
)
def test_resolve_database_url_normalizes_dialect_schemes(
    raw: str, expected: str
) -> None:
    assert resolve_database_url(raw) == expected


def test_resolve_database_url_still_anchors_relative_sqlite_path() -> None:
    resolved = resolve_database_url("sqlite+aiosqlite:///./storage/scitool.db")
    expected_path = (BACKEND_ROOT / "storage" / "scitool.db").resolve()
    assert resolved == f"sqlite+aiosqlite:///{expected_path.as_posix()}"


def test_production_settings_accept_postgresql_url() -> None:
    settings = _production_settings()
    assert settings.DATABASE_URL.startswith("postgresql")


@pytest.mark.parametrize(
    "database_url",
    [
        "dm+dmPython://scitool:secret@dm8:5236/DRP",
        "dm://scitool:secret@dm8:5236/DRP",
        "dameng://scitool:secret@dm8:5236/DRP",
    ],
)
def test_production_settings_accept_dm8_url(database_url: str) -> None:
    settings = _production_settings(DATABASE_URL=database_url)
    assert settings.DATABASE_URL == database_url


@pytest.mark.parametrize(
    "database_url",
    [
        "sqlite+aiosqlite:///./storage/scitool.db",
        "sqlite:///:memory:",
        "mysql://scitool:secret@mysql:3306/scitool",
        "postgresql+psycopg2://scitool:secret@postgres:5432/scitool",
    ],
)
def test_production_settings_reject_unsupported_database_url(
    database_url: str,
) -> None:
    with pytest.raises(ValueError, match="PostgreSQL or DM8"):
        _production_settings(DATABASE_URL=database_url)


# ---------------------------------------------------------------------------
# 2. Portable 跨方言类型
# ---------------------------------------------------------------------------


def _portable_table() -> Table:
    metadata = MetaData()
    return Table(
        "portable_types",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("payload", PortableJSON()),
        Column("tags", PortableStringArray()),
        Column("external_id", PortableUUID()),
    )


def test_portable_types_compile_to_pg_native_types() -> None:
    ddl = str(CreateTable(_portable_table()).compile(dialect=postgresql.dialect()))
    assert "payload JSONB" in ddl
    assert "tags VARCHAR[]" in ddl
    assert "external_id UUID" in ddl


def test_portable_types_compile_to_sqlite_fallback_types() -> None:
    ddl = str(CreateTable(_portable_table()).compile(dialect=sqlite.dialect()))
    assert "payload JSON" in ddl
    assert "tags TEXT" in ddl
    assert "external_id VARCHAR(36)" in ddl


def test_portable_types_compile_to_dm8_fallback_types() -> None:
    ddl = str(CreateTable(_portable_table()).compile(dialect=_MockDm8Dialect()))
    assert "payload TEXT" in ddl
    assert "tags TEXT" in ddl
    assert "external_id VARCHAR(36)" in ddl


def test_legacy_generic_json_compiles_to_clob_on_dm8() -> None:
    """历史模型里的通用 ``sa.JSON`` 在 DM8 下必须编译为 CLOB。"""
    legacy = Table("legacy_json", MetaData(), Column("payload", JSON))
    ddl = str(CreateTable(legacy).compile(dialect=_MockDm8Dialect()))
    assert "payload CLOB" in ddl


def test_portable_json_bind_and_result_on_dm8() -> None:
    portable = PortableJSON()
    dialect = _MockDm8Dialect()

    serialized = portable.process_bind_param(
        {"name": "阿司匹林", "values": [1, 2, 3]}, dialect
    )
    assert isinstance(serialized, str)
    # 中文不转义，便于 DBA 直接查看 CLOB 内容
    assert "阿司匹林" in serialized
    assert portable.process_result_value(serialized, dialect) == {
        "name": "阿司匹林",
        "values": [1, 2, 3],
    }
    assert portable.process_bind_param(None, dialect) == "null"
    assert portable.process_result_value(None, dialect) is None
    # dmPython 返回 bytes 时也要能解码
    assert portable.process_result_value(serialized.encode("utf-8"), dialect) == {
        "name": "阿司匹林",
        "values": [1, 2, 3],
    }


def test_portable_json_respects_none_as_null_and_json_null_on_dm8() -> None:
    """``JSON.NULL`` 落 JSON 文本 ``null``；``none_as_null`` 只影响 Python None。"""
    dialect = _MockDm8Dialect()

    default = PortableJSON()
    assert default.process_bind_param(None, dialect) == "null"
    assert default.process_bind_param(JSON.NULL, dialect) == "null"
    assert default.process_bind_param(sa_elements.Null(), dialect) is None

    none_as_null = PortableJSON(none_as_null=True)
    assert none_as_null.process_bind_param(None, dialect) is None
    assert none_as_null.process_bind_param(JSON.NULL, dialect) == "null"
    assert none_as_null.process_bind_param(sa_elements.Null(), dialect) is None


def test_portable_json_none_as_null_semantics_across_dialects() -> None:
    """``none_as_null`` 在 DM / PostgreSQL / SQLite 的 bind processor 上一致。"""
    for flag in (False, True):
        portable = PortableJSON(none_as_null=flag)
        expected_none = None if flag else "null"
        for dialect in (postgresql.dialect(), sqlite.dialect()):
            impl = portable.load_dialect_impl(dialect)
            assert getattr(impl, "none_as_null", None) is flag
            bind = impl.bind_processor(dialect)
            assert bind is not None
            assert bind(None) == expected_none
            # JSON.NULL 永远是 JSON 文本 ``null``，与 none_as_null 无关。
            assert bind(JSON.NULL) == "null"

    dm_dialect = _MockDm8Dialect()
    assert PortableJSON().process_bind_param(None, dm_dialect) == "null"
    assert (
        PortableJSON(none_as_null=True).process_bind_param(None, dm_dialect) is None
    )
    assert (
        PortableJSON(none_as_null=True).process_bind_param(JSON.NULL, dm_dialect)
        == "null"
    )


def test_portable_json_cache_key_includes_none_as_null() -> None:
    """``none_as_null`` 必须进入类型缓存键，不能让两种语义复用 bind processor。"""
    default_json = PortableJSON(none_as_null=False)
    none_as_null_json = PortableJSON(none_as_null=True)
    assert default_json._static_cache_key != none_as_null_json._static_cache_key

    engine = create_engine("sqlite://", poolclass=StaticPool)
    metadata = MetaData()
    table = Table(
        "portable_json_cache_probe",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("as_json_null", PortableJSON(none_as_null=False)),
        Column("as_sql_null", PortableJSON(none_as_null=True)),
    )
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            # 同一条 INSERT 先编译 false 列再编译 true 列；若无缓存键区分，
            # 两个 bind processor 会碰撞成同一个（先写入缓存的那个）。
            connection.execute(
                table.insert().values(
                    id=1, as_json_null=None, as_sql_null=None
                )
            )
            stored = connection.execute(
                text(
                    "SELECT as_json_null, as_sql_null "
                    "FROM portable_json_cache_probe"
                )
            ).one()
        assert stored[0] == "null", "none_as_null=False 应存 JSON 文本 null"
        assert stored[1] is None, "none_as_null=True 应存 SQL NULL"
    finally:
        engine.dispose()


def test_generic_json_columns_get_dm8_aware_processors() -> None:
    """历史 ``sa.JSON`` 列在 DM8 上必须能序列化 list，并把 JSON 文本读回对象。"""
    dialect = _MockDm8Dialect()
    install_dm8_json_processors(dialect)

    adapted = dialect.type_descriptor(JSON())
    assert adapted.__class__.__name__ == "_Dm8JSON"

    bind = adapted.bind_processor(dialect)
    assert bind is not None
    assert bind({"键": [1, 2]}) == '{"键": [1, 2]}'
    assert bind(JSON.NULL) == "null"
    assert bind(sa_elements.Null()) is None
    assert bind(None) == "null"

    none_as_null = dialect.type_descriptor(JSON(none_as_null=True))
    # 方言适配（constructor_copy）不能丢掉 none_as_null。
    assert none_as_null.none_as_null is True
    assert none_as_null.bind_processor(dialect)(None) is None
    assert none_as_null.bind_processor(dialect)(JSON.NULL) == "null"

    result = adapted.result_processor(dialect, None)
    assert result is not None
    assert result('{"a": [1, 2]}') == {"a": [1, 2]}
    assert result(b'{"b": true}') == {"b": True}
    assert result(None) is None
    # 比较器保留：``col["k"]`` 仍能编译为 JSON 运算。
    table = Table("json_cmp", MetaData(), Column("payload", JSON))
    assert table.c.payload["k"].as_string() is not None


def test_json_path_helper_compiles_to_single_level_json_value_on_dm8() -> None:
    table = Table("json_paths", MetaData(), Column("payload", JSON))
    stmt = select(table.c.payload).where(
        json_string_path(table.c.payload, "domain", "candidate_id") == "c-1"
    )

    dm_sql = str(stmt.compile(dialect=_MockDm8Dialect()))
    assert dm_sql.count("JSON_VALUE") == 1
    assert "JSON_VALUE(json_paths.payload, '$.domain.candidate_id')" in dm_sql

    pg_sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "payload ->" in pg_sql and "->>" in pg_sql

    sqlite_sql = str(
        stmt.compile(
            dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "json_extract(json_paths.payload, '$.domain.candidate_id')" in sqlite_sql


def test_json_path_helper_filters_rows_on_sqlite() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    table = Table("json_path_rows", MetaData(), Column("payload", JSON))
    with engine.begin() as conn:
        table.create(conn)
        conn.execute(
            table.insert(),
            [
                {"payload": {"domain": {"candidate_id": "c-1"}}},
                {"payload": {"domain": {"candidate_id": "c-2"}}},
                {"payload": {}},
            ],
        )
        matched = conn.execute(
            select(func.count())
            .select_from(table)
            .where(json_string_path(table.c.payload, "domain", "candidate_id") == "c-1")
        ).scalar_one()
    assert matched == 1
    engine.dispose()


def test_portable_string_array_bind_and_result_on_dm8() -> None:
    portable = PortableStringArray()
    dialect = _MockDm8Dialect()

    serialized = portable.process_bind_param(["a", "中文"], dialect)
    assert isinstance(serialized, str)
    assert portable.process_result_value(serialized, dialect) == ["a", "中文"]
    assert portable.process_bind_param(None, dialect) is None
    assert portable.process_result_value(None, dialect) is None


def test_portable_types_sqlite_round_trip() -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    table = _portable_table()
    external_id = str(uuid.uuid4())

    with engine.begin() as conn:
        table.metadata.create_all(conn)
        conn.execute(
            table.insert().values(
                id=1,
                payload={"key": "中文", "nested": [1, 2]},
                tags=["alpha", "beta"],
                external_id=external_id,
            )
        )

    with engine.connect() as conn:
        row = conn.execute(select(table)).one()

    assert row.payload == {"key": "中文", "nested": [1, 2]}
    assert row.tags == ["alpha", "beta"]
    assert row.external_id == external_id
    engine.dispose()


def test_models_have_no_raw_postgresql_only_column_types() -> None:
    pg_only_types = (postgresql.JSONB, postgresql.ARRAY, postgresql.UUID)
    offenders: list[str] = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, pg_only_types):
                offenders.append(f"{table.name}.{column.name}:{column.type}")
    assert offenders == []

    # 唯一的 PG 专有 JSONB 列已收敛到 PortableJSON，PG DDL 仍是 JSONB。
    assert isinstance(Candidate.__table__.c.attrs.type, PortableJSON)
    pg_ddl = str(
        CreateTable(Candidate.__table__).compile(dialect=postgresql.dialect())
    )
    assert "attrs JSONB NOT NULL" in pg_ddl


# ---------------------------------------------------------------------------
# 2.1 DM8 布尔 IS / PG-only GIN 索引兼容
# ---------------------------------------------------------------------------


def _compile_sql(expression: Any, dialect: Any) -> str:
    return str(
        expression.compile(dialect=dialect, compile_kwargs={"literal_binds": True})
    )


def _bool_probe_table() -> Table:
    return Table(
        "dm8_bool_probe",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("flag", Boolean, nullable=False),
    )


def test_dm8_boolean_is_expressions_compile_to_numeric_comparisons() -> None:
    """dmSQLAlchemy 的 ``IS 1/0`` 必须改写成 DM8 可执行的数值比较。"""
    probe = _bool_probe_table()
    dialect = _MockDm8Dialect()

    cases = (
        (
            probe.c.flag.is_(True),
            "((dm8_bool_probe.flag) IS NOT NULL AND (dm8_bool_probe.flag) = 1)",
        ),
        (
            probe.c.flag.is_(False),
            "((dm8_bool_probe.flag) IS NOT NULL AND (dm8_bool_probe.flag) = 0)",
        ),
        (
            probe.c.flag.is_not(True),
            "((dm8_bool_probe.flag) IS NULL OR (dm8_bool_probe.flag) <> 1)",
        ),
        (
            probe.c.flag.is_not(False),
            "((dm8_bool_probe.flag) IS NULL OR (dm8_bool_probe.flag) <> 0)",
        ),
    )
    for expression, expected in cases:
        assert _compile_sql(expression, dialect) == expected


def test_dm8_boolean_is_rule_does_not_rewrite_bind_parameters() -> None:
    """绑定参数必须保留占位符，不能在编译期被替成字面量。"""
    probe = _bool_probe_table()
    dialect = _MockDm8Dialect()

    bound_true = probe.c.flag.is_(bindparam("bound_flag", True))
    bound_false = probe.c.flag.is_(literal(False))
    non_bool_bind = probe.c.flag.is_(bindparam("raw_flag", "true"))

    assert str(bound_true.compile(dialect=dialect)) == "dm8_bool_probe.flag IS ?"
    assert str(bound_false.compile(dialect=dialect)) == "dm8_bool_probe.flag IS ?"
    assert str(non_bool_bind.compile(dialect=dialect)) == "dm8_bool_probe.flag IS ?"


def test_dm8_boolean_is_true_preserves_not_three_valued_logic() -> None:
    """``is_(True)`` 改写后，复合 NOT 在 NULL 上必须得到 TRUE。"""
    probe = _bool_probe_table()
    dm_sql = _compile_sql(probe.c.flag.is_(True), _MockDm8Dialect())
    assert dm_sql == (
        "((dm8_bool_probe.flag) IS NOT NULL AND (dm8_bool_probe.flag) = 1)"
    )

    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE dm8_bool_probe (flag BOOLEAN)"))
            connection.execute(text("INSERT INTO dm8_bool_probe (flag) VALUES (NULL)"))
            result = connection.execute(
                text(f"SELECT NOT {dm_sql} FROM dm8_bool_probe")
            ).scalar_one()
        # SQLite 的 TRUE 以 1 返回；关键是它不是 NULL（Python None）。
        assert result == 1
        assert result is not None
    finally:
        engine.dispose()


def test_dm8_boolean_is_rule_preserves_null_and_other_expressions() -> None:
    """规则只处理布尔字面量，``IS NULL`` 与非布尔右操作数保持原样。"""
    probe = _bool_probe_table()
    dialect = _MockDm8Dialect()

    assert _compile_sql(probe.c.flag.is_(None), dialect) == "dm8_bool_probe.flag IS NULL"
    assert (
        _compile_sql(probe.c.flag.is_not(None), dialect)
        == "dm8_bool_probe.flag IS NOT NULL"
    )
    assert (
        _compile_sql(probe.c.flag.is_(text("true")), dialect)
        == "dm8_bool_probe.flag IS true"
    )
    assert _compile_sql(probe.c.flag == True, dialect) == "dm8_bool_probe.flag = 1"  # noqa: E712


def test_boolean_is_expressions_unchanged_on_postgresql_and_sqlite() -> None:
    """DM8 专用编译器不得改变 PostgreSQL / SQLite 的既有 SQL。"""
    probe = _bool_probe_table()

    cases = (
        (
            probe.c.flag.is_(True),
            "dm8_bool_probe.flag IS true",
            "dm8_bool_probe.flag IS 1",
        ),
        (
            probe.c.flag.is_(False),
            "dm8_bool_probe.flag IS false",
            "dm8_bool_probe.flag IS 0",
        ),
        (
            probe.c.flag.is_not(True),
            "dm8_bool_probe.flag IS NOT true",
            "dm8_bool_probe.flag IS NOT 1",
        ),
        (
            probe.c.flag.is_not(False),
            "dm8_bool_probe.flag IS NOT false",
            "dm8_bool_probe.flag IS NOT 0",
        ),
    )
    for expression, expected_pg, expected_sqlite in cases:
        assert _compile_sql(expression, postgresql.dialect()) == expected_pg
        assert _compile_sql(expression, sqlite.dialect()) == expected_sqlite


def _collect_create_all_statements(
    metadata: MetaData, dialect: Any, tables: list[Table]
) -> list[str]:
    statements: list[str] = []

    def executor(sql: Any, *args: Any, **kwargs: Any) -> None:
        statements.append(str(sql.compile(dialect=dialect)))

    connection = mock.MockConnection(dialect, executor)
    metadata.create_all(bind=connection, tables=tables)
    return statements


def test_dm8_create_all_skips_candidates_pg_gin_index() -> None:
    """DM8 建表必须把 PG-only GIN 索引编译成空操作，且索引集合始终不变。"""
    index_names_before = {index.name for index in Candidate.__table__.indexes}
    assert "ix_candidates_attrs_gin" in index_names_before

    statements = _collect_create_all_statements(
        Base.metadata, _MockDm8Dialect(), [Candidate.__table__]
    )
    ddl = "\n".join(statements)

    assert "CREATE TABLE candidates" in ddl
    assert "ix_candidates_attrs_gin" not in ddl
    assert "SELECT 1 FROM DUAL" in ddl
    assert "ix_candidates_project_created" in ddl
    assert {index.name for index in Candidate.__table__.indexes} == index_names_before


def test_dm8_create_all_failure_does_not_mutate_table_indexes() -> None:
    """``CREATE TABLE`` 失败时也不能从共享 ``Table.indexes`` 移除 GIN 索引。"""
    index_names_before = {index.name for index in Candidate.__table__.indexes}

    def executor(sql: Any, *args: Any, **kwargs: Any) -> None:
        statement = str(sql.compile(dialect=_MockDm8Dialect()))
        if "CREATE TABLE candidates" in statement:
            raise RuntimeError("synthetic CREATE TABLE failure")

    connection = mock.MockConnection(_MockDm8Dialect(), executor)
    with pytest.raises(RuntimeError, match="synthetic CREATE TABLE failure"):
        Base.metadata.create_all(bind=connection, tables=[Candidate.__table__])

    assert {index.name for index in Candidate.__table__.indexes} == index_names_before


def test_postgresql_create_all_keeps_candidates_attrs_gin_index() -> None:
    """PostgreSQL DDL 必须继续创建同一个 GIN 索引，定义不得漂移。"""
    statements = _collect_create_all_statements(
        Base.metadata, postgresql.dialect(), [Candidate.__table__]
    )
    ddl = "\n".join(statements)

    assert "attrs JSONB NOT NULL" in ddl
    assert (
        "CREATE INDEX ix_candidates_attrs_gin ON candidates USING gin (attrs)"
        in ddl
    )
    # 单条索引 DDL 再精确断言一次，防止 create_all 包装层掩盖定义变化。
    gin_index = next(
        index
        for index in Candidate.__table__.indexes
        if index.name == "ix_candidates_attrs_gin"
    )
    assert (
        str(CreateIndex(gin_index).compile(dialect=postgresql.dialect()))
        == "CREATE INDEX ix_candidates_attrs_gin ON candidates USING gin (attrs)"
    )


def test_dm8_create_all_skips_any_pg_gin_index_by_dialect_option() -> None:
    """任意声明 ``postgresql_using='gin'`` 的索引都应在 DM8 create_all 中跳过。"""
    metadata = MetaData()
    probe = Table(
        "dm8_gin_probe",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("payload", JSON),
        Index("ix_dm8_gin_probe_payload", "payload", postgresql_using="gin"),
        Index("ix_dm8_gin_probe_id", "id"),
    )

    statements = _collect_create_all_statements(
        metadata, _MockDm8Dialect(), [probe]
    )
    ddl = "\n".join(statements)

    assert "ix_dm8_gin_probe_payload" not in ddl
    assert "ix_dm8_gin_probe_id" in ddl
    # 建表结束后索引仍在 Table 对象上，避免污染后续 SQLite/PG 建表。
    assert "ix_dm8_gin_probe_payload" in {index.name for index in probe.indexes}


# ---------------------------------------------------------------------------
# 3. DM8 同步驱动的异步代理（同步 SQLite 引擎等价验证）
# ---------------------------------------------------------------------------


class _AdapterTestBase(DeclarativeBase):
    pass


class _Widget(_AdapterTestBase):
    __tablename__ = "dm8_adapter_widgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict] = mapped_column(PortableJSON(), nullable=False, default=dict)


class _UniqueWidget(_AdapterTestBase):
    __tablename__ = "dm8_adapter_unique_widgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)


def _sqlite_thread_id() -> int:
    return threading.get_ident()


def _sqlite_sleep_ms(milliseconds: int) -> int:
    time.sleep(float(milliseconds) / 1000.0)
    return 42


def _configure_strict_sqlite(engine) -> None:
    """给连接注册线程信息与可阻塞函数，供线程亲和/取消测试使用。"""

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):  # noqa: ANN001
        dbapi_connection.create_function("dm8_thread_id", 0, _sqlite_thread_id)
        dbapi_connection.create_function("dm8_sleep_ms", 1, _sqlite_sleep_ms)



@pytest_asyncio.fixture
async def dm8_engine() -> AsyncEngine:
    sync_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _AdapterTestBase.metadata.create_all(sync_engine)
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        yield adapter
    finally:
        await adapter.dispose()


@pytest_asyncio.fixture
async def dm8_session_factory(dm8_engine: AsyncEngine):
    return async_sessionmaker(
        dm8_engine,
        class_=Dm8AsyncSessionAdapter,
        expire_on_commit=False,
        autoflush=False,
    )


@pytest_asyncio.fixture
async def strict_dm8_engine(tmp_path: Path) -> AsyncEngine:
    """``check_same_thread=True`` 的严格 SQLite 引擎。

    任何跨线程使用同一连接都会被 sqlite3 直接抛 ``ProgrammingError``，因此它
    能真实验证 DM8 适配层的 owner-thread 约束；``NullPool`` 保证每条连接只在
    创建它的线程里使用和关闭。
    """
    db_path = tmp_path / "dm8_strict.db"
    sync_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": True},
        poolclass=NullPool,
    )
    _configure_strict_sqlite(sync_engine)
    _AdapterTestBase.metadata.create_all(sync_engine)
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        yield adapter
    finally:
        await adapter.dispose()


@pytest_asyncio.fixture
async def strict_dm8_session_factory(strict_dm8_engine: AsyncEngine):
    return async_sessionmaker(
        strict_dm8_engine,
        class_=Dm8AsyncSessionAdapter,
        expire_on_commit=False,
        autoflush=False,
    )


@pytest_asyncio.fixture
async def service_dm8_session_factory(tmp_path: Path):
    """服务层 fallback 测试用的严格 SQLite 会话工厂（只建相关表）。"""
    db_path = tmp_path / "dm8_services.db"
    sync_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": True},
        poolclass=NullPool,
    )
    Base.metadata.create_all(
        sync_engine,
        tables=[
            IdempotencyKey.__table__,
            ArtifactLineage.__table__,
            UploadSession.__table__,
            UploadPart.__table__,
        ],
    )
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        yield async_sessionmaker(
            adapter,
            class_=Dm8AsyncSessionAdapter,
            expire_on_commit=False,
            autoflush=False,
        )
    finally:
        await adapter.dispose()


@pytest.mark.parametrize("dialect_name", ["dm", "dameng"])
def test_dm8_engine_adapter_disables_executemany_returning(
    dialect_name: str,
) -> None:
    """DM8 两种方言名都必须关闭多行 executemany + RETURNING 能力。"""
    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = dialect_name
    sync_engine.dialect.insert_executemany_returning = True
    sync_engine.dialect.insert_executemany_returning_sort_by_parameter_order = True

    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        dialect = adapter.sync_engine.dialect
        assert dialect.insert_executemany_returning is False
        assert (
            dialect.insert_executemany_returning_sort_by_parameter_order is False
        )
    finally:
        asyncio.run(adapter.dispose())


def test_engine_adapter_keeps_non_dm8_executemany_returning_unchanged() -> None:
    """SQLite / PostgreSQL 等非 DM8 方言的批量返回能力不能被误改。"""
    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.insert_executemany_returning = True
    sync_engine.dialect.insert_executemany_returning_sort_by_parameter_order = True

    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        dialect = adapter.sync_engine.dialect
        assert dialect.insert_executemany_returning is True
        assert (
            dialect.insert_executemany_returning_sort_by_parameter_order is True
        )
    finally:
        asyncio.run(adapter.dispose())


@pytest.mark.parametrize("dialect_name", ["dm", "dameng"])
def test_dm8_engine_adapter_preserves_skip_locked_in_for_update(
    dialect_name: str,
) -> None:
    """DM8 支持 SKIP LOCKED；适配器必须保留非阻塞并发领行语义。"""
    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = dialect_name
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        dialect = adapter.sync_engine.dialect
        sql = str(
            select(_Widget)
            .with_for_update(skip_locked=True)
            .compile(dialect=dialect)
        )
        assert "FOR UPDATE SKIP LOCKED" in sql
    finally:
        asyncio.run(adapter.dispose())


def test_dm8_engine_adapter_expands_model_to_non_empty_for_update_of() -> None:
    """``of=Model`` 必须展开主键，不能生成空的 ``FOR UPDATE OF ``。"""
    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = "dm"
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        dialect = adapter.sync_engine.dialect
        sql = str(
            select(_Widget)
            .with_for_update(skip_locked=True, of=_Widget)
            .compile(dialect=dialect)
        )
        # 主键列展开为 ``表.列``；至少不能出现 OF 后直接接空格/结尾。
        assert "FOR UPDATE OF dm8_adapter_widgets.id SKIP LOCKED" in sql
        assert "FOR UPDATE OF  " not in sql

        column_sql = str(
            select(_Widget)
            .with_for_update(of=_Widget.id)
            .compile(dialect=dialect)
        )
        # 直接传列表达式时保留 SQLAlchemy 的正常列编译结果。
        assert "FOR UPDATE OF dm8_adapter_widgets.id" in column_sql
    finally:
        asyncio.run(adapter.dispose())


def test_dm8_engine_adapter_expands_no_pk_table_to_first_column() -> None:
    """无主键表不能静默丢锁，必须退到第一列；组合目标也要保留。"""
    no_pk_table = Table(
        "dm8_for_update_no_pk",
        MetaData(),
        Column("first_col", Integer, nullable=False),
        Column("second_col", String(20)),
    )

    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = "dm"
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        dialect = adapter.sync_engine.dialect
        single_sql = str(
            select(no_pk_table)
            .with_for_update(skip_locked=True, of=no_pk_table)
            .compile(dialect=dialect)
        )
        assert (
            "FOR UPDATE OF dm8_for_update_no_pk.first_col SKIP LOCKED"
            in single_sql
        )

        combined_sql = str(
            select(_Widget, no_pk_table)
            .with_for_update(skip_locked=True, of=[no_pk_table, _Widget])
            .compile(dialect=dialect)
        )
        assert "dm8_for_update_no_pk.first_col" in combined_sql
        assert "dm8_adapter_widgets.id" in combined_sql
        assert "SKIP LOCKED" in combined_sql
    finally:
        asyncio.run(adapter.dispose())


def test_dm8_engine_adapter_raises_for_columnless_for_update_target() -> None:
    """完全没有列可用于 OF 时应显式报 CompileError，而不是生成空目标。"""
    columnless = Table("dm8_for_update_columnless", MetaData())

    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = "dm"
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        statement = (
            select(literal(1)).with_for_update(of=columnless)
        )
        with pytest.raises(CompileError):
            statement.compile(dialect=adapter.sync_engine.dialect)
    finally:
        asyncio.run(adapter.dispose())


def test_dm8_engine_adapter_does_not_render_for_update_in_subquery() -> None:
    """子查询内的 FOR UPDATE 不应被渲染，避免非法嵌套锁子句。"""
    subquery = select(_Widget).with_for_update(skip_locked=True).subquery()

    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = "dm"
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        sql = str(
            select(subquery).compile(dialect=adapter.sync_engine.dialect)
        )
        assert "FOR UPDATE" not in sql
    finally:
        asyncio.run(adapter.dispose())


def test_dm8_engine_adapter_preserves_for_update_nowait() -> None:
    """NOWAIT 是 DM8 支持的合法语法，不能被兼容层吞掉。"""
    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = "dm"
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        sql = str(
            select(_Widget)
            .with_for_update(nowait=True)
            .compile(dialect=adapter.sync_engine.dialect)
        )
        assert "FOR UPDATE NOWAIT" in sql
    finally:
        asyncio.run(adapter.dispose())


def test_dm8_for_update_compiler_is_instance_scoped_and_pg_unchanged() -> None:
    """兼容编译器只装在适配器持有的方言实例上，不污染全局方言类。"""
    original_sqlite_compiler = sqlite.dialect.statement_compiler
    original_postgresql_compiler = postgresql.dialect.statement_compiler

    sync_engine = create_engine("sqlite://", poolclass=StaticPool)
    sync_engine.dialect.name = "dm"
    original_dm_compiler = sync_engine.dialect.statement_compiler
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    try:
        dm_compiler = adapter.sync_engine.dialect.statement_compiler
        assert dm_compiler is not original_dm_compiler
        assert issubclass(dm_compiler, original_dm_compiler)
        assert getattr(dm_compiler, "_dm8_for_update_compatible", False) is True

        # 全局方言类保持原样，其他新引擎 / 未包装实例不受影响。
        assert sqlite.dialect.statement_compiler is original_sqlite_compiler
        assert (
            postgresql.dialect.statement_compiler
            is original_postgresql_compiler
        )
        unwrapped_dialect = sqlite.dialect()
        unwrapped_dialect.name = "dm"
        unwrapped_sql = str(
            select(_Widget)
            .with_for_update(skip_locked=True, of=_Widget)
            .compile(dialect=unwrapped_dialect)
        )
        assert "FOR UPDATE" not in unwrapped_sql

        # PostgreSQL 继续生成完整的 FOR UPDATE OF ... SKIP LOCKED。
        pg_sql = str(
            select(_Widget)
            .with_for_update(skip_locked=True, of=_Widget)
            .compile(dialect=postgresql.dialect())
        )
        assert "FOR UPDATE OF dm8_adapter_widgets SKIP LOCKED" in pg_sql
    finally:
        asyncio.run(adapter.dispose())


@pytest.mark.asyncio
async def test_session_add_all_commits_two_rows_when_dm8_returning_disabled(
    tmp_path: Path,
) -> None:
    """ORM ``add_all`` 在关闭 DM8 executemany RETURNING 后仍须落库两行。"""
    db_path = tmp_path / "dm8_add_all.db"
    sync_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _AdapterTestBase.metadata.create_all(sync_engine)
    # 用 SQLite 替身模拟 dmSQLAlchemy 的声明；适配器初始化后必须关闭它，
    # 从而让 ORM 从多行 RETURNING 退化为逐行插入。
    sync_engine.dialect.name = "dm"
    sync_engine.dialect.insert_executemany_returning = True
    sync_engine.dialect.insert_executemany_returning_sort_by_parameter_order = True

    adapter = Dm8AsyncEngineAdapter(sync_engine)
    session_factory = async_sessionmaker(
        adapter,
        class_=Dm8AsyncSessionAdapter,
        expire_on_commit=False,
        autoflush=False,
    )
    try:
        assert adapter.sync_engine.dialect.insert_executemany_returning is False
        async with session_factory() as session:
            widgets = [
                _Widget(name="batch-1", payload={"n": 1}),
                _Widget(name="batch-2", payload={"n": 2}),
            ]
            session.add_all(widgets)
            await session.commit()

            assert [widget.id for widget in widgets] == [1, 2]
            assert (
                await session.scalar(select(func.count()).select_from(_Widget))
            ) == 2
            names = (
                await session.scalars(select(_Widget.name).order_by(_Widget.id))
            ).all()
            assert names == ["batch-1", "batch-2"]
    finally:
        await adapter.dispose()


@pytest.mark.asyncio
async def test_adapters_are_async_engine_and_session_instances(
    dm8_engine: AsyncEngine, dm8_session_factory
) -> None:
    """现有 `isinstance(db, AsyncSession)` 分支必须继续成立。"""
    assert isinstance(dm8_engine, AsyncEngine)
    async with dm8_session_factory() as session:
        assert isinstance(session, AsyncSession)


@pytest.mark.asyncio
async def test_session_add_commit_get_scalars_refresh(
    dm8_session_factory,
) -> None:
    async with dm8_session_factory() as session:
        widget = _Widget(name="alpha", payload={"键": "值"})
        session.add(widget)
        await session.flush()
        widget_id = widget.id
        assert session.in_transaction() is True
        await session.commit()

        loaded = await session.get(_Widget, widget_id)
        assert loaded is not None
        assert loaded.name == "alpha"
        assert loaded.payload == {"键": "值"}

        loaded.name = "beta"
        await session.flush()
        await session.refresh(loaded)
        assert loaded.name == "beta"

        names = (await session.scalars(select(_Widget.name))).all()
        assert names == ["beta"]
        count = await session.scalar(
            select(func.count()).select_from(_Widget)
        )
        assert count == 1
        assert session.info == {}
        assert session.sync_session is not None


@pytest.mark.asyncio
async def test_session_rollback_discards_pending_changes(
    dm8_session_factory,
) -> None:
    async with dm8_session_factory() as session:
        session.add(_Widget(name="persisted", payload={}))
        await session.commit()

    session = dm8_session_factory()
    try:
        session.add(_Widget(name="discarded", payload={}))
        await session.flush()
        assert (
            await session.scalar(select(func.count()).select_from(_Widget))
        ) == 2
        await session.rollback()
        assert (
            await session.scalar(select(func.count()).select_from(_Widget))
        ) == 1
        session.expire_all()
        assert session.sync_session is not None
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_session_run_sync_and_begin_context(dm8_session_factory) -> None:
    async with dm8_session_factory() as session:
        value = await session.run_sync(
            lambda sync_session: sync_session.scalar(text("SELECT 41 + 1"))
        )
        assert value == 42

    # run_sync 会触发 autobegin，必须换一个干净会话才能显式 begin()
    async with dm8_session_factory() as session:
        async with session.begin():
            session.add(_Widget(name="in-tx", payload={"a": 1}))
        assert (
            await session.scalar(select(func.count()).select_from(_Widget))
        ) == 1


@pytest.mark.asyncio
async def test_session_delete_and_expunge(dm8_session_factory) -> None:
    async with dm8_session_factory() as session:
        widget = _Widget(name="to-delete", payload={})
        session.add(widget)
        await session.commit()
        await session.delete(widget)
        await session.commit()
        assert widget not in session

        other = _Widget(name="to-expunge", payload={})
        session.add(other)
        session.expunge(other)
        assert other not in session
        await session.rollback()


@pytest.mark.asyncio
async def test_engine_begin_connect_and_connection_run_sync(
    dm8_engine: AsyncEngine,
) -> None:
    async with dm8_engine.begin() as conn:
        assert isinstance(conn, Dm8AsyncConnectionAdapter)
        await conn.execute(text("CREATE TABLE probe (id INTEGER PRIMARY KEY)"))

    async with dm8_engine.connect() as conn:
        await conn.execute(text("INSERT INTO probe (id) VALUES (1)"))
        value = await conn.scalar(text("SELECT COUNT(*) FROM probe"))
        assert value == 1

        def _read(sync_conn, expected: int) -> int:
            return sync_conn.execute(text("SELECT id FROM probe")).scalar_one() + expected

        assert await conn.run_sync(_read, 41) == 42
        await conn.rollback()


@pytest.mark.asyncio
async def test_engine_begin_rolls_back_on_exception(dm8_engine: AsyncEngine) -> None:
    async with dm8_engine.begin() as conn:
        await conn.execute(text("CREATE TABLE probe_tx (id INTEGER PRIMARY KEY)"))

    with pytest.raises(RuntimeError):
        async with dm8_engine.begin() as conn:
            await conn.execute(text("INSERT INTO probe_tx (id) VALUES (1)"))
            raise RuntimeError("boom")

    async with dm8_engine.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM probe_tx")) == 0


@pytest.mark.asyncio
async def test_init_db_creates_all_orm_tables_with_dm8_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``init_db`` 在 DM8 适配器下也要能建出 Base.metadata 的全部表。"""
    db_path = tmp_path / "dm8_init.db"
    sync_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    monkeypatch.setattr(session_module, "engine", adapter)
    monkeypatch.setattr(session_module.settings, "ENVIRONMENT", "development")

    try:
        await session_module.init_db()
        created_tables = set(inspect(sync_engine).get_table_names())
    finally:
        await adapter.dispose()

    metadata_tables = set(Base.metadata.tables)
    assert len(metadata_tables) >= 58
    assert metadata_tables <= created_tables, sorted(metadata_tables - created_tables)


@pytest.mark.asyncio
async def test_init_db_skips_pg_gin_index_under_dm8_dialect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``init_db`` 也走同一 DDL 编译链：DM8 方言下 candidates 的 GIN 索引必须跳过。"""
    db_path = tmp_path / "dm8_init_gin.db"
    sync_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # 仅改方言名以模拟 DM8；底层仍用 SQLite 验证 DDL 编译链。DM8 的
    # ``SELECT 1 FROM DUAL`` 是合法空操作，SQLite 需要先准备 DUAL 表。
    sync_engine.dialect.name = "dm"
    with sync_engine.begin() as connection:
        connection.execute(text("CREATE TABLE DUAL (dummy INTEGER)"))
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    monkeypatch.setattr(session_module, "engine", adapter)
    monkeypatch.setattr(session_module.settings, "ENVIRONMENT", "development")

    try:
        await session_module.init_db()
        index_names = {
            row["name"] for row in inspect(sync_engine).get_indexes("candidates")
        }
    finally:
        await adapter.dispose()

    assert "ix_candidates_attrs_gin" not in index_names
    assert "ix_candidates_project_created" in index_names


# ---------------------------------------------------------------------------
# 4. 严格线程亲和 / 取消 / 缓冲结果 / SAVEPOINT / 连接池 / Alembic 回归
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_strict_sqlite_enforces_per_session_owner_threads(
    strict_dm8_session_factory,
) -> None:
    """``check_same_thread=True`` 下会话仍可用，且每个会话固定在自己的线程。"""
    async with strict_dm8_session_factory() as first, strict_dm8_session_factory() as second:
        event_loop_thread = threading.get_ident()
        first_thread = await first.scalar(text("SELECT dm8_thread_id()"))
        second_thread = await second.scalar(text("SELECT dm8_thread_id()"))

        assert first_thread != event_loop_thread
        assert second_thread != event_loop_thread
        assert first_thread != second_thread
        # 同一会话的后续调用必须回到同一个 owner 线程。
        assert await first.scalar(text("SELECT dm8_thread_id()")) == first_thread
        assert await second.scalar(text("SELECT dm8_thread_id()")) == second_thread


@pytest.mark.asyncio
async def test_io_cancellation_waits_for_owner_thread_before_propagating(
    strict_dm8_session_factory,
) -> None:
    """取消不能把同步驱动调用丢在后台；等待它真正结束后会话仍可用。"""
    async with strict_dm8_session_factory() as session:
        started_at = time.monotonic()
        task = asyncio.create_task(session.scalar(text("SELECT dm8_sleep_ms(200)")))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        elapsed = time.monotonic() - started_at
        assert elapsed >= 0.15, "取消应在底层同步调用结束后才传播"

        # worker 锁已释放，同一会话可以继续使用（严格线程检查仍通过）。
        assert await session.scalar(text("SELECT 7")) == 7
        await session.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["connect", "begin"])
async def test_cancelled_acquisition_closes_connection_on_owner_thread(
    strict_dm8_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
) -> None:
    """取消发生在 ``engine.connect()`` 期间时，已获取的连接仍须在 owner 线程关闭。"""
    adapter = strict_dm8_engine
    assert isinstance(adapter, Dm8AsyncEngineAdapter)
    acquired: list[Any] = []
    close_threads: list[int] = []
    event_loop_thread = threading.get_ident()

    original_connect = adapter.sync_engine.connect
    original_close = Connection.close

    def slow_connect(*args: Any, **kwargs: Any) -> Any:
        # 让取消落在「连接已经建立、结果还没交回事件循环」的窗口里。
        time.sleep(0.2)
        connection = original_connect(*args, **kwargs)
        acquired.append(connection)
        return connection

    def tracking_close(self: Connection) -> None:
        close_threads.append(threading.get_ident())
        original_close(self)

    monkeypatch.setattr(adapter.sync_engine, "connect", slow_connect)
    monkeypatch.setattr(Connection, "close", tracking_close)

    async def consume() -> None:
        async with getattr(adapter, entrypoint)():
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(acquired) == 1
    assert acquired[0].closed is True, "取消后必须关闭已获取的连接"
    assert close_threads, "连接必须在 owner worker 上关闭"
    assert all(thread != event_loop_thread for thread in close_threads)


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_begin_cleanup(
    strict_dm8_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``session.begin()`` 期间连续两次取消，清理仍必须完整跑完。"""
    from sqlalchemy.orm.session import SessionTransaction

    acquire_started = threading.Event()
    cleanup_started = threading.Event()
    cleanup_finished = threading.Event()

    original_enter = SessionTransaction.__enter__
    original_exit = SessionTransaction.__exit__

    def slow_enter(self: Any) -> Any:
        result = original_enter(self)
        acquire_started.set()
        # 第一次取消落在这个窗口：事务已创建，但 ``run`` 还没把结果交回。
        time.sleep(0.15)
        return result

    def slow_exit(self: Any, *args: Any) -> Any:
        cleanup_started.set()
        # 第二次取消落在清理窗口：必须等回滚/关闭真正完成后才传播取消。
        time.sleep(0.2)
        try:
            return original_exit(self, *args)
        finally:
            cleanup_finished.set()

    monkeypatch.setattr(SessionTransaction, "__enter__", slow_enter)
    monkeypatch.setattr(SessionTransaction, "__exit__", slow_exit)

    async with strict_dm8_session_factory() as session:
        async def enter_begin() -> None:
            async with session.begin():
                pass

        task = asyncio.create_task(enter_begin())
        deadline = time.monotonic() + 2.0
        while not acquire_started.is_set():
            if time.monotonic() > deadline:
                pytest.fail("session.begin() 从未进入可取消的窗口")
            await asyncio.sleep(0.01)
        task.cancel()

        deadline = time.monotonic() + 2.0
        while not cleanup_started.is_set():
            if time.monotonic() > deadline:
                pytest.fail("第一次取消后清理从未开始")
            await asyncio.sleep(0.01)

        assert acquire_started.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert cleanup_finished.is_set(), "第二次取消不能打断 owner 线程上的清理"
        assert session.in_transaction() is False
        assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
async def test_buffered_results_are_consumable_on_event_loop_thread(
    strict_dm8_session_factory,
) -> None:
    """``execute`` / ``scalars`` 返回纯内存结果，会话关闭后仍可消费。"""
    async with strict_dm8_session_factory() as session:
        session.add_all(
            [
                _Widget(name="alpha", payload={"n": 1}),
                _Widget(name="beta", payload={"n": 2}),
            ]
        )
        await session.commit()
        result = await session.execute(
            select(_Widget.id, _Widget.name).order_by(_Widget.id)
        )
        scalar_result = await session.scalars(
            select(_Widget.name).order_by(_Widget.id)
        )

    # 会话已关闭：仍能读取全部内容，证明没有把 live cursor 带回事件循环线程。
    assert isinstance(result, Dm8BufferedResult)
    rows = result.fetchall()
    assert [row.name for row in rows] == ["alpha", "beta"]
    assert scalar_result.all() == ["alpha", "beta"]

    async with strict_dm8_session_factory() as session:
        assert (
            await session.execute(
                select(_Widget.name).order_by(_Widget.id)
            )
        ).first().name == "alpha"
        assert (
            await session.execute(
                select(_Widget.name).order_by(_Widget.id)
            )
        ).fetchone().name == "alpha"
        assert (
            await session.execute(
                select(_Widget.name).where(_Widget.name == "beta")
            )
        ).one().name == "beta"
        assert (
            await session.execute(
                select(_Widget.name).where(_Widget.name == "missing")
            )
        ).one_or_none() is None
        assert await session.scalar(select(func.count()).select_from(_Widget)) == 2
        assert (
            await session.execute(select(_Widget).where(_Widget.name == "alpha"))
        ).scalar_one().id == rows[0].id
        assert (
            await session.execute(select(_Widget).where(_Widget.name == "missing"))
        ).scalar_one_or_none() is None
        mappings = (
            await session.execute(
                select(_Widget.name, _Widget.payload).order_by(_Widget.id)
            )
        ).mappings().all()
        assert mappings[0]["name"] == "alpha"
        dml = await session.execute(
            _Widget.__table__.update()
            .where(_Widget.name == "alpha")
            .values(name="alpha-updated")
        )
        assert dml.rowcount == 1
        assert dml.returns_rows is False
        await session.commit()


@pytest.mark.asyncio
async def test_failed_commit_rolls_back_and_session_stays_usable(
    strict_dm8_session_factory,
) -> None:
    """提交失败必须干净回滚：不留悬挂事务，也不污染后续查询。"""
    async with strict_dm8_session_factory() as session:
        session.add(_UniqueWidget(name="duplicate"))
        await session.commit()

        session.add(_UniqueWidget(name="duplicate"))
        with pytest.raises(IntegrityError):
            await session.commit()

        assert session.in_transaction() is False
        assert (
            await session.scalar(select(func.count()).select_from(_UniqueWidget))
        ) == 1
        # 回滚后仍可继续写：证明会话状态健康。
        session.add(_UniqueWidget(name="unique"))
        await session.commit()
        assert (
            await session.scalar(select(func.count()).select_from(_UniqueWidget))
        ) == 2


@pytest.mark.asyncio
async def test_begin_nested_savepoint_commit_and_rollback(
    strict_dm8_session_factory,
) -> None:
    """``begin_nested()`` 必须生成真正的 SAVEPOINT（DM8 同样依赖该能力）。"""
    async with strict_dm8_session_factory() as session:
        session.add(_Widget(name="outer", payload={}))
        await session.flush()

        with pytest.raises(RuntimeError, match="rollback savepoint"):
            async with session.begin_nested():
                session.add(_Widget(name="inner-rolled-back", payload={}))
                await session.flush()
                raise RuntimeError("rollback savepoint")

        async with session.begin_nested():
            session.add(_Widget(name="inner-committed", payload={}))
            await session.flush()

        await session.commit()
        names = (
            await session.scalars(select(_Widget.name).order_by(_Widget.name))
        ).all()

    assert names == ["inner-committed", "outer"]


@pytest.mark.asyncio
async def test_explicit_commit_inside_begin_contexts(
    strict_dm8_session_factory,
) -> None:
    """``async with session.begin()`` 内显式 commit 后，退出上下文不能重复提交。"""
    async with strict_dm8_session_factory() as session:
        async with session.begin():
            session.add(_Widget(name="explicit-outer", payload={}))
            await session.commit()

        # 外层上下文已结束；此时再开 SAVEPOINT 并在其中显式 commit。
        async with session.begin_nested():
            session.add(_Widget(name="explicit-nested", payload={}))
            await session.commit()

        names = (
            await session.scalars(select(_Widget.name).order_by(_Widget.name))
        ).all()

    assert names == ["explicit-nested", "explicit-outer"]


@pytest.mark.parametrize("pool_mode", ["auto", "pooled", "null"])
def test_dm8_engine_kwargs_always_forces_null_pool(
    monkeypatch: pytest.MonkeyPatch, pool_mode: str
) -> None:
    """DM8 无论 DB_POOL_MODE 怎么配，都必须用 NullPool（线程亲和）。"""
    monkeypatch.setattr(session_module.settings, "DB_POOL_MODE", pool_mode)
    monkeypatch.setattr(session_module, "celery_runtime", lambda: None)

    kwargs = session_module._dm8_engine_kwargs()
    assert kwargs["poolclass"] is NullPool
    assert kwargs["pool_pre_ping"] is False


def test_alembic_env_uses_sync_engine_branch_for_dm8(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """DM8 的 Alembic 迁移必须走同步 ``create_engine`` 分支，而非 asyncio。"""
    from alembic import command
    from alembic.config import Config

    import app.config as config_module

    db_path = tmp_path / "alembic_dm8_sync.db"
    monkeypatch.setattr(
        config_module.settings, "DATABASE_URL", f"sqlite:///{db_path.as_posix()}"
    )
    # env.py 用 is_dm8_url 选择分支；SQLite 引擎可验证同步分支本身可执行。
    monkeypatch.setattr(config_module, "is_dm8_url", lambda _url: True)

    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    # ``stamp`` 只写 alembic_version，不执行任何迁移 DDL；足以证明 env.py 选中
    # 了同步引擎分支（若走 async_engine_from_config，sqlite:// 会直接报错）。
    command.stamp(cfg, "head")

    assert db_path.exists()
    probe = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        assert "alembic_version" in inspect(probe).get_table_names()
    finally:
        probe.dispose()


def test_alembic_registers_dm_dialect_impl() -> None:
    """Alembic 必须能为 ``dm`` 方言解析迁移实现，而不是抛 KeyError。"""
    from alembic.ddl.impl import DefaultImpl
    from alembic.runtime.migration import MigrationContext

    from app.database.dm8_alembic import DamengAliasImpl, DamengImpl

    dm_dialect = _MockDm8Dialect()
    assert DefaultImpl.get_by_dialect(dm_dialect) is DamengImpl
    context = MigrationContext.configure(dialect=dm_dialect)
    assert isinstance(context.impl, DamengImpl)

    dameng_dialect = _MockDm8Dialect()
    dameng_dialect.name = "dameng"
    assert DefaultImpl.get_by_dialect(dameng_dialect) is DamengAliasImpl


# ---------------------------------------------------------------------------
# 5. 非 sqlite/pg 方言 fallback 不得吞掉无关 IntegrityError
# ---------------------------------------------------------------------------


def test_is_unique_violation_error_classifies_dialects_only() -> None:
    """只把明确的唯一约束冲突判为 True，CHECK/NOT NULL/外键必须为 False。"""
    import sqlite3

    def wrap(orig: BaseException) -> IntegrityError:
        return IntegrityError("INSERT INTO probe ...", {}, orig)

    class _PgUniqueViolation(Exception):
        sqlstate = "23505"

    class _DmUniqueViolation(Exception):
        code = -6602

    class UniqueViolationError(Exception):
        """asyncpg 风格类名。"""

    assert is_unique_violation_error(
        wrap(sqlite3.IntegrityError("UNIQUE constraint failed: probe.id"))
    )
    assert is_unique_violation_error(
        wrap(sqlite3.IntegrityError("PRIMARY KEY constraint failed: probe.id"))
    )
    assert is_unique_violation_error(wrap(_PgUniqueViolation("duplicate key")))
    assert is_unique_violation_error(wrap(UniqueViolationError("duplicate key")))
    assert is_unique_violation_error(
        wrap(_DmUniqueViolation("-6602: violate unique constraint"))
    )

    assert not is_unique_violation_error(
        wrap(sqlite3.IntegrityError("CHECK constraint failed: probe_guard"))
    )
    assert not is_unique_violation_error(
        wrap(sqlite3.IntegrityError("NOT NULL constraint failed: probe.id"))
    )
    assert not is_unique_violation_error(
        wrap(sqlite3.IntegrityError("FOREIGN KEY constraint failed"))
    )


@pytest.mark.asyncio
async def test_idempotency_matching_row_plus_unrelated_constraint_reraises(
    service_dm8_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有同 scope/key 行时，无关 CHECK 冲突仍必须上抛，不能误判为重复。"""
    monkeypatch.setattr(idempotency_service, "_dialect_name", lambda _db: "dm")
    values = {
        "scope": "u:POST:/api/v1/tasks",
        "key": "k-check-guard",
        "request_hash": "h" * 64,
        "state": "IN_PROGRESS",
        "response_status": None,
        "response_body": None,
        "user_id": None,
        "resource_type": None,
        "resource_id": None,
        "expires_at": utcnow() + timedelta(hours=1),
    }
    async with service_dm8_session_factory() as session:
        assert await idempotency_service._try_insert(session, values) is True

        # 用触发器模拟一个与唯一键无关的 CHECK 失败：此时目标行确实存在，
        # 旧实现会先查到重复行而静默返回 False。
        await session.execute(
            text(
                "CREATE TRIGGER reject_idempotency_insert "
                "BEFORE INSERT ON idempotency_keys "
                "BEGIN "
                "SELECT RAISE(ABORT, 'CHECK constraint failed: synthetic_guard'); "
                "END"
            )
        )
        with pytest.raises(IntegrityError) as excinfo:
            await idempotency_service._try_insert(session, values)
        assert "CHECK constraint failed" in str(excinfo.value.orig)


@pytest.mark.asyncio
async def test_idempotency_bind_value_text_cannot_mask_unrelated_constraint(
    service_dm8_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """绑定参数里的 ``unique constraint failed`` 不能把 NOT NULL 误判为唯一冲突。"""
    monkeypatch.setattr(idempotency_service, "_dialect_name", lambda _db: "dm")
    values = {
        "scope": "u:POST:/api/v1/tasks",
        # SQLAlchemy 的 str(exc) 会把绑定值带进 [parameters: ...]；该短语不能被
        # 当成驱动诊断信息，否则下面的 NOT NULL 违反会被重复行检查吞掉。
        "key": "k-unique constraint failed-in-bind-value",
        "request_hash": "h" * 64,
        "state": "IN_PROGRESS",
        "response_status": None,
        "response_body": None,
        "user_id": None,
        "resource_type": None,
        "resource_id": None,
        "expires_at": utcnow() + timedelta(hours=1),
    }
    async with service_dm8_session_factory() as session:
        assert await idempotency_service._try_insert(session, values) is True

        values["request_hash"] = None  # NOT NULL 违反；同 scope/key 行确实存在
        with pytest.raises(IntegrityError) as excinfo:
            await idempotency_service._try_insert(session, values)
        assert "NOT NULL constraint failed" in str(excinfo.value.orig)
        assert "unique constraint failed" not in str(excinfo.value.orig)


@pytest.mark.asyncio
async def test_idempotency_fallback_reraises_unrelated_integrity_error(
    service_dm8_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(idempotency_service, "_dialect_name", lambda _db: "dm")
    values = {
        "scope": "u:POST:/api/v1/tasks",
        "key": "k-unrelated",
        "request_hash": None,  # NOT NULL 违反，与幂等键冲突无关
        "state": "IN_PROGRESS",
        "response_status": None,
        "response_body": None,
        "user_id": None,
        "resource_type": None,
        "resource_id": None,
        "expires_at": utcnow() + timedelta(hours=1),
    }
    async with service_dm8_session_factory() as session:
        with pytest.raises(IntegrityError):
            await idempotency_service._try_insert(session, values)

        # 真正的重复仍要返回 False（不能因为收紧异常处理而误伤）。
        values["request_hash"] = "h" * 64
        assert await idempotency_service._try_insert(session, values) is True
        assert await idempotency_service._try_insert(session, values) is False


@pytest.mark.asyncio
async def test_artifact_lineage_fallback_reraises_unrelated_integrity_error(
    service_dm8_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(artifact_writer_service, "_dialect_name", lambda _db: "dm")
    async with service_dm8_session_factory() as session:
        with pytest.raises(IntegrityError):
            await artifact_writer_service._insert_lineage_ignore_conflict(
                session,
                project_id=None,  # NOT NULL 违反，与 (input, output) 唯一键无关
                input_version_id="in-unrelated",
                output_version_id="out-unrelated",
                created_by="user-1",
            )


@pytest.mark.asyncio
async def test_uploads_fallback_reraises_when_update_matches_no_row(
    service_dm8_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uploads_service, "_dialect_name", lambda _db: "dm")
    async with service_dm8_session_factory() as session:
        upload_session = UploadSession(
            project_id="project-1",
            created_by="user-1",
            declared_filename="payload.bin",
            declared_size=1,
            object_key="uploads/payload.bin",
            part_size=1,
            state="CREATED",
        )
        session.add(upload_session)
        await session.commit()

        with pytest.raises(IntegrityError):
            await uploads_service._persist_part_row(
                session,
                session=upload_session,
                part_number=1,
                etag=None,  # NOT NULL 违反；UPDATE 不会命中任何行
                written=1,
            )
