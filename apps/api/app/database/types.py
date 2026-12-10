# apps/api/app/database/types.py
"""跨方言列类型（PostgreSQL / SQLite / 达梦 8）。

项目默认运行在 PostgreSQL（asyncpg）与 SQLite（aiosqlite）；私有化交付环境还要
支持达梦 8（DM8）。DM8 官方方言 ``dmSQLAlchemy`` 没有 PostgreSQL 的
``JSONB`` / ``ARRAY`` / ``UUID`` 专有类型，因此模型层统一通过本模块的
``TypeDecorator`` 收敛：

* **PostgreSQL**：保持原有专有类型与 DDL（``JSONB`` / ``ARRAY`` / ``UUID``），
  现有库结构和索引不发生漂移；
* **DM8**：落到 ``Text``（DM8 下编译为 CLOB），由 Python 侧完成 JSON
  序列化/反序列化；
* **SQLite**：JSON 落到通用 ``sa.JSON``，数组/UUID 落到 ``Text``/``String(36)``。

除显式使用 ``Portable*`` 的列之外，历史模型里大量使用通用 ``sa.JSON``。DM8 方言
并不认识通用 ``JSON`` 类型，因此本模块额外注册了 DM 方言的编译钩子，把
``JSON``/``JSONB`` 统一编译成 ``CLOB``。同时 :func:`install_dm8_json_processors`
会在引擎创建时把 DM 方言对 ``JSON`` 的类型映射替换为本模块的 DM-aware 实现，
避免官方驱动默认处理器把 ``list`` 原样传入、或把 JSON 文本原样读出——这不影响
PostgreSQL/SQLite，也不改变任何模型声明。
"""

from __future__ import annotations

import json
import uuid as uuid_module
from typing import Any, Optional

from sqlalchemy import JSON, String, Text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateIndex
from sqlalchemy.sql import elements, operators
from sqlalchemy.sql.elements import BinaryExpression
from sqlalchemy.types import TypeDecorator


#: 达梦方言在不同版本里的 dialect name；驱动名兜底用于自定义 dialect 实例。
_DM8_DIALECT_NAMES = frozenset({"dm", "dameng"})
_DM8_DRIVER_NAMES = frozenset({"dmpython", "dm"})


def _dialect_name(dialect: Any) -> str:
    return (getattr(dialect, "name", "") or "").lower()


def _is_dm8_dialect(dialect: Any) -> bool:
    """判断 dialect 是否为达梦 8（按方言名，其次按驱动名）。"""
    if _dialect_name(dialect) in _DM8_DIALECT_NAMES:
        return True
    driver = (getattr(dialect, "driver", "") or "").lower()
    return driver in _DM8_DRIVER_NAMES


def _json_dumps(value: Any) -> str:
    """统一的 JSON 文本序列化；日期等非原生类型退化为字符串。"""
    return json.dumps(value, ensure_ascii=False, default=str)


class PortableJSON(TypeDecorator):
    """跨方言 JSON 列。

    PostgreSQL 编译为 ``JSONB``（保持 GIN 索引等 PG 能力），DM8 编译为
    ``Text``（即 CLOB）并在 Python 侧 JSON 编解码，SQLite 使用通用 ``JSON``。
    """

    impl = JSON
    cache_ok = True

    def __init__(self, none_as_null: bool = False) -> None:
        # ``load_dialect_impl`` 会换成 JSONB / Text / JSON，``self.impl`` 上的
        # ``none_as_null`` 不能作为唯一来源；单独保存一份，方言切换时不会丢。
        # 这里用公开属性名而不是 ``_none_as_null``：SQLAlchemy 的
        # ``TypeEngine._static_cache_key`` 只遍历构造函数参数对应的公开属性，
        # 私有属性不会进入缓存键，会让 ``none_as_null=True/False`` 两个实例
        # 在编译缓存中互相复用 bind processor。
        super().__init__(none_as_null=none_as_null)
        self.none_as_null = bool(none_as_null)

    def load_dialect_impl(self, dialect):
        if _dialect_name(dialect) == "postgresql":
            return dialect.type_descriptor(
                postgresql.JSONB(none_as_null=self.none_as_null)
            )
        if _is_dm8_dialect(dialect):
            return dialect.type_descriptor(Text())
        return dialect.type_descriptor(JSON(none_as_null=self.none_as_null))

    def process_bind_param(self, value: Any, dialect) -> Any:
        if _is_dm8_dialect(dialect):
            # 与 SQLAlchemy ``JSON`` 的语义保持一致：
            # * ``JSON.NULL`` 表示 JSON 文本 ``null``（即使 none_as_null=True）；
            # * ``elements.Null()`` 表示 SQL NULL；
            # * Python ``None`` 在 none_as_null=True 时落 SQL NULL，否则落
            #   JSON 文本 ``null``。
            if value is JSON.NULL:
                return "null"
            if isinstance(value, elements.Null):
                return None
            if value is None:
                return None if self.none_as_null else "null"
            return _json_dumps(value)
        # PG / SQLite 交给各自的 JSON/JSONB 实现，``none_as_null`` 已通过
        # ``load_dialect_impl`` 传下去。
        return value

    def process_result_value(self, value: Any, dialect) -> Any:
        if _is_dm8_dialect(dialect) and value is not None:
            if isinstance(value, (bytes, bytearray)):
                value = value.decode("utf-8")
            if isinstance(value, str):
                return json.loads(value)
        return value


class PortableStringArray(TypeDecorator):
    """跨方言字符串数组列。

    PostgreSQL 保持 ``ARRAY(String)``；DM8 / SQLite 编译为 JSON 文本 ``Text``。
    """

    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if _dialect_name(dialect) == "postgresql":
            return dialect.type_descriptor(postgresql.ARRAY(String()))
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value: Any, dialect) -> Any:
        if _dialect_name(dialect) == "postgresql":
            return value
        if value is None:
            return None
        return _json_dumps(list(value))

    def process_result_value(self, value: Any, dialect) -> Any:
        if _dialect_name(dialect) == "postgresql":
            return value
        if value is None:
            return None
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8")
        if isinstance(value, str):
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else [parsed]
        return value


class PortableUUID(TypeDecorator):
    """跨方言 UUID 列。

    PostgreSQL 使用原生 ``UUID``；DM8 / SQLite 使用 ``String(36)``，并统一
    以字符串形态进出，兼容现有以 ``String(36)`` 存储主键/外键的代码。
    """

    impl = String(36)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if _dialect_name(dialect) == "postgresql":
            return dialect.type_descriptor(postgresql.UUID(as_uuid=False))
        return dialect.type_descriptor(String(36))

    def process_bind_param(self, value: Any, dialect) -> Optional[str]:
        if value is None:
            return None
        return str(value)

    def process_result_value(self, value: Any, dialect) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, uuid_module.UUID):
            return str(value)
        return str(value)


class _Dm8JSON(JSON):
    """DM8 上通用 ``sa.JSON`` 列的方言实现：显式 UTF-8 JSON 文本编解码。

    不依赖 ``dmSQLAlchemy`` 版本的默认 JSON 处理器（不同版本对 list/dict
    的绑定与结果处理不一致），同时保留 ``JSON`` 的比较器（``col["k"]`` 等）。
    """

    cache_ok = True

    def bind_processor(self, dialect):  # noqa: ARG002
        none_as_null = self.none_as_null

        def process(value: Any) -> Optional[str]:
            # 语义与 ``PortableJSON`` / SQLAlchemy ``JSON`` 保持一致：
            # JSON.NULL -> JSON 文本 ``null``；elements.Null() -> SQL NULL。
            if value is JSON.NULL:
                return "null"
            if isinstance(value, elements.Null):
                return None
            if value is None:
                return None if none_as_null else "null"
            return _json_dumps(value)

        return process

    def result_processor(self, dialect, coltype):  # noqa: ARG002
        def process(value: Any) -> Any:
            if value is None:
                return None
            if isinstance(value, (bytes, bytearray)):
                value = value.decode("utf-8")
            if isinstance(value, str):
                return json.loads(value)
            return value

        return process


def install_dm8_json_processors(dialect: Any) -> None:
    """把 DM8 方言的通用 ``sa.JSON`` 映射到 :class:`_Dm8JSON`。

    只在 DM8 方言上生效；必须在使用任何 JSON 列之前调用（引擎创建时）。
    """
    if not _is_dm8_dialect(dialect):
        return
    colspecs = dict(getattr(dialect, "colspecs", {}) or {})
    colspecs[JSON] = _Dm8JSON
    colspecs[postgresql.JSONB] = _Dm8JSON
    dialect.colspecs = colspecs


# ---------------------------------------------------------------------------
# DM8 通用类型编译钩子
# ---------------------------------------------------------------------------
# 历史模型声明的是 ``sa.JSON``（PG 上为 ``json`` 而非 ``jsonb``）。如果不做处理，
# DM8 方言会尝试编译 ``JSON`` 关键字，而达梦没有这个类型名。这里把 JSON/JSONB
# 在 DM 方言下统一编译为 CLOB；Python 侧的序列化由上述处理器完成。
@compiles(JSON, "dm")
@compiles(JSON, "dameng")
def _compile_json_as_clob_on_dm(element, compiler, **kwargs) -> str:  # noqa: ARG001
    return "CLOB"


@compiles(_Dm8JSON, "dm")
@compiles(_Dm8JSON, "dameng")
def _compile_dm8_json_as_clob_on_dm(element, compiler, **kwargs) -> str:  # noqa: ARG001
    return "CLOB"


@compiles(postgresql.JSONB, "dm")
@compiles(postgresql.JSONB, "dameng")
def _compile_jsonb_as_clob_on_dm(element, compiler, **kwargs) -> str:  # noqa: ARG001
    return "CLOB"


# ---------------------------------------------------------------------------
# DM8 布尔 IS 归一化
# ---------------------------------------------------------------------------
# dmSQLAlchemy 2.0.17 把 ``col.is_(True)`` 编译为 ``col IS 1``，而 DM8 的
# ``IS`` 只接受 ``NULL`` / ``NOT NULL``，会在健康检查等查询上直接报
# ``[CODE:-2007]``。这里只拦截右操作数是 ``True_`` / ``False_`` 字面量节点的
# ``IS`` / ``IS NOT``；``BindParameter`` 是运行时绑定值，不参与改写。
# * ``col.is_(True)``   -> ``((col) IS NOT NULL AND (col) = 1)``
# * ``col.is_(False)``  -> ``((col) IS NOT NULL AND (col) = 0)``
# * ``col.is_not(True)`` -> ``((col) IS NULL OR (col) <> 1)``
# * ``col.is_not(False)`` -> ``((col) IS NULL OR (col) <> 0)``
# ``is_(True)/is_(False)`` 必须显式排除 NULL：SQL 三值逻辑下 ``NULL = 1`` 是
# NULL，若只写 ``(col = 1)``，复合 ``NOT`` 会得到 NULL 而不是 ``IS TRUE`` 的
# TRUE。``IS NULL`` / ``IS NOT NULL`` 以及其它表达式继续走默认编译器；
# PostgreSQL / SQLite 完全没有注册该规则，输出保持原样。
def _boolean_literal_value(value: Any) -> Optional[bool]:
    """只把 ``True_`` / ``False_`` 字面量节点归一成 Python bool。"""
    if isinstance(value, elements.True_):
        return True
    if isinstance(value, elements.False_):
        return False
    return None


@compiles(BinaryExpression, "dm")
@compiles(BinaryExpression, "dameng")
def _compile_dm8_boolean_is_expression(element, compiler, **kwargs) -> str:
    if element.operator is operators.is_ or element.operator is operators.is_not:
        literal = _boolean_literal_value(element.right)
        if literal is not None:
            left = compiler.process(element.left, **kwargs)
            number = 1 if literal else 0
            if element.operator is operators.is_:
                return f"(({left}) IS NOT NULL AND ({left}) = {number})"
            return f"(({left}) IS NULL OR ({left}) <> {number})"
    return compiler.visit_binary(element, **kwargs)


# ---------------------------------------------------------------------------
# DM8 create_all 跳过 PostgreSQL GIN 索引
# ---------------------------------------------------------------------------
# ``candidates.attrs`` 在 PG 上是 JSONB，GIN 索引是 PG 专有能力；DM8 上该列
# 落到 CLOB，SQLAlchemy 会忽略 ``postgresql_using="gin"`` 而生成普通 B-Tree
# 索引，DM8 直接报 ``[CODE:-3207]``。这里只在 ``CreateIndex`` 的 DM 编译阶段
# 把 PG-only GIN 索引替换为 DM8 可执行的空操作 SQL，不修改共享的
# ``Table.indexes``，因此并发 ``create_all`` 或建表失败都不会污染元数据。
@compiles(CreateIndex, "dm")
@compiles(CreateIndex, "dameng")
def _compile_dm8_create_index(element, compiler, **kwargs) -> str:
    index = element.element
    options = index.dialect_options.get("postgresql", {}) or {}
    if options.get("using") == "gin":
        return "SELECT 1 FROM DUAL"
    return compiler.visit_create_index(element, **kwargs)


__all__ = [
    "PortableJSON",
    "PortableStringArray",
    "PortableUUID",
    "install_dm8_json_processors",
]
