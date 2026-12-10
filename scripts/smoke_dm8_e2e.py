#!/usr/bin/env python
"""达梦 8（DM8）端到端冒烟脚本（Issue #385）。

在仓库根目录执行；所有连接信息只从环境变量读取，脚本里不写任何地址或口令::

    export DATABASE_URL='dm+dmPython://<用户>:<密码>@<DM8 主机>:<端口>'
    export SMOKE_BASE_URL='<已连同一 DM8 的后端根地址>'   # HTTP 检查必填；只验证建表与版本时加 --skip-http
    export SMOKE_USERNAME='<管理员账号>'
    export SMOKE_PASSWORD='<密码>'
    python scripts/smoke_dm8_e2e.py

检查项（任一失败退出码为 1）：

1. ``DATABASE_URL`` 是 DM8 连接串（``dm+dmPython://`` / ``dm://`` / ``dameng://``）；
2. 基线建表：按当前 ORM 模型 ``create_all(checkfirst=True)``，并确认模型表与必需索引
   齐全（必需索引 = ``Base.metadata`` 里除 PostgreSQL GIN 以外的全部命名索引，含
   ``ix_prediction_result_proj_cand_metric_created``；普通列索引还要求有序字段与模型
   一致，字段名按小写比较）；建表失败、缺表、缺索引或索引字段不符时立即中止，
   后续步骤（含 ``alembic stamp head``）一律不执行；
3. ``alembic stamp head`` + ``alembic current``：库内版本必须等于唯一 head。
   stamp 前再复核一次模型表与必需索引齐全，不齐全拒绝 stamp。
   库里已有**不同于 head** 的版本时拒绝 stamp（否则会跳过未执行的增量迁移），
   确认无误后才可加 ``--force-stamp``；
4. ``/system/health``（``healthy`` 通过，``degraded`` 告警通过，``unhealthy`` 失败）；
5. 工具分类列表（``/admin/tool-categories``，需要管理员账号）；
6. PR-2A~2E 领域接口：数据资源目录、排除清单（含相似性过滤）、项目数据授权、
   预测结果（含窗口函数取最新的多指标筛查）、活性数据与导入批次；
7. 清理：删除本次创建的排除清单、数据资源与项目，并确认项目已不可见。

常用开关：``--skip-schema``（库已由 DBA 建好，只核对 ``alembic current``）、
``--skip-http``（只验证建表与版本）、``--allow-non-dm8``（在 SQLite / PostgreSQL
上演练脚本本身）。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

#: 异步驱动 → 同步驱动（仅 ``--allow-non-dm8`` 演练用；DM8 本身就是同步驱动）。
_SYNC_DRIVERS = {
    "sqlite+aiosqlite": "sqlite",
    "postgresql+asyncpg": "postgresql",
}


class SmokeFailure(RuntimeError):
    """冒烟检查失败。"""


class SmokeSkipped(RuntimeError):
    """前置步骤失败导致本步骤无法执行。"""


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _mask(url: str) -> str:
    from sqlalchemy.engine import make_url

    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001 - 只用于展示
        return "<无法解析的 DATABASE_URL>"


def _sync_url(url: str):
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    driver = _SYNC_DRIVERS.get(parsed.drivername)
    return parsed.set(drivername=driver) if driver else parsed


def _data(body: Any) -> Any:
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def _first_key(data: Any, *keys: str) -> str:
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if value:
                return str(value)
    raise SmokeFailure(f"响应里缺少 {'/'.join(keys)}：{str(data)[:300]}")


class ApiClient:
    """极简 JSON 客户端：标准库实现，不走系统代理（内网离线环境）。"""

    def __init__(self, base_url: str, timeout: float) -> None:
        self.base = base_url.rstrip("/") + "/api/v1"
        self.timeout = timeout
        self.token: str | None = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        expected: tuple[int, ...] = (200,),
    ) -> tuple[int, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except urllib.error.URLError as exc:
            raise SmokeFailure(f"{method} {path} 无法连接后端：{exc.reason}") from exc
        text = raw.decode("utf-8", "replace")
        try:
            body = json.loads(text) if text else {}
        except ValueError:
            body = {"raw": text[:500]}
        if status not in expected:
            raise SmokeFailure(f"{method} {path} -> HTTP {status}：{text[:500]}")
        return status, body


class SmokeContext:
    def __init__(
        self, args: argparse.Namespace, database_url: str, base_url: str | None
    ) -> None:
        self.args = args
        self.database_url = database_url
        self.existing_versions: list[str] | None = None
        #: 只有基线建表成功且模型表齐全时才为 True；stamp 前必须为 True。
        self.schema_ready = False
        # 后端地址只来自 SMOKE_BASE_URL，脚本不内置任何默认地址。
        self.api: ApiClient | None = (
            ApiClient(base_url, args.timeout) if base_url else None
        )
        self.logged_in = False
        self.project_id: str | None = None
        self.resource_id: str | None = None
        self.exclusion_list_id: str | None = None
        self.suffix = f"{time.strftime('%Y%m%d%H%M%S')}_{os.getpid()}"


# ---------------------------------------------------------------------------
# 数据库：建表与 Alembic 版本
# ---------------------------------------------------------------------------


def _alembic(ctx: SmokeContext, *args: str) -> str:
    env = os.environ.copy()
    env["DATABASE_URL"] = ctx.database_url
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=ctx.args.alembic_timeout,
        check=False,
    )
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout or "").strip()
        raise SmokeFailure(f"alembic {' '.join(args)} 失败：{output[-800:]}")
    return proc.stdout


def _alembic_head(ctx: SmokeContext) -> str:
    heads = [
        line.split()[0]
        for line in _alembic(ctx, "heads").splitlines()
        if "(head)" in line and line.split()
    ]
    if len(heads) != 1:
        raise SmokeFailure(f"迁移链必须是单头，实际：{heads}")
    return heads[0]


def step_url(ctx: SmokeContext) -> str:
    from app.config import is_dm8_url, resolve_database_url

    if not is_dm8_url(ctx.database_url) and not ctx.args.allow_non_dm8:
        raise SmokeFailure(
            "DATABASE_URL 不是达梦连接串（应为 dm+dmPython://...）；"
            "演练其它数据库请加 --allow-non-dm8"
        )
    ctx.database_url = resolve_database_url(ctx.database_url)
    return _mask(ctx.database_url)


def _open_engine(ctx: SmokeContext):
    from sqlalchemy import create_engine

    try:
        return create_engine(_sync_url(ctx.database_url), pool_pre_ping=True)
    except Exception as exc:  # noqa: BLE001
        raise SmokeFailure(
            f"无法创建引擎（DM8 需先离线安装 apps/api/requirements-dm8.txt）：{exc}"
        ) from exc


def _missing_model_tables(engine) -> tuple[list[str], set[str], int]:
    """返回 ``(缺失的模型表, 库内现有表, 模型表总数)``，表名统一小写比较。"""
    from sqlalchemy import inspect

    import app.models  # noqa: F401  注册全部模型
    from app.database.base import Base

    existing = {name.lower() for name in inspect(engine).get_table_names()}
    expected = {name.lower() for name in Base.metadata.tables}
    return sorted(expected - existing), existing, len(expected)


def _is_pg_gin(index) -> bool:
    using = index.dialect_kwargs.get("postgresql_using")
    return str(using or "").lower() == "gin"


def _model_index_columns(index) -> tuple[str, ...] | None:
    """普通列索引 → 有序字段名元组（小写）；含表达式（如 ``lower(username)``）返回 None。"""
    from sqlalchemy import Column

    names: list[str] = []
    for expr in index.expressions:
        if isinstance(expr, str):
            names.append(expr.lower())
        elif isinstance(expr, Column):
            names.append(str(expr.name).lower())
        else:
            return None
    return tuple(names) or None


def _required_model_indexes() -> dict[str, dict[str, tuple[str, ...] | None]]:
    """``{表名: {必需索引名: 有序字段元组 | None}}``（统一小写）。

    取 ``Base.metadata`` 里全部命名索引，跳过 ``postgresql_using="gin"``：GIN 只在
    PostgreSQL 上有意义，DM8 / SQLite 上不作为 stamp 的前置条件。字段元组为 None
    表示表达式索引，只核对存在、不核对字段。
    """
    import app.models  # noqa: F401  注册全部模型
    from app.database.base import Base

    required: dict[str, dict[str, tuple[str, ...] | None]] = {}
    for table in Base.metadata.tables.values():
        indexes = {
            str(index.name).lower(): _model_index_columns(index)
            for index in table.indexes
            if index.name and not _is_pg_gin(index)
        }
        if indexes:
            required[table.name.lower()] = indexes
    return required


#: 各方言的索引目录查询（按表名大小写不敏感）。``Inspector.get_indexes`` 在部分方言
#: 上会跳过表达式索引（如 ``uq_users_username_lower`` = ``lower(username)``），反射
#: 结果里缺的索引再到系统目录按名字复核一次，避免误报。
_CATALOG_INDEX_SQL = {
    "sqlite": (
        "SELECT name FROM sqlite_master "
        "WHERE type = 'index' AND lower(tbl_name) = lower(:table)"
    ),
    "postgresql": (
        "SELECT indexname FROM pg_indexes "
        "WHERE schemaname = current_schema() AND lower(tablename) = lower(:table)"
    ),
    "dm": (
        "SELECT INDEX_NAME FROM USER_INDEXES "
        "WHERE UPPER(TABLE_NAME) = UPPER(:table)"
    ),
}


def _catalog_index_names(engine, table: str) -> set[str]:
    """从系统目录读表上的索引名（小写）；方言未登记或查询失败时返回空集。"""
    from sqlalchemy import text

    sql = _CATALOG_INDEX_SQL.get(engine.dialect.name)
    if sql is None:
        return set()
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(sql), {"table": table})
            return {str(row[0]).lower() for row in rows if row[0]}
    except Exception:  # noqa: BLE001 - 复核失败按「未找到」处理，宁可中止也不误 stamp
        return set()


def _missing_model_indexes(engine) -> list[str]:
    """返回缺失或定义不符的必需索引，按名称排序；读不到索引视为失败。

    - 缺失：``表名.索引名``；
    - 普通列索引的有序字段与模型不一致（字段名小写归一化，兼容 DM8 大写元数据）：
      ``表名.索引名（字段 (...) ≠ 期望 (...)）``。只在系统目录里找到、反射拿不到
      字段的普通列索引同样算不符——宁可中止也不误 stamp。
    """
    import warnings

    from sqlalchemy import inspect
    from sqlalchemy.exc import SAWarning

    inspector = inspect(engine)
    actual_tables = {name.lower(): name for name in inspector.get_table_names()}
    missing: list[str] = []
    for table, indexes in sorted(_required_model_indexes().items()):
        actual = actual_tables.get(table)
        if actual is None:
            missing.extend(f"{table}.{name}" for name in sorted(indexes))
            continue
        try:
            with warnings.catch_warnings():
                # 表达式索引反射被跳过的告警：下面会到系统目录复核，不必刷屏。
                warnings.simplefilter("ignore", SAWarning)
                reflected: dict[str, tuple[str | None, ...]] = {
                    str(index["name"]).lower(): tuple(
                        None if col is None else str(col).lower()
                        for col in (index.get("column_names") or ())
                    )
                    for index in inspector.get_indexes(actual)
                    if index.get("name")
                }
        except Exception as exc:  # noqa: BLE001
            raise SmokeFailure(f"无法读取表 {actual} 的索引：{exc}") from exc
        absent = set(indexes) - set(reflected)
        if absent:
            absent -= _catalog_index_names(engine, actual)
        for name in sorted(indexes):
            if name in absent:
                missing.append(f"{table}.{name}")
                continue
            expected_cols = indexes[name]
            if expected_cols is None:
                continue  # 表达式索引：只核对存在
            actual_cols = reflected.get(name)
            if actual_cols != expected_cols:
                shown = "无法反射" if actual_cols is None else f"{actual_cols}"
                missing.append(
                    f"{table}.{name}（字段 {shown} ≠ 期望 {expected_cols}）"
                )
    return missing


def step_schema(ctx: SmokeContext) -> str:
    from sqlalchemy import text

    import app.models  # noqa: F401  注册全部模型
    from app.database.base import Base

    ctx.schema_ready = False
    engine = _open_engine(ctx)
    try:
        try:
            Base.metadata.create_all(engine, checkfirst=True)
        except Exception as exc:  # noqa: BLE001
            raise SmokeFailure(
                f"基线建表失败，已中止（不会执行 alembic stamp head）：{exc}"
            ) from exc
        missing, existing, expected_count = _missing_model_tables(engine)
        if missing:
            raise SmokeFailure(
                f"建表后仍缺 {len(missing)} 张模型表，已中止"
                f"（不会执行 alembic stamp head）：{missing[:20]}"
            )
        # create_all(checkfirst=True) 对已存在的表整表跳过、不补索引，必须单独核对。
        missing_indexes = _missing_model_indexes(engine)
        if missing_indexes:
            raise SmokeFailure(
                f"模型表齐全但有 {len(missing_indexes)} 个必需索引缺失或字段不符，已中止"
                f"（不会执行 alembic stamp head）：{missing_indexes[:20]}"
            )
        index_count = sum(len(v) for v in _required_model_indexes().values())
        if "alembic_version" in existing:
            with engine.connect() as conn:
                rows = conn.execute(text("SELECT version_num FROM alembic_version"))
                ctx.existing_versions = [str(row[0]) for row in rows]
        else:
            ctx.existing_versions = None
    finally:
        engine.dispose()
    ctx.schema_ready = True
    return f"{expected_count} 张模型表、{index_count} 个必需索引就绪"


def _assert_schema_complete_before_stamp(ctx: SmokeContext) -> None:
    """stamp head 的前置闸门：基线建表必须成功，且此刻模型表与必需索引仍全部存在。"""
    if not ctx.schema_ready:
        raise SmokeFailure("基线建表未成功完成，拒绝执行 alembic stamp head")
    engine = _open_engine(ctx)
    try:
        missing, _, _ = _missing_model_tables(engine)
        missing_indexes = [] if missing else _missing_model_indexes(engine)
    finally:
        engine.dispose()
    if missing:
        raise SmokeFailure(
            f"stamp 前复核仍缺 {len(missing)} 张模型表，"
            f"拒绝执行 alembic stamp head：{missing[:20]}"
        )
    if missing_indexes:
        raise SmokeFailure(
            f"stamp 前复核仍有 {len(missing_indexes)} 个必需索引缺失或字段不符，"
            f"拒绝执行 alembic stamp head：{missing_indexes[:20]}"
        )


def step_alembic(ctx: SmokeContext) -> str:
    head = _alembic_head(ctx)
    action = "仅核对"
    if not ctx.args.skip_schema:
        existing = ctx.existing_versions
        if existing == [head]:
            action = "已在 head，跳过 stamp"
        elif existing and not ctx.args.force_stamp:
            raise SmokeFailure(
                f"库内 alembic_version={existing} 与 head={head} 不一致："
                "应先执行 alembic upgrade head；确认库结构已等同 head 后才可 --force-stamp"
            )
        else:
            _assert_schema_complete_before_stamp(ctx)
            _alembic(ctx, "stamp", "head")
            action = "已 stamp head"
    current = _alembic(ctx, "current")
    if head not in current:
        raise SmokeFailure(f"alembic current 未指向 head={head}：{current.strip()[-300:]}")
    return f"{action}，current={head}"


# ---------------------------------------------------------------------------
# HTTP：健康检查、工具分类与 PR-2A~2E
# ---------------------------------------------------------------------------


def step_login(ctx: SmokeContext) -> str:
    username = os.getenv("SMOKE_USERNAME")
    secret = os.getenv("SMOKE_PASSWORD")
    if not username or not secret:
        raise SmokeFailure("缺少环境变量 SMOKE_USERNAME / SMOKE_PASSWORD")
    _, body = ctx.api.request(
        "POST",
        "/auth/login",
        {"username": username, "password": secret},
    )
    ctx.api.token = _first_key(_data(body), "access_token")
    ctx.logged_in = True
    return f"用户 {username} 登录成功"


def step_health(ctx: SmokeContext) -> str:
    _, body = ctx.api.request("GET", "/system/health", expected=(200, 503))
    payload = _data(body) if isinstance(_data(body), dict) else body
    status = str((payload or {}).get("status", "")).lower()
    if status == "healthy":
        return "healthy"
    if status == "degraded":
        return f"degraded（告警）：{json.dumps(payload.get('services'), ensure_ascii=False)[:300]}"
    raise SmokeFailure(f"健康检查未通过：{str(payload)[:300]}")


def _require_login(ctx: SmokeContext) -> None:
    if not ctx.logged_in:
        raise SmokeSkipped("未登录")


def _require_project(ctx: SmokeContext) -> str:
    _require_login(ctx)
    if not ctx.project_id:
        raise SmokeSkipped("冒烟项目未创建")
    return ctx.project_id


def step_tool_categories(ctx: SmokeContext) -> str:
    _require_login(ctx)
    _, body = ctx.api.request("GET", "/admin/tool-categories")
    data = _data(body)
    items = data.get("items", data) if isinstance(data, dict) else data
    count = len(items) if isinstance(items, list) else "?"
    return f"{count} 个分类"


def step_project(ctx: SmokeContext) -> str:
    _require_login(ctx)
    _, body = ctx.api.request(
        "POST",
        "/projects",
        {"name": f"dm8-smoke-{ctx.suffix}", "goal": "DM8 冒烟（脚本自动清理）"},
    )
    ctx.project_id = _first_key(_data(body), "id", "project_id")
    return ctx.project_id


def step_pr2a_resources(ctx: SmokeContext) -> str:
    project_id = _require_project(ctx)
    _, body = ctx.api.request(
        "POST",
        "/resources",
        {
            "resource_code": f"SMOKE_DM8_{ctx.suffix}",
            "resource_name": "DM8 冒烟数据资源",
            "resource_type": "COMPOUND_LIB",
        },
    )
    ctx.resource_id = _first_key(_data(body), "resource_id", "id")
    ctx.api.request("GET", f"/resources/{ctx.resource_id}")
    ctx.api.request("GET", f"/projects/{project_id}/resources")
    return f"resource={ctx.resource_id}"


def step_pr2b_exclusions(ctx: SmokeContext) -> str:
    project_id = _require_project(ctx)
    _, body = ctx.api.request(
        "POST",
        f"/projects/{project_id}/exclusion-lists",
        {
            "list_name": f"dm8-smoke-{ctx.suffix}",
            "similarity_threshold": 0.7,
            "items": [{"smiles": "CCO"}],
        },
    )
    ctx.exclusion_list_id = _first_key(_data(body), "exclusion_list_id")
    _, filtered = ctx.api.request(
        "POST",
        f"/exclusion-lists/{ctx.exclusion_list_id}:filter",
        {"smiles_list": ["CCO", "c1ccccc1"]},
    )
    summary = (_data(filtered) or {}).get("summary") or {}
    if summary.get("total") != 2 or int(summary.get("excluded") or 0) < 1:
        raise SmokeFailure(f"排除过滤结果异常：{summary}")
    return f"summary={summary}"


def step_pr2c_grants(ctx: SmokeContext) -> str:
    project_id = _require_project(ctx)
    ctx.api.request("GET", f"/projects/{project_id}/data-grants")
    ctx.api.request("GET", f"/projects/{project_id}/compound-refs")
    return "data-grants / compound-refs 可读"


def step_pr2d_predictions(ctx: SmokeContext) -> str:
    project_id = _require_project(ctx)
    ctx.api.request("GET", f"/projects/{project_id}/prediction-results")
    # 筛查走 ROW_NUMBER() OVER 窗口函数取最新：这一步验证 DM8 能执行该 SQL。
    _, body = ctx.api.request(
        "POST",
        f"/projects/{project_id}/prediction-results:screen",
        {"limit": 10, "sort": [{"metric_code": "BBB", "direction": "desc"}]},
    )
    data = _data(body) or {}
    if data.get("total") != 0:
        raise SmokeFailure(f"新建项目的筛查结果应为空：{str(data)[:300]}")
    return "列表 + 窗口函数筛查通过"


def step_pr2e_activities(ctx: SmokeContext) -> str:
    project_id = _require_project(ctx)
    ctx.api.request("GET", f"/projects/{project_id}/activities")
    ctx.api.request("GET", f"/projects/{project_id}/import-batches")
    return "activities / import-batches 可读"


def step_cleanup(ctx: SmokeContext) -> str:
    _require_login(ctx)
    errors: list[str] = []
    for label, method, path in (
        ("排除清单", "DELETE", ctx.exclusion_list_id and f"/exclusion-lists/{ctx.exclusion_list_id}"),
        ("数据资源", "DELETE", ctx.resource_id and f"/resources/{ctx.resource_id}"),
        ("项目", "DELETE", ctx.project_id and f"/projects/{ctx.project_id}"),
    ):
        if not path:
            continue
        try:
            ctx.api.request(method, path)
        except SmokeFailure as exc:
            errors.append(f"{label}：{exc}")
    if ctx.project_id and not errors:
        ctx.api.request("GET", f"/projects/{ctx.project_id}", expected=(404,))
    if errors:
        raise SmokeFailure("；".join(errors))
    return "冒烟数据已清理"


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="达梦 8（DM8）端到端冒烟")
    parser.add_argument("--skip-schema", action="store_true", help="跳过建表与 stamp，只核对 alembic current")
    parser.add_argument("--skip-http", action="store_true", help="跳过后端接口检查")
    parser.add_argument("--force-stamp", action="store_true", help="库内版本与 head 不一致时仍强制 stamp（慎用）")
    parser.add_argument("--allow-non-dm8", action="store_true", help="允许在非 DM8 数据库上演练")
    parser.add_argument("--timeout", type=float, default=30.0, help="单个 HTTP 请求超时秒数")
    parser.add_argument("--alembic-timeout", type=int, default=600, help="单条 alembic 命令超时秒数")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        print("[FAIL] 缺少环境变量 DATABASE_URL")
        return 2
    base_url = os.getenv("SMOKE_BASE_URL", "").strip()
    if not args.skip_http and not base_url:
        print(
            "[FAIL] 缺少环境变量 SMOKE_BASE_URL：HTTP 检查必须显式指定后端根地址"
            "（脚本不内置任何默认地址）；只验证建表与版本请加 --skip-http"
        )
        return 2
    if base_url and not base_url.lower().startswith(("http:", "https:")):
        print("[FAIL] SMOKE_BASE_URL 必须是 http 或 https 地址")
        return 2
    ctx = SmokeContext(args, database_url, base_url or None)

    steps: list[tuple[str, Callable[[SmokeContext], str]]] = [("DATABASE_URL 识别", step_url)]
    if not args.skip_schema:
        steps.append(("DM8 基线建表", step_schema))
    steps.append(("alembic stamp/current", step_alembic))
    if not args.skip_http:
        steps += [
            ("登录", step_login),
            ("/system/health", step_health),
            ("工具分类", step_tool_categories),
            ("创建冒烟项目", step_project),
            ("PR-2A 数据资源目录", step_pr2a_resources),
            ("PR-2B 排除清单与相似性过滤", step_pr2b_exclusions),
            ("PR-2C 项目数据授权", step_pr2c_grants),
            ("PR-2D 预测结果与筛查", step_pr2d_predictions),
            ("PR-2E 活性数据与导入批次", step_pr2e_activities),
            ("清理", step_cleanup),
        ]

    # 这两步失败即中止：URL 不对无从谈起；建表失败或缺表时绝不能继续去 stamp head。
    abort_on_failure = {"DATABASE_URL 识别", "DM8 基线建表"}
    passed = failed = 0
    aborted: str | None = None
    for name, func in steps:
        try:
            detail = func(ctx)
        except SmokeSkipped as exc:
            failed += 1
            print(f"[SKIP] {name}：{exc}")
        except Exception as exc:  # noqa: BLE001 - 冒烟要把所有失败都报出来
            failed += 1
            print(f"[FAIL] {name}：{exc}")
            if name in abort_on_failure:
                aborted = name
                break
        else:
            passed += 1
            print(f"[PASS] {name}：{detail}")

    if aborted:
        not_run = len(steps) - passed - failed
        print(f"[ABORT] 「{aborted}」失败，后续 {not_run} 个步骤未执行（未执行 alembic stamp head）")
    print(f"\n冒烟结果：{passed}/{len(steps)} 通过")
    return 1 if failed or aborted else 0


if __name__ == "__main__":
    sys.exit(main())
