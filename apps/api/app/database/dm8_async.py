# apps/api/app/database/dm8_async.py
"""达梦 8（DM8）同步驱动的异步会话兼容层。

达梦官方 Python 驱动 ``dmPython`` / ``dmSQLAlchemy`` 只提供同步 DB-API 2.0
（``sqlalchemy.orm.Session`` / ``sqlalchemy.engine.Engine``），而本项目 API、
Celery 任务与维护脚本全部按 SQLAlchemy 2.0 ``AsyncSession`` 编写
（``await db.execute(...)`` 等）。本模块把同步会话/引擎包装成异步兼容代理：

* :class:`Dm8AsyncEngineAdapter` —— ``AsyncEngine`` 兼容代理，支持
  ``async with engine.begin()/connect()``、``await engine.dispose()``；
* :class:`Dm8AsyncSessionAdapter` —— ``AsyncSession`` 兼容代理，异步代理
  ``execute/scalar/scalars/get/flush/commit/rollback/refresh/close/run_sync/merge``，
  同步代理（直接继承 ``AsyncSession``）覆盖 ``add/add_all/delete/expire_all/
  expunge/in_transaction/info/sync_session`` 等常用属性。

线程模型（dmPython 声明 ``threadsafety=1``，连接不能跨线程使用）
--------------------------------------------------------------
每个会话/连接持有一个 ``max_workers=1`` 的专用执行器。**创建、使用、关闭**该
会话/连接的所有同步调用都固定提交到这一个线程；``asyncio.Lock`` 保证同一时刻
只有一个调用在途。取消（``CancelledError``）不会把清理逻辑丢在后台：``run`` 会
等待底层同步调用真正结束后再传播取消，``rollback`` / ``close`` 还额外用
``asyncio.shield`` 包住，避免取消竞态把连接留在未知状态。

结果集（不能把游标带回事件循环线程）
------------------------------------
``execute`` / ``scalars`` 在工作线程上立即把结果完整物化（``Result.freeze()``），
事件循环线程拿到的是纯内存缓冲结果，支持 ``fetchall()/fetchone()/first()/one()/
one_or_none()/scalar()/scalar_one()/scalar_one_or_none()/scalars()/mappings()/
rowcount`` 等常用接口，不会触碰仍存活的 DB-API 游标。

注意：本模块不导入 ``dmPython`` / ``dmSQLAlchemy``。只有实际配置了
``dm+dmPython://`` URL 时，SQLAlchemy 才会在 ``create_engine`` 时加载驱动；
默认 PostgreSQL / SQLite 环境与 CI 不受影响。
"""

from __future__ import annotations

import asyncio
import functools
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Optional, TypeVar

from sqlalchemy import Engine
from sqlalchemy.engine import Connection
from sqlalchemy.exc import CompileError
from sqlalchemy.engine.result import IteratorResult, Result, SimpleResultMetaData
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import FromClause

from app.database.types import install_dm8_json_processors


logger = logging.getLogger(__name__)
_T = TypeVar("_T")

_DM8_DIALECT_NAMES = frozenset({"dm", "dameng"})


def _disable_dm8_executemany_returning(dialect: Any) -> None:
    """禁用 DM8 方言不可靠的 executemany + RETURNING 批量插入能力。

    ``dmSQLAlchemy`` 声明 ``insert_executemany_returning=True``，但当
    SQLAlchemy ORM 对 ``Session.add_all([...])`` 走 ``executemany + RETURNING``
    时，``dmPython`` 游标无法返回与输入行数匹配的 RETURNING 结果集，触发
    ``FlushError: Multi-row INSERT statement ... did not produce the correct
    number of INSERTed rows for RETURNING``。

    同时禁用排序版本：ORM 在需要确定性主键回填时会优先检查
    ``insert_executemany_returning_sort_by_parameter_order``，只关掉前者仍可能
    落入同一条多行 RETURNING 路径。两项关闭后 ORM 会退化为逐行插入，单行
    RETURNING 可被 dmPython 正确读取。

    仅作用于 ``dm`` / ``dameng`` 方言；PostgreSQL / SQLite 的批量插入能力不受
    影响。``use_insertmanyvalues`` 无需改动：dmSQLAlchemy 本身已将其设为
    False，且上述开关关闭后 SQLAlchemy 不再选择多行 RETURNING 路径。
    """
    if str(getattr(dialect, "name", "")).lower() not in _DM8_DIALECT_NAMES:
        return
    dialect.insert_executemany_returning = False
    dialect.insert_executemany_returning_sort_by_parameter_order = False


def _install_dm8_for_update_compatibility(dialect: Any) -> None:
    """为 DM8 方言实例安装 FOR UPDATE 编译兼容层。

    ``dmSQLAlchemy`` 的 ``DMCompiler.for_update_clause`` 沿用了 Oracle 的
    ``FOR UPDATE OF <表达式>`` 实现。真实问题在于 ``with_for_update(of=Model)``
    的 ``of`` 会被 ORM 强制转换为 ``Table``，原实现直接 ``self.process(table)``
    且未传 ``ashint=True``，编译结果为空字符串，最终拼出
    ``FOR UPDATE OF  SKIP LOCKED`` 这种残缺子句；DM8 会把 ``SKIP`` 当成 ``OF``
    后的列名，随后在 ``LOCKED`` 处报 ``[CODE:-2007] LOCKED 语法分析出错``。
    DM8 本身支持 ``SKIP LOCKED``，因此修复空目标后必须原样保留它。

    本函数只在 **方言实例** 上替换 ``statement_compiler`` 为子类，不修改
    ``dmSQLAlchemy.DMCompiler`` 等全局类属性，因此未经过
    :class:`Dm8AsyncEngineAdapter` 包装的 DM8 / PostgreSQL / SQLite 引擎都不受
    影响。重复调用是幂等的：已经安装过的方言直接返回。

    兼容策略：

    * ``of`` 为列表达式时按原样编译；
    * ``of`` 为表（含 ORM 实体）时展开其主键列；没有主键的表退而取第一列，
      避免静默丢弃目标导致锁范围错误；完全没有可编译列时抛 ``CompileError``；
    * 只有收集到非空目标时才输出 ``OF ...``；
    * ``NOWAIT`` 与 ``SKIP LOCKED`` 均保留。
    """
    if str(getattr(dialect, "name", "")).lower() not in _DM8_DIALECT_NAMES:
        return

    compiler_cls = getattr(dialect, "statement_compiler", None)
    if compiler_cls is None or getattr(
        compiler_cls, "_dm8_for_update_compatible", False
    ):
        return

    class _Dm8StatementCompiler(compiler_cls):
        """仅覆盖 FOR UPDATE 渲染，其余编译行为全部继承原 DM8 编译器。"""

        _dm8_for_update_compatible = True

        def _compile_columns(
            self, columns: Any, **kw: Any
        ) -> list[str]:
            rendered: list[str] = []
            for column in columns:
                text = self.process(column, **kw)
                if text and text.strip():
                    rendered.append(text.strip())
            return rendered

        def _render_table_target(self, element: FromClause, **kw: Any) -> list[str]:
            """把 ``of=表`` 展开成列；无主键时退到第一列，无列则报错。"""
            # 优先使用主键列；复合主键全部保留。
            primary_key = getattr(element, "primary_key", None)
            if primary_key:
                rendered = self._compile_columns(primary_key, **kw)
                if rendered:
                    return rendered

            # 无主键（或主键全部编译为空）时取表的第一列。不能静默跳过：
            # 单表会退化成锁全表，多目标时会丢掉这张表的锁。
            try:
                table_columns = getattr(element, "columns", ())
            except (AttributeError, NotImplementedError):
                table_columns = ()
            for column in table_columns:
                rendered = self._compile_columns([column], **kw)
                if rendered:
                    return rendered

            raise CompileError(
                "DM8 FOR UPDATE OF target has no compilable primary key "
                f"or column: {element!r}"
            )

        def _render_for_update_targets(self, select: Any, **kw: Any) -> list[str]:
            rendered: list[str] = []
            for element in select._for_update_arg.of or ():
                if isinstance(element, FromClause):
                    # of=Model / of=Table 时展开列。保留 ``表.列`` 限定名：
                    # 领行查询带 ``LEFT JOIN tasks``，两张表都有 ``id``，裸列名
                    # 在 DM8 上会产生歧义。
                    rendered.extend(self._render_table_target(element, **kw))
                elif isinstance(element, ColumnElement):
                    text = self.process(element, **kw)
                    if text and text.strip():
                        rendered.append(text.strip())
                else:
                    # 兜底：其他可编译表达式仍交给原编译器处理。
                    text = self.process(element, **kw)
                    if text and text.strip():
                        rendered.append(text.strip())
            return rendered

        def for_update_clause(self, select: Any, **kw: Any) -> str:
            # 与 Oracle / DM8 原实现一致：子查询不渲染 FOR UPDATE。
            if self.is_subquery():
                return ""
            for_update_arg = getattr(select, "_for_update_arg", None)
            if for_update_arg is None:
                return ""

            clause = " FOR UPDATE"
            targets = self._render_for_update_targets(select, **kw)
            if targets:
                clause += " OF " + ", ".join(targets)
            if for_update_arg.nowait:
                clause += " NOWAIT"
            # 真实 DM8 支持 SKIP LOCKED；保留非阻塞并发领行语义。
            if for_update_arg.skip_locked:
                clause += " SKIP LOCKED"
            return clause

    _Dm8StatementCompiler.__name__ = f"Dm8{compiler_cls.__name__}"
    _Dm8StatementCompiler.__qualname__ = _Dm8StatementCompiler.__name__
    dialect.statement_compiler = _Dm8StatementCompiler


async def _await_shielded_completion(awaitable: Any) -> Any:
    """等待 shield 的 future/task 完成，期间容忍任意次取消。

    同步驱动调用一旦开始就无法中途停止。取消到达时只能记录，然后继续等待
    底层调用结束；若等待期间又被取消，仍然保持等待，直到完成后统一抛出一次
    ``asyncio.CancelledError``。否则第二次取消会把清理等待打断，让 rollback /
    close 还在 owner 线程上跑时调用方就继续执行，事务可能遗留为 active。
    """
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(awaitable)
        except asyncio.CancelledError:
            cancelled = True
            if awaitable.done():
                raise
            continue
        except BaseException:
            # 清理调用自身失败时，仍以取消为最终结果，避免掩盖原始取消。
            if cancelled:
                raise asyncio.CancelledError from None
            raise
        if cancelled:
            raise asyncio.CancelledError
        return result


class _Dm8Worker:
    """单个 DM8 会话/连接专用的单线程串行执行器（线程亲和 + 取消安全）。"""

    def __init__(self, name: str) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._lock: Optional[asyncio.Lock] = None
        self._shutdown = False

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _assert_open(self) -> None:
        if self._shutdown:
            raise RuntimeError("DM8 owner worker has already been shut down")

    async def run(self, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """在 owner 线程上执行 ``fn``；调用方取消时等底层调用结束再传播取消。"""
        self._assert_open()
        async with self._get_lock():
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(
                self._executor, functools.partial(fn, *args, **kwargs)
            )
            # 同步驱动调用一旦开始停不下来；必须等它结束，否则后续
            # rollback/close 可能与仍在执行的 SQL 竞争同一连接。
            return await _await_shielded_completion(future)

    async def run_cleanup(
        self, fn: Callable[..., _T], *args: Any, **kwargs: Any
    ) -> _T:
        """执行不能被打断的清理（rollback/close）；取消时也等清理完成。"""
        self._assert_open()
        task = asyncio.ensure_future(self._run_locked(fn, *args, **kwargs))
        return await _await_shielded_completion(task)

    async def _run_locked(
        self, fn: Callable[..., _T], *args: Any, **kwargs: Any
    ) -> _T:
        async with self._get_lock():
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(
                self._executor, functools.partial(fn, *args, **kwargs)
            )
            return await asyncio.shield(future)

    async def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        # shutdown(wait=True) 会等待排队中的任务结束；放在默认线程池里避免
        # 阻塞事件循环。
        await asyncio.to_thread(self._executor.shutdown, True)


class Dm8BufferedResult:
    """已完整物化的 ``Result`` 代理。

    底层是 ``IteratorResult``（纯内存行集合），因此可以在事件循环线程安全地
    消费；``rowcount`` 等元信息由执行时捕获。
    """

    def __init__(
        self,
        buffered_result: Result,
        *,
        rowcount: int = -1,
        returns_rows: bool = True,
        lastrowid: Any = None,
        inserted_primary_key: Any = None,
    ) -> None:
        self._result = buffered_result
        self._rowcount = rowcount
        self._returns_rows = returns_rows
        self.lastrowid = lastrowid
        self.inserted_primary_key = inserted_primary_key

    @property
    def rowcount(self) -> int:
        return self._rowcount

    @property
    def returns_rows(self) -> bool:
        return self._returns_rows

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_result"], name)

    def __iter__(self):
        return iter(self._result)


def _buffer_result(result: Result) -> Dm8BufferedResult:
    """把 SQLAlchemy ``Result`` 完整读进内存；必须在 owner 线程内调用。"""
    try:
        rowcount = int(result.rowcount)
    except Exception:  # noqa: BLE001 - 部分结果没有 rowcount
        rowcount = -1
    # ``lastrowid`` / ``inserted_primary_key`` 只在特定语句上可用；DDL、SELECT
    # 等结果访问这些属性会抛 InvalidRequestError，不能让它阻断结果物化。
    try:
        lastrowid = result.lastrowid
    except Exception:  # noqa: BLE001
        lastrowid = None
    try:
        inserted_primary_key = result.inserted_primary_key
    except Exception:  # noqa: BLE001
        inserted_primary_key = None

    if getattr(result, "returns_rows", True):
        try:
            buffered = result.freeze()()
        except NotImplementedError:
            # 少数自定义 Result 不支持 freeze；退化为手工 fetchall 后构造。
            buffered = IteratorResult(
                result._metadata, iter(result.fetchall())  # type: ignore[attr-defined]
            )
        return Dm8BufferedResult(
            buffered,
            rowcount=rowcount,
            returns_rows=True,
            lastrowid=lastrowid,
            inserted_primary_key=inserted_primary_key,
        )

    empty = IteratorResult(SimpleResultMetaData([]), iter(()))
    return Dm8BufferedResult(
        empty,
        rowcount=rowcount,
        returns_rows=False,
        lastrowid=lastrowid,
        inserted_primary_key=inserted_primary_key,
    )


class Dm8AsyncConnectionAdapter:
    """同步 ``Connection`` 的异步代理（供 ``engine.begin()`` / ``connect()`` 使用）。"""

    def __init__(
        self, sync_connection: Connection, *, worker: Optional[_Dm8Worker] = None
    ) -> None:
        self._sync_connection = sync_connection
        self._worker = worker or _Dm8Worker("dm8-connection")
        self._closed = False

    @property
    def sync_connection(self) -> Connection:
        return self._sync_connection

    async def execute(self, statement: Any, *args: Any, **kwargs: Any):
        def _run() -> Dm8BufferedResult:
            return _buffer_result(
                self._sync_connection.execute(statement, *args, **kwargs)
            )

        return await self._worker.run(_run)

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any):
        return await self._worker.run(
            self._sync_connection.scalar, statement, *args, **kwargs
        )

    async def scalars(self, statement: Any, *args: Any, **kwargs: Any):
        def _run():
            result = self._sync_connection.execute(statement, *args, **kwargs)
            return _buffer_result(result).scalars()

        return await self._worker.run(_run)

    async def commit(self) -> None:
        await self._worker.run(self._sync_connection.commit)

    async def rollback(self) -> None:
        await self._worker.run_cleanup(self._sync_connection.rollback)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._worker.run_cleanup(self._sync_connection.close)
        finally:
            await self._worker.shutdown()

    async def run_sync(
        self, fn: Callable[..., _T], *args: Any, **kwargs: Any
    ) -> _T:
        # 同步 Connection 没有 run_sync；等价语义就是在同步上下文里执行
        # ``fn(connection, *args, **kwargs)``。
        return await self._worker.run(
            lambda: fn(self._sync_connection, *args, **kwargs)
        )

    def __getattr__(self, name: str) -> Any:
        # 未显式代理的属性（dialect/info/closed 等）直接透传同步连接。
        return getattr(self.__dict__["_sync_connection"], name)


def _exit_native_transaction(
    transaction: Any, exc_type: Any, exc: Any, tb: Any
) -> None:
    """在 owner 线程上调用原生 ``SessionTransaction.__exit__``。

    原生上下文管理器会自己判断「事务仍活动就 commit / 已结束就 close」，因此
    用户在 ``async with session.begin():`` 里显式 ``await session.commit()``
    之后，退出上下文不会再对已关闭的事务重复 commit（旧实现会抛
    ``ResourceClosedError``）。
    """
    transaction.__exit__(exc_type, exc, tb)


def _abort_native_transaction(transaction: Any) -> None:
    """取消/异常路径的清理：无论是否已 ``__enter__`` 都回滚并关闭。"""
    _exit_native_transaction(
        transaction,
        RuntimeError,
        RuntimeError("DM8 native transaction entry was cancelled"),
        None,
    )


class Dm8AsyncSessionTransaction:
    """同步 ``SessionTransaction`` 的异步上下文代理（``async with session.begin()``）。"""

    def __init__(self, session_adapter: "Dm8AsyncSessionAdapter", *, nested: bool = False) -> None:
        self._session_adapter = session_adapter
        self._nested = nested
        self._transaction: Any = None

    async def __aenter__(self) -> "Dm8AsyncSessionTransaction":
        adapter = self._session_adapter
        holder: dict[str, Any] = {}

        def _enter_native() -> Any:
            transaction = (
                adapter.sync_session.begin_nested
                if self._nested
                else adapter.sync_session.begin
            )()
            holder["transaction"] = transaction
            return transaction.__enter__()

        try:
            self._transaction = await adapter._worker.run(_enter_native)
        except BaseException:
            # 取消可能发生在 begin()/__enter__ 已经创建事务之后；此时必须在
            # owner 线程上回滚/关闭，不能只靠 GC。
            transaction = holder.get("transaction")
            if transaction is not None:
                try:
                    await adapter._worker.run_cleanup(
                        _abort_native_transaction, transaction
                    )
                except Exception:  # noqa: BLE001 - 保留原始取消/入口异常
                    logger.exception(
                        "DM8 native transaction cleanup after failed begin also failed"
                    )
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        transaction = self._transaction
        self._transaction = None
        if transaction is None:
            return False
        # 必须走原生 __exit__：显式 commit 过的事务已经关闭，原生实现会安全
        # 处理；手工 commit/rollback 则会在已关闭事务上抛 ResourceClosedError。
        await self._session_adapter._worker.run(
            _exit_native_transaction, transaction, exc_type, exc, tb
        )
        return False

    async def commit(self) -> None:
        transaction = self._transaction
        self._transaction = None
        if transaction is not None:
            await self._session_adapter._worker.run(
                _exit_native_transaction, transaction, None, None, None
            )

    async def rollback(self) -> None:
        transaction = self._transaction
        self._transaction = None
        if transaction is not None:
            await self._session_adapter._worker.run_cleanup(
                _abort_native_transaction, transaction
            )


class Dm8AsyncSessionAdapter(AsyncSession):
    """用专用 owner 线程代理同步 ``Session`` 的 ``AsyncSession`` 兼容类。

    继承 ``AsyncSession`` 是为了让现有代码里的 ``isinstance(db, AsyncSession)``
    分支保持正确；异步 IO 方法全部重写为固定线程调用，不经过 greenlet。
    """

    def __init__(self, bind: Any = None, **kwargs: Any) -> None:
        super().__init__(bind=bind, **kwargs)
        self._worker = _Dm8Worker("dm8-session")
        self._adapter_closed = False

    async def execute(self, statement: Any, *args: Any, **kwargs: Any):
        def _run() -> Dm8BufferedResult:
            return _buffer_result(self.sync_session.execute(statement, *args, **kwargs))

        return await self._worker.run(_run)

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any):
        return await self._worker.run(
            self.sync_session.scalar, statement, *args, **kwargs
        )

    async def scalars(self, statement: Any, *args: Any, **kwargs: Any):
        def _run():
            result = self.sync_session.execute(statement, *args, **kwargs)
            return _buffer_result(result).scalars()

        return await self._worker.run(_run)

    async def get(self, entity: Any, ident: Any, *args: Any, **kwargs: Any):
        return await self._worker.run(
            self.sync_session.get, entity, ident, *args, **kwargs
        )

    async def merge(self, instance: Any, *args: Any, **kwargs: Any):
        return await self._worker.run(
            self.sync_session.merge, instance, *args, **kwargs
        )

    async def delete(self, instance: Any) -> None:
        """``AsyncSession.delete`` 本身是 async；切换到 owner 线程执行。"""
        await self._worker.run(self.sync_session.delete, instance)

    async def flush(self, objects: Any = None) -> None:
        await self._worker.run(self.sync_session.flush, objects)

    async def commit(self) -> None:
        try:
            await self._worker.run(self.sync_session.commit)
        except BaseException:
            try:
                await self._worker.run_cleanup(self.sync_session.rollback)
            except Exception:  # noqa: BLE001 - 保留原始提交异常
                logger.exception("DM8 session rollback after failed commit also failed")
            raise

    async def rollback(self) -> None:
        await self._worker.run_cleanup(self.sync_session.rollback)

    async def refresh(
        self,
        instance: Any,
        attribute_names: Optional[list[str]] = None,
        with_for_update: Any = None,
    ) -> None:
        await self._worker.run(
            self.sync_session.refresh,
            instance,
            attribute_names=attribute_names,
            with_for_update=with_for_update,
        )

    async def close(self) -> None:
        if self._adapter_closed:
            return
        self._adapter_closed = True
        try:
            await self._worker.run_cleanup(self.sync_session.close)
        finally:
            await self._worker.shutdown()

    async def invalidate(self) -> None:
        await self._worker.run(self.sync_session.invalidate)

    async def run_sync(
        self, fn: Callable[..., _T], *args: Any, **kwargs: Any
    ) -> _T:
        return await self._worker.run(fn, self.sync_session, *args, **kwargs)

    def get_bind(
        self,
        mapper: Any = None,
        clause: Any = None,
        bind: Any = None,
        **kw: Any,
    ) -> Any:
        """返回会话绑定的引擎。

        无参调用时返回 AsyncEngine 适配器而非底层同步 Engine，这样
        ``api/v1/tasks.py::_resolve_session_factory`` 的
        ``async_session_factory.kw["bind"]`` 身份比较能命中同一工厂。
        传了 mapper/clause 的调用仍走同步 Session 的路由逻辑。
        """
        if mapper is None and clause is None and bind is None and not kw:
            return self.bind
        return self.sync_session.get_bind(
            mapper=mapper, clause=clause, bind=bind, **kw
        )

    def begin(self) -> Dm8AsyncSessionTransaction:
        """返回可 ``async with`` 的事务上下文。"""
        return Dm8AsyncSessionTransaction(self)

    def begin_nested(self) -> Dm8AsyncSessionTransaction:
        """返回可 ``async with`` 的 SAVEPOINT 上下文。"""
        return Dm8AsyncSessionTransaction(self, nested=True)


class Dm8AsyncEngineAdapter(AsyncEngine):
    """同步 ``Engine`` 的 ``AsyncEngine`` 兼容代理。"""

    def __init__(self, sync_engine: Engine) -> None:
        if sync_engine.dialect.is_async:
            raise ValueError(
                "Dm8AsyncEngineAdapter requires a synchronous SQLAlchemy Engine; "
                f"got async dialect {sync_engine.dialect.driver!r}"
            )
        # 让历史 ``sa.JSON`` 列在 DM8 上走我们自己的 JSON 编解码，
        # 不依赖 dmSQLAlchemy 版本的默认处理行为。
        install_dm8_json_processors(sync_engine.dialect)
        # dmPython 2.6.1 不支持 ORM 的多行 executemany + RETURNING 结果集，
        # 必须在方言进入 ORM 之前关掉该能力，避免 add_all / bulk insert 抛
        # FlushError。PG/SQLite 由辅助函数按方言名排除。
        _disable_dm8_executemany_returning(sync_engine.dialect)
        # dmSQLAlchemy 对 of=Model 会拼出空的 ``FOR UPDATE OF``，导致紧随其后的
        # SKIP LOCKED 被误解析；在实例级编译器里修正 OF 展开并保留 SKIP LOCKED，
        # 不污染全局 DMCompiler。
        _install_dm8_for_update_compatibility(sync_engine.dialect)
        self.sync_engine = self._assign_proxied(sync_engine)
        #: 同一连接配置的同步 sessionmaker；供 CLI/维护脚本或测试直接复用。
        self._sync_sessionmaker = sessionmaker(bind=sync_engine)

    @property
    def engine(self) -> "Dm8AsyncEngineAdapter":
        """与同步 Engine 语义一致：``engine.engine is engine``。"""
        return self

    @property
    def sync_sessionmaker(self) -> sessionmaker:
        return self._sync_sessionmaker

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[Dm8AsyncConnectionAdapter]:
        worker = _Dm8Worker("dm8-connection")
        holder: dict[str, Any] = {}

        def _acquire() -> Connection:
            # 句柄先记进 holder 再返回：取消可能发生在 run() 把结果交回事件循环
            # 之前，只有 holder 里的引用仍然可达，才能在 owner 线程上 close。
            connection = self.sync_engine.connect()
            holder["connection"] = connection
            return connection

        def _close_acquired() -> None:
            connection = holder.pop("connection", None)
            if connection is not None:
                connection.close()

        try:
            sync_connection = await worker.run(_acquire)
        except BaseException:
            try:
                await worker.run_cleanup(_close_acquired)
            except Exception:  # noqa: BLE001 - 保留原始取消/获取异常
                logger.exception("DM8 connection cleanup after failed acquisition failed")
            finally:
                await worker.shutdown()
            raise
        holder.pop("connection", None)
        adapter = Dm8AsyncConnectionAdapter(sync_connection, worker=worker)
        try:
            yield adapter
        finally:
            await adapter.close()

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Dm8AsyncConnectionAdapter]:
        worker = _Dm8Worker("dm8-connection")
        holder: dict[str, Any] = {}

        def _acquire() -> tuple[Connection, Any]:
            connection = self.sync_engine.connect()
            holder["connection"] = connection
            transaction = connection.begin()
            holder["transaction"] = transaction
            return connection, transaction

        def _rollback_and_close_acquired() -> None:
            transaction = holder.pop("transaction", None)
            connection = holder.pop("connection", None)
            if transaction is not None:
                try:
                    transaction.rollback()
                except Exception:  # noqa: BLE001 - 仍要继续关闭连接
                    logger.exception("DM8 transaction rollback after failed begin failed")
            if connection is not None:
                connection.close()

        try:
            sync_connection, transaction = await worker.run(_acquire)
        except BaseException:
            try:
                await worker.run_cleanup(_rollback_and_close_acquired)
            except Exception:  # noqa: BLE001 - 保留原始取消/获取异常
                logger.exception("DM8 connection cleanup after failed begin failed")
            finally:
                await worker.shutdown()
            raise
        holder.pop("transaction", None)
        holder.pop("connection", None)
        adapter = Dm8AsyncConnectionAdapter(sync_connection, worker=worker)
        try:
            yield adapter
        except BaseException:
            await worker.run_cleanup(transaction.rollback)
            raise
        else:
            try:
                await worker.run(transaction.commit)
            except BaseException:
                await worker.run_cleanup(transaction.rollback)
                raise
        finally:
            await adapter.close()

    async def dispose(self, close: bool = True) -> None:
        await asyncio.to_thread(self.sync_engine.dispose, close=close)


__all__ = [
    "Dm8AsyncConnectionAdapter",
    "Dm8AsyncEngineAdapter",
    "Dm8AsyncSessionAdapter",
    "Dm8AsyncSessionTransaction",
    "Dm8BufferedResult",
]
