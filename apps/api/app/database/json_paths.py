# apps/api/app/database/json_paths.py
"""跨方言的 JSON 字符串路径表达式。

历史代码用 ``Task.extra_data["a"]["b"].as_string()`` 做过滤，这在 PostgreSQL /
SQLite 上工作正常，但达梦 8（DM8）没有等价的嵌套 JSON 运算符：``dmSQLAlchemy``
对两级下标很可能分别编译成 ``JSON_VALUE(...)``，对 ``JSON_VALUE`` 的返回值再做
``JSON_VALUE`` 会静默返回 NULL，导致查询条件永远不成立、结果被无声过滤掉。

本模块把「取 JSON 文本值」收敛成一个方言感知的表达式：

* PostgreSQL：``col ->> 'a' ->> 'b'``；
* SQLite：``json_extract(col, '$.a.b')``；
* DM8：单层 ``JSON_VALUE(col, '$.a.b')``（整条路径一次传入，不嵌套函数）。

用法：``json_string_path(Task.extra_data, "domain", "candidate_id") == value``。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import String, func
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement


class JsonStringPath(FunctionElement):
    """把 JSON 列中的多级路径取为字符串的 SQL 表达式。"""

    inherit_cache = False
    type = String()

    def __init__(self, column: Any, path: tuple[str, ...]) -> None:
        self.column = column
        self.path = path
        super().__init__(column)


def _dm_path(path: tuple[str, ...]) -> str:
    """构造达梦 ``JSON_VALUE`` 的单层 JSON path（简单标识符键）。"""
    return "$." + ".".join(path)


@compiles(JsonStringPath, "postgresql")
def _compile_json_string_path_pg(element: JsonStringPath, compiler, **kw) -> str:
    expr = element.column
    last = len(element.path) - 1
    for index, key in enumerate(element.path):
        expr = expr.op("->>" if index == last else "->")(key)
    return compiler.process(expr, **kw)


@compiles(JsonStringPath, "sqlite")
def _compile_json_string_path_sqlite(element: JsonStringPath, compiler, **kw) -> str:
    return compiler.process(
        func.json_extract(element.column, _dm_path(element.path)), **kw
    )


@compiles(JsonStringPath, "dm")
@compiles(JsonStringPath, "dameng")
def _compile_json_string_path_dm(element: JsonStringPath, compiler, **kw) -> str:
    path = _dm_path(element.path).replace("'", "''")
    return (
        f"JSON_VALUE({compiler.process(element.column, **kw)}, '{path}')"
    )


def json_string_path(column: Any, *path: str) -> JsonStringPath:
    """返回 ``column`` 上按 ``path`` 取字符串值的跨方言表达式。"""
    if not path:
        raise ValueError("json_string_path requires at least one path element")
    return JsonStringPath(column, tuple(path))


__all__ = ["JsonStringPath", "json_string_path"]
