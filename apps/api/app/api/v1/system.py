# apps/api/app/api/v1/system.py
"""系统管理接口"""

import logging
import os
import platform
import psutil
import asyncio
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Optional, List
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel, Field
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.common.time import utcnow
from app.database.session import get_db
from app.config import settings, use_async_tasks
from app.auth.dependencies import get_admin_user
from app.common.responses import success_response
from app.models.tasks import Task, TaskLog, TaskStatus
from app.models.users import User
from app.models.tool_packages import ToolPackage, ToolPackageVersion
from app.tasks.executors.factory import supported_executor_types

router = APIRouter()
# apps/api/app/api/v1/system.py -> parents[0]=v1, [1]=api, [2]=app, [3]=apps/api（镜像内为 /app）
# 该目录下同时有 alembic.ini 与 alembic/versions，健康检查据此比对迁移头。
PROJECT_ROOT = Path(__file__).resolve().parents[3]
logger = logging.getLogger(__name__)

# 探针去抖状态：服务名 → 连续失败次数。
# 进程内状态足够——健康检查本来就是「这个进程看到的最近几次结果」，
# 多副本各自去抖没有一致性问题（每副本都会独立发现真故障）。
#
# /health 与 /ready 各用一份：编排层每 10~30 秒轮询 /ready，如果两者共享
# 计数，ready 的成功会清掉 health 刚积累的失败、或 ready 的失败推进 health
# 的计数，管理页看到的 degraded 演进就被探针请求本身带偏了。
_probe_failure_streaks: dict[str, int] = {}
_readiness_probe_failure_streaks: dict[str, int] = {}


def _probe_state(state: dict[str, int] | None) -> dict[str, int]:
    return _probe_failure_streaks if state is None else state


def _probe_failed(service: str, state: dict[str, int] | None = None) -> None:
    """记录一次探活失败；调用方据返回值决定要不要对外报异常。"""
    streaks = _probe_state(state)
    streaks[service] = streaks.get(service, 0) + 1


def _probe_succeeded(service: str, state: dict[str, int] | None = None) -> None:
    _probe_state(state).pop(service, None)


def _probe_streak(service: str, state: dict[str, int] | None = None) -> int:
    return _probe_state(state).get(service, 0)


def _is_beyond_threshold(
    service: str, state: dict[str, int] | None = None
) -> bool:
    """连续失败次数是否已达到「可以对外报异常」的门槛。"""
    threshold = max(1, int(getattr(settings, "HEALTH_CHECK_FAILURE_THRESHOLD", 1) or 1))
    return _probe_streak(service, state) >= threshold


def reset_health_probe_state_for_tests() -> None:
    """清空探针去抖状态（测试用）。"""
    _probe_failure_streaks.clear()
    _readiness_probe_failure_streaks.clear()


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ==================== Schemas ====================


class ServiceStatus(BaseModel):
    """服务状态"""

    name: str
    status: str  # healthy, unhealthy, unknown
    latency_ms: Optional[float] = None
    message: Optional[str] = None


class HealthResponse(BaseModel):
    """健康检查响应"""

    status: str  # healthy, degraded, unhealthy
    version: str
    environment: str
    timestamp: str
    services: List[ServiceStatus]


class SystemInfoResponse(BaseModel):
    """系统信息响应"""

    # 应用信息
    app_name: str
    app_version: str
    environment: str
    debug: bool

    # 运行时信息
    python_version: str
    platform: str
    hostname: str

    # 配置信息
    database_type: str
    storage_backend: str
    cache_backend: str
    task_queue: str

    # 系统资源
    cpu_count: int
    memory_total_gb: float
    memory_available_gb: float
    memory_percent: float
    disk_total_gb: float
    disk_free_gb: float
    disk_percent: float


class SystemStatsResponse(BaseModel):
    """系统统计响应"""

    # 数据库统计
    total_users: int
    total_tools: int
    total_tasks: int
    total_files: int

    # 任务统计
    pending_tasks: int = Field(
        description="等待执行的任务数：含 PENDING（待调度）与 QUEUED（已入队排队中）"
    )
    running_tasks: int = Field(description="正在执行的任务数：RUNNING")
    completed_tasks: int = Field(description="成功完成的任务数：SUCCESS")
    failed_tasks: int = Field(description="失败类任务数：含 FAILURE 与 TIMEOUT（超时）")
    canceled_tasks: int = Field(
        default=0, description="已取消任务数：CANCELED"
    )
    rejected_tasks: int = Field(
        default=0,
        description="准入被拒任务数：REJECTED（从未入队，不核销算力）",
    )

    # 当前进程内活跃的任务事件 SSE 订阅数（docs/05 §9：任务状态走 SSE）
    sse_subscriptions: int = 0


class WorkerResourceStatusItem(BaseModel):
    """单个在线 Worker 的静态能力和动态占用。"""

    worker_id: str
    queue: Optional[str] = None
    healthy: bool
    executor_types: List[str]
    tiers: List[str]
    cpu_capacity: Optional[float] = None
    cpu_used: float = 0.0
    cpu_available: Optional[float] = None
    memory_capacity_gb: Optional[float] = None
    memory_used_gb: float = 0.0
    memory_available_gb: Optional[float] = None
    parallelism: Optional[int] = None
    parallelism_used: int = 0
    parallelism_available: Optional[int] = None
    reservation_count: int = 0
    execution_count: int = 0
    gpu_count: Optional[int] = None
    gpu_memory_mb: Optional[int] = None


class WorkerResourceStatusResponse(BaseModel):
    """Worker 资源调度状态汇总。"""

    status: str
    timestamp: str
    total_workers: int
    workers: List[WorkerResourceStatusItem]
    error: Optional[str] = None


class ResourceQuotaScopeItem(BaseModel):
    """单个用户或项目 scope 的资源配额快照。"""

    scope_type: str
    scope_id: str
    cpu_limit: Optional[float] = None
    cpu_used: float = 0.0
    cpu_available: Optional[float] = None
    memory_limit_gb: Optional[float] = None
    memory_used_gb: float = 0.0
    memory_available_gb: Optional[float] = None
    parallelism_limit: Optional[int] = None
    parallelism_used: int = 0
    parallelism_available: Optional[int] = None
    gpu_requested_count: int = 0
    gpu_requested_memory_mb: int = 0
    rejection_counts: dict[str, int] = Field(default_factory=dict)


class ResourceQuotaStatusResponse(BaseModel):
    """用户/项目资源配额与拒绝原因汇总。"""

    enabled: bool
    timestamp: str
    gpu_scope_quota: str
    scopes: List[ResourceQuotaScopeItem]
    error: Optional[str] = None


# ==================== 健康检查 ====================

# 对外健康检查只返回粗粒度状态，绝不回显异常原文、绝对路径、Bucket 名、
# 执行器类型或 Celery 拓扑等内部细节；详细原因通过日志/管理员 /info 查看。
_PUBLIC_SERVICE_MESSAGES = {
    "healthy": "ok",
    "degraded": "degraded",
    "unhealthy": "unhealthy",
    "unknown": "unknown",
}


async def _collect_health_status(
    db: AsyncSession,
    probe_state: dict[str, int] | None = None,
) -> tuple[str, List[ServiceStatus]]:
    """运行内部健康检查，返回总体状态与含详细 message 的服务列表。

    ``probe_state`` 指定去抖计数用的字典：``/health`` 传默认（模块级 health
    计数），``/ready`` 传自己的计数，两类请求互不影响。
    """
    services: List[ServiceStatus] = []
    overall_status = "healthy"

    # 1. 检查数据库
    db_status = await _check_database(db)
    services.append(db_status)
    if db_status.status != "healthy":
        overall_status = "unhealthy"

    schema_status = await _check_database_schema(db)
    services.append(schema_status)
    if schema_status.status != "healthy":
        overall_status = "unhealthy"

    # 2. 检查缓存
    cache_status = await _check_cache(probe_state)
    services.append(cache_status)
    if cache_status.status != "healthy" and overall_status == "healthy":
        overall_status = "degraded"

    # 3. 检查存储
    storage_status = await _check_storage()
    services.append(storage_status)
    if storage_status.status != "healthy" and overall_status == "healthy":
        overall_status = "degraded"

    # 4. 检查 Tool Package 运行时可用性
    tool_package_status = await _check_tool_package_runtime(db)
    services.append(tool_package_status)
    if tool_package_status.status != "healthy" and overall_status == "healthy":
        overall_status = "degraded"

    executor_gateway_status = _check_executor_gateway()
    services.append(executor_gateway_status)
    if executor_gateway_status.status != "healthy" and overall_status == "healthy":
        overall_status = "degraded"

    # 5. 检查任务队列（如果启用）
    if settings.TASK_EXECUTION_BACKEND == "celery" and use_async_tasks():
        celery_status = await _check_celery(db)
        services.append(celery_status)
        if celery_status.status != "healthy" and overall_status == "healthy":
            overall_status = "degraded"

    return overall_status, services


def _sanitize_service_status(service: ServiceStatus) -> ServiceStatus:
    """把内部服务状态转换成对外可安全披露的粗粒度状态。"""
    return ServiceStatus(
        name=service.name,
        status=service.status,
        latency_ms=service.latency_ms,
        message=_PUBLIC_SERVICE_MESSAGES.get(service.status, "unknown"),
    )


@router.get("/health", summary="系统健康检查")
async def health_check(db: AsyncSession = Depends(get_db)):
    """
    检查系统各组件的健康状态

    返回：
    - status: healthy（所有服务正常）、degraded（部分服务异常）、unhealthy（核心服务异常）
    - services: 各服务的粗粒度状态（不包含内部实现细节）

    完整的诊断信息（异常原文、路径、Bucket、执行器拓扑等）只通过日志和
    管理员端点 GET /system/info 提供。
    """
    overall_status, services = await _collect_health_status(db)

    if overall_status != "healthy":
        logger.warning(
            "系统健康检查结果=%s，异常服务: %s",
            overall_status,
            "; ".join(
                f"{service.name}={service.status}: {service.message}"
                for service in services
                if service.status != "healthy"
            ),
        )

    return success_response(
        HealthResponse(
            status=overall_status,
            version=settings.APP_VERSION,
            # 匿名探针无需感知部署环境，统一脱敏为固定值
            environment="hidden",
            timestamp=utcnow().isoformat(),
            services=[_sanitize_service_status(service) for service in services],
        ).model_dump()
    )


@router.get("/ready", summary="就绪探针")
async def readiness_check(db: AsyncSession = Depends(get_db)):
    """K8s readiness 探针：核心服务不可用时返回 503。

    与 ``/health`` 的分工刻意分开：``/health`` 始终返回 200，供管理页展示
    ``degraded``/``unhealthy`` 的明细；``/ready`` 只给编排层判定是否摘流量，
    因此响应体仅含 ``status``，``unhealthy`` 时用 HTTP 503 表达。

    复用同一份 ``_collect_health_status``，避免两套判定口径漂移；但去抖状态
    用 ``_readiness_probe_failure_streaks`` 独立一份——编排层高频轮询本端点，
    不能让 ready 的成功/失败改变 ``/health`` 的 degraded 演进。
    探针清单改指向本端点属于 deploy/ 红区改动，需单独 PR。
    """
    overall_status, _services = await _collect_health_status(
        db, _readiness_probe_failure_streaks
    )
    # 刻意让 degraded 也返回 200，这是**有代价的取舍**，必须写清楚：
    #
    # 实际映射（见 _collect_health_status）：db / schema 异常 → unhealthy（503）；
    # cache、storage、tool_package、executor_gateway、celery 任一异常 → degraded（**仍 200**）。
    # 也就是说 celery 无 worker 或 executor gateway 不可用时，Pod 仍被判为 Ready 并接流量，
    # 此时用户提交的任务**必然失败**——这是已知窗口，不是"非核心依赖"那么简单。
    #
    # 为什么仍然返回 200：这三类依赖在部署初期/滚动更新时抖动频繁，一旦 503 会被编排层
    # 反复摘流量与重启 Pod，把"局部依赖抖动"放大成"整服务不可用"。当前选择是把判据交给
    # /health（管理页可见）与告警链路（Q-23/Q-27），而不是交给 kubelet 重启。
    #
    # 若要改成"核心依赖不可用即 503"，把 celery / executor_gateway 的分支从 degraded
    # 改为 unhealthy 即可（一行判断），但需同步调整部署就绪探针与滚动更新策略。
    http_status = 200 if overall_status in {"healthy", "degraded"} else 503
    if http_status == 503:
        logger.warning("就绪检查失败: status=%s", overall_status)
    return JSONResponse(
        status_code=http_status,
        content={"status": overall_status},
    )


async def _check_database(db: AsyncSession) -> ServiceStatus:
    """检查数据库连接"""
    start = utcnow()
    try:
        await db.execute(text("SELECT 1"))
        latency = (utcnow() - start).total_seconds() * 1000
        return ServiceStatus(
            name="database",
            status="healthy",
            latency_ms=round(latency, 2),
            message="数据库连接正常",
        )
    except Exception as e:
        return ServiceStatus(
            name="database", status="unhealthy", message=f"数据库连接失败: {str(e)}"
        )


async def _check_database_schema(db: AsyncSession) -> ServiceStatus:
    """检查数据库 Alembic 版本是否与代码迁移头一致。"""
    try:
        config = Config(str(PROJECT_ROOT / "alembic.ini"))
        script = ScriptDirectory.from_config(config)
        expected_heads = set(script.get_heads())
        if not expected_heads:
            return ServiceStatus(
                name="database_schema",
                status="unhealthy",
                message="Alembic 未找到迁移 head",
            )

        result = await db.execute(text("SELECT version_num FROM alembic_version"))
        current_revisions = {str(row[0]) for row in result.all() if row[0]}
        if current_revisions == expected_heads:
            return ServiceStatus(
                name="database_schema",
                status="healthy",
                message=f"Alembic schema 已是最新版本 ({', '.join(sorted(current_revisions))})",
            )

        current = ", ".join(sorted(current_revisions)) or "missing"
        expected = ", ".join(sorted(expected_heads))
        return ServiceStatus(
            name="database_schema",
            status="unhealthy",
            message=f"Alembic schema 版本不一致: current={current}, head={expected}",
        )
    except Exception as e:
        return ServiceStatus(
            name="database_schema",
            status="unhealthy",
            message=f"Alembic schema 检查失败: {str(e)}",
        )


async def _check_cache(probe_state: dict[str, int] | None = None) -> ServiceStatus:
    """检查缓存服务

    单次超时不判异常：Redis 偶发抖动（连接复用、网络瞬时拥塞）会让探测失败一次，
    但缓存对业务的实际影响是「慢」，不是「坏」。连续失败达到
    ``HEALTH_CHECK_FAILURE_THRESHOLD`` 次才对外报 unhealthy。
    """
    start = utcnow()
    try:
        from app.cache import get_cache_backend

        cache = get_cache_backend()

        # 测试写入和读取
        test_key = "_health_check_"
        test_value = "ok"
        await cache.set(test_key, test_value, expire=10)
        result = await cache.get(test_key)
        await cache.delete(test_key)

        latency = (utcnow() - start).total_seconds() * 1000

        if result == test_value:
            _probe_succeeded("cache", probe_state)
            return ServiceStatus(
                name="cache",
                status="healthy",
                latency_ms=round(latency, 2),
                message=f"缓存服务正常 ({settings.CACHE_BACKEND})",
            )
        _probe_failed("cache", probe_state)
        if not _is_beyond_threshold("cache", probe_state):
            return ServiceStatus(
                name="cache",
                status="healthy",
                latency_ms=round(latency, 2),
                message=(
                    "缓存读写不一致（连续 "
                    f"{_probe_streak('cache', probe_state)} 次，未达判定阈值）"
                ),
            )
        return ServiceStatus(
            name="cache", status="unhealthy", message="缓存读写不一致"
        )
    except Exception as e:
        _probe_failed("cache", probe_state)
        if _is_beyond_threshold("cache", probe_state):
            return ServiceStatus(
                name="cache", status="unhealthy", message=f"缓存服务异常: {str(e)}"
            )
        return ServiceStatus(
            name="cache",
            status="healthy",
            message=(
                f"缓存最近一次探活失败（连续 {_probe_streak('cache', probe_state)} 次），"
                f"未达判定阈值: {str(e)}"
            ),
        )


async def _check_storage() -> ServiceStatus:
    """检查存储服务"""
    try:
        from app.storage import get_storage_backend

        storage_backend = get_storage_backend()

        # 检查存储是否可用
        if settings.STORAGE_BACKEND == "local":
            # 本地存储检查目录是否可写
            storage_path = settings.STORAGE_PATH
            if os.path.exists(storage_path) and os.access(storage_path, os.W_OK):
                return ServiceStatus(
                    name="storage",
                    status="healthy",
                    message=f"本地存储正常 ({storage_path})",
                )
            else:
                return ServiceStatus(
                    name="storage",
                    status="unhealthy",
                    message=f"本地存储目录不可写: {storage_path}",
                )
        else:
            bucket_exists = await asyncio.wait_for(
                asyncio.to_thread(
                    storage_backend.client.bucket_exists,
                    storage_backend.bucket,
                ),
                timeout=3.0,
            )
            if not bucket_exists:
                return ServiceStatus(
                    name="storage",
                    status="unhealthy",
                    message=f"MinIO bucket 不存在: {storage_backend.bucket}",
                )
            return ServiceStatus(
                name="storage",
                status="healthy",
                message=f"MinIO bucket 可访问 ({storage_backend.bucket})",
            )
    except Exception as e:
        return ServiceStatus(
            name="storage", status="unhealthy", message=f"存储服务异常: {str(e)}"
        )


async def _recent_running_task_log_age(db: AsyncSession) -> float | None:
    """返回最近一条「运行中任务」日志距今的秒数；没有则 None。

    Worker 边跑任务边按游标把容器日志写进 ``task_logs``（``runtime_log_sync``，
    默认 10 秒一轮）。所以「最近还在写日志」是比 ping 更强的存活证据：
    ping 需要 Worker 空闲才能应答，而写日志恰恰发生在它忙的时候。
    """
    window = float(getattr(settings, "CELERY_WORKER_ACTIVITY_WINDOW_SECONDS", 0) or 0)
    if window <= 0:
        return None
    now = utcnow()
    latest = await db.scalar(
        select(func.max(TaskLog.timestamp))
        .join(Task, Task.id == TaskLog.task_id)
        .where(
            Task.status == TaskStatus.RUNNING.value,
            TaskLog.timestamp >= now - timedelta(seconds=window),
        )
    )
    if latest is None:
        return None
    return max(0.0, (now - latest).total_seconds())


async def _check_celery(db: AsyncSession | None = None) -> ServiceStatus:
    """检查 Celery broker 配置及至少一个活跃 Worker。

    三点与派发路径不同：

    1. Broker 地址取「实际生效值」——`settings.CELERY_BROKER_URL` 为空时回落到
       `celery_app.conf.broker_url`（程序化配置、测试替身都走这条路）。
    2. **不走探测缓存**。健康检查就是用来发现「Worker 刚死掉」的，用一份几分钟前的
       缓存回答等于把要发现的问题藏起来。一次 ``inspect().ping()`` 的代价在探针
       周期（通常 10~30 秒）下可以接受。
    3. **ping 不应答不等于 Worker 死了**。solo 池只有一个执行位，长任务跑起来后
       控制命令排在任务后面，ping 必然超时；此时改用「运行中的任务最近是否还在
       写日志」判断存活，否则界面上会出现「任务在跑，却报没有活跃 Worker」。
       ``db`` 为 None（纯单元调用）时跳过这条旁证。
    """

    from app.worker.health import _effective_broker_url, probe_workers

    broker_url = _effective_broker_url()
    if not broker_url:
        return ServiceStatus(
            name="celery", status="unhealthy", message="Celery broker 未配置"
        )

    availability = await probe_workers()
    if availability.available:
        return ServiceStatus(
            name="celery",
            status="healthy",
            message=f"Celery broker 正常，活跃 Worker 数: {len(availability.workers)}",
        )

    log_age: float | None = None
    if db is not None:
        try:
            log_age = await _recent_running_task_log_age(db)
        except Exception as exc:  # noqa: BLE001 - 旁证失败不能让健康检查本身 500
            logger.debug("读取运行日志新鲜度失败: %s", exc)

    if log_age is not None:
        return ServiceStatus(
            name="celery",
            status="healthy",
            message=(
                "Celery Worker 正在执行任务（ping 因忙碌未应答，"
                f"最近 {log_age:.0f} 秒内仍在写入运行日志）"
            ),
        )

    return ServiceStatus(
        name="celery",
        status="degraded",
        message="Celery broker 已配置，但没有活跃 Worker",
    )


def _check_executor_gateway() -> ServiceStatus:
    """检查 V1 Executor Gateway 已登记执行器类型和任务后端。"""
    executors = ", ".join(supported_executor_types())
    return ServiceStatus(
        name="executor_gateway",
        status="healthy",
        message=(
            "Executor Gateway 已配置: "
            f"task_backend={settings.TASK_EXECUTION_BACKEND}, executors={executors}"
        ),
    )


async def _check_tool_package_runtime(db: AsyncSession) -> ServiceStatus:
    """检查 Tool Package 新模型部署路径是否可读且发布版本可执行。"""
    try:
        if not settings.is_aidd_feature_enabled("TOOL_PACKAGE_V1_ENABLED"):
            return ServiceStatus(
                name="tool_package_runtime",
                status="unknown",
                message="Tool Package 功能未启用",
            )

        total_packages = await db.scalar(select(func.count(ToolPackage.id))) or 0
        published_packages = (
            await db.scalar(
                select(func.count(ToolPackage.id)).where(ToolPackage.status == "published")
            )
            or 0
        )
        ready_packages = (
            await db.scalar(
                select(func.count(ToolPackage.id))
                .join(
                    ToolPackageVersion,
                    ToolPackage.current_version_id == ToolPackageVersion.id,
                )
                .where(
                    ToolPackage.status == "published",
                    ToolPackageVersion.validation_status == "valid",
                    ToolPackageVersion.is_signed.is_(True),
                )
            )
            or 0
        )
        blocked_packages = published_packages - ready_packages
        if blocked_packages > 0:
            return ServiceStatus(
                name="tool_package_runtime",
                status="unhealthy",
                message=(
                    "Tool Package runtime 存在未就绪发布版本: "
                    f"ready={ready_packages}, blocked={blocked_packages}, total={total_packages}"
                ),
            )
        return ServiceStatus(
            name="tool_package_runtime",
            status="healthy",
            message=(
                "Tool Package runtime 可用: "
                f"ready={ready_packages}, published={published_packages}, total={total_packages}"
            ),
        )
    except Exception as e:
        return ServiceStatus(
            name="tool_package_runtime",
            status="unknown",
            message=f"Tool Package runtime 检查不可用: {str(e)}",
        )


# ==================== 系统信息 ====================


@router.get("/info", response_model=dict, summary="获取系统信息")
async def get_system_info(
    admin_user: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """
    获取系统详细信息（仅管理员可访问）

    包括：
    - 应用配置信息
    - 运行时环境信息
    - 系统资源使用情况
    - 各组件健康检查的完整诊断信息（异常原文/路径/Bucket/执行器拓扑等），
      这些细节不对外暴露，只在此管理员端点提供
    """
    # 系统资源（psutil.disk_usage 在部分 Windows/Python 组合上对 "/" 会报
    # SystemError，改用标准库 shutil 获取磁盘占用，行为一致且跨平台稳定）
    memory = psutil.virtual_memory()
    disk = shutil.disk_usage(os.path.abspath(os.sep))
    disk_percent = round(disk.used / disk.total * 100, 2) if disk.total else 0

    # 数据库类型
    if "sqlite" in settings.DATABASE_URL:
        db_type = "SQLite"
    elif "postgresql" in settings.DATABASE_URL:
        db_type = "PostgreSQL"
    else:
        db_type = "Unknown"

    # 任务队列
    task_queue = "Celery" if use_async_tasks() else "Sync (开发模式)"

    health_status, health_services = await _collect_health_status(db)

    payload = SystemInfoResponse(
        app_name=settings.APP_NAME,
        app_version=settings.APP_VERSION,
        environment=settings.ENVIRONMENT,
        debug=settings.DEBUG,
        python_version=platform.python_version(),
        platform=f"{platform.system()} {platform.release()}",
        hostname=platform.node(),
        database_type=db_type,
        storage_backend=settings.STORAGE_BACKEND,
        cache_backend=settings.CACHE_BACKEND,
        task_queue=task_queue,
        cpu_count=psutil.cpu_count(),
        memory_total_gb=round(memory.total / (1024**3), 2),
        memory_available_gb=round(memory.available / (1024**3), 2),
        memory_percent=memory.percent,
        disk_total_gb=round(disk.total / (1024**3), 2),
        disk_free_gb=round(disk.free / (1024**3), 2),
        disk_percent=disk_percent,
    ).model_dump()
    payload["health"] = {
        "status": health_status,
        "timestamp": utcnow().isoformat(),
        "services": [service.model_dump() for service in health_services],
    }
    return success_response(data=payload)


# ==================== 系统统计 ====================


@router.get("/stats", response_model=dict, summary="获取系统统计")
async def get_system_stats(
    admin_user: User = Depends(get_admin_user), db: AsyncSession = Depends(get_db)
):
    """
    获取系统统计数据（仅管理员可访问）

    包括：
    - 数据库统计（用户数、工具数、任务数、文件数）
    - 任务状态统计
    - 实时订阅数（任务事件 SSE）
    """
    from sqlalchemy import func
    from app.models.users import User
    from app.models.tools import Tool
    from app.models.tasks import Task, TaskStatus
    from app.models.files import File
    from app.services.task_event_hub import get_task_event_hub

    # 用户数
    users_result = await db.execute(select(func.count(User.id)))
    total_users = users_result.scalar()

    # 工具数
    tools_result = await db.execute(select(func.count(Tool.id)))
    total_tools = tools_result.scalar()

    # 任务数
    tasks_result = await db.execute(select(func.count(Task.id)))
    total_tasks = tasks_result.scalar()

    # 文件数
    files_result = await db.execute(select(func.count(File.id)))
    total_files = files_result.scalar()

    # 任务状态统计：六个桶必须完整划分八态，保证
    # pending+running+completed+failed+canceled+rejected == total_tasks。
    # pending 覆盖 PENDING+QUEUED（QUEUED 单独没有桶），failed 覆盖
    # FAILURE+TIMEOUT（超时也是失败），CANCELED/REJECTED 各占一桶。
    pending_result = await db.execute(
        select(func.count(Task.id)).where(
            Task.status.in_((TaskStatus.PENDING.value, TaskStatus.QUEUED.value))
        )
    )
    pending_tasks = pending_result.scalar()

    running_result = await db.execute(
        select(func.count(Task.id)).where(Task.status == TaskStatus.RUNNING.value)
    )
    running_tasks = running_result.scalar()

    completed_result = await db.execute(
        select(func.count(Task.id)).where(Task.status == TaskStatus.SUCCESS.value)
    )
    completed_tasks = completed_result.scalar()

    failed_result = await db.execute(
        select(func.count(Task.id)).where(
            Task.status.in_((TaskStatus.FAILURE.value, TaskStatus.TIMEOUT.value))
        )
    )
    failed_tasks = failed_result.scalar()

    canceled_result = await db.execute(
        select(func.count(Task.id)).where(Task.status == TaskStatus.CANCELED.value)
    )
    canceled_tasks = canceled_result.scalar()

    rejected_result = await db.execute(
        select(func.count(Task.id)).where(Task.status == TaskStatus.REJECTED.value)
    )
    rejected_tasks = rejected_result.scalar()

    # 任务事件 SSE 订阅数（进程内，单副本口径；多副本时各副本只统计自己）
    sse_subscriptions = get_task_event_hub().total_subscribers()

    return success_response(
        data=SystemStatsResponse(
            total_users=total_users,
            total_tools=total_tools,
            total_tasks=total_tasks,
            total_files=total_files,
            pending_tasks=pending_tasks,
            running_tasks=running_tasks,
            completed_tasks=completed_tasks,
            failed_tasks=failed_tasks,
            canceled_tasks=canceled_tasks,
            rejected_tasks=rejected_tasks,
            sse_subscriptions=sse_subscriptions,
        ).model_dump()
    )


@router.get(
    "/resource-workers",
    response_model=dict,
    summary="获取 Worker 资源状态",
)
async def get_resource_workers(admin_user: User = Depends(get_admin_user)):
    """返回在线 Worker 的能力、动态资源占用和剩余容量。"""
    from app.cache import get_cache
    from app.tasks.resource_lease import WorkerResourceLeaseManager
    from app.tasks.worker_capability_registry import WorkerCapabilityRegistry

    try:
        cache = get_cache()
        registry = WorkerCapabilityRegistry(
            cache=cache,
            ttl_seconds=settings.WORKER_CAPABILITY_TTL_SECONDS,
        )
        lease_manager = WorkerResourceLeaseManager(cache=cache)
        capabilities = await registry.list_active()
        workers: list[WorkerResourceStatusItem] = []

        for capability in capabilities:
            usage = await lease_manager.current_usage_summary(capability.worker_id)
            cpu_used = round(float(usage["cpu"]), 3)
            memory_used = round(float(usage["memory_gb"]), 3)
            parallelism_used = int(usage["parallelism"])
            workers.append(
                WorkerResourceStatusItem(
                    worker_id=capability.worker_id,
                    queue=capability.queue,
                    healthy=capability.healthy,
                    executor_types=list(capability.executor_types),
                    tiers=list(capability.tiers),
                    cpu_capacity=capability.cpu_capacity,
                    cpu_used=cpu_used,
                    cpu_available=(
                        round(max(capability.cpu_capacity - cpu_used, 0), 3)
                        if capability.cpu_capacity is not None
                        else None
                    ),
                    memory_capacity_gb=capability.memory_capacity_gb,
                    memory_used_gb=memory_used,
                    memory_available_gb=(
                        round(max(capability.memory_capacity_gb - memory_used, 0), 3)
                        if capability.memory_capacity_gb is not None
                        else None
                    ),
                    parallelism=capability.parallelism,
                    parallelism_used=parallelism_used,
                    parallelism_available=(
                        max(capability.parallelism - parallelism_used, 0)
                        if capability.parallelism is not None
                        else None
                    ),
                    reservation_count=int(usage["reservation_count"]),
                    execution_count=int(usage["execution_count"]),
                    gpu_count=capability.gpu_count,
                    gpu_memory_mb=capability.gpu_memory_mb,
                )
            )

        status = "unknown"
        if workers:
            status = "healthy" if all(item.healthy for item in workers) else "degraded"

        return success_response(
            data=WorkerResourceStatusResponse(
                status=status,
                timestamp=utcnow().isoformat(),
                total_workers=len(workers),
                workers=workers,
            ).model_dump()
        )
    except Exception as exc:
        logger.warning("Worker resource status unavailable: %s", exc)
        return success_response(
            data=WorkerResourceStatusResponse(
                status="unavailable",
                timestamp=utcnow().isoformat(),
                total_workers=0,
                workers=[],
                error="Worker resource status unavailable",
            ).model_dump()
        )


@router.get(
    "/resource-quotas",
    response_model=dict,
    summary="获取用户与项目资源配额",
)
async def get_resource_quotas(admin_user: User = Depends(get_admin_user)):
    """返回用户/项目 CPU、内存、并发配额及运行期拒绝原因。"""
    from app.cache import get_cache
    from app.tasks.resource_quota import build_resource_quota_manager

    try:
        quota_manager = build_resource_quota_manager(get_cache())
        if quota_manager is None:
            return success_response(
                data=ResourceQuotaStatusResponse(
                    enabled=False,
                    timestamp=utcnow().isoformat(),
                    gpu_scope_quota="allocator_managed",
                    scopes=[],
                ).model_dump()
            )

        snapshot = await quota_manager.current_scope_snapshot()
        scopes: list[ResourceQuotaScopeItem] = []
        for scope_type in ("user", "project"):
            for scope_id, entry in snapshot[scope_type].items():
                usage = entry.get("usage", {})
                limits = entry.get("limits", {})
                gpu_usage = entry.get("gpu_usage", {})
                cpu_limit = _optional_float(limits.get("cpu"))
                memory_limit = _optional_float(limits.get("memory_gb"))
                parallelism_limit = _optional_int(limits.get("parallelism"))
                cpu_used = round(float(usage.get("cpu", 0.0)), 3)
                memory_used = round(float(usage.get("memory_gb", 0.0)), 3)
                parallelism_used = int(usage.get("parallelism", 0))
                scopes.append(
                    ResourceQuotaScopeItem(
                        scope_type=scope_type,
                        scope_id=scope_id,
                        cpu_limit=cpu_limit,
                        cpu_used=cpu_used,
                        cpu_available=(
                            round(max(cpu_limit - cpu_used, 0), 3)
                            if cpu_limit is not None
                            else None
                        ),
                        memory_limit_gb=memory_limit,
                        memory_used_gb=memory_used,
                        memory_available_gb=(
                            round(max(memory_limit - memory_used, 0), 3)
                            if memory_limit is not None
                            else None
                        ),
                        parallelism_limit=parallelism_limit,
                        parallelism_used=parallelism_used,
                        parallelism_available=(
                            max(parallelism_limit - parallelism_used, 0)
                            if parallelism_limit is not None
                            else None
                        ),
                        gpu_requested_count=int(gpu_usage.get("count", 0)),
                        gpu_requested_memory_mb=int(gpu_usage.get("memory_mb", 0)),
                        rejection_counts={
                            str(key): int(value)
                            for key, value in (entry.get("rejection_counts") or {}).items()
                        },
                    )
                )

        return success_response(
            data=ResourceQuotaStatusResponse(
                enabled=True,
                timestamp=utcnow().isoformat(),
                gpu_scope_quota="allocator_managed",
                scopes=sorted(scopes, key=lambda item: (item.scope_type, item.scope_id)),
            ).model_dump()
        )
    except Exception as exc:
        logger.warning("Resource quota status unavailable: %s", exc)
        return success_response(
            data=ResourceQuotaStatusResponse(
                enabled=False,
                timestamp=utcnow().isoformat(),
                gpu_scope_quota="allocator_managed",
                scopes=[],
                error="Resource quota status unavailable",
            ).model_dump()
        )


# ==================== 配置管理 ====================


@router.get("/config", summary="获取系统配置（管理员）")
async def get_system_config(admin_user: User = Depends(get_admin_user)):
    """
    获取当前系统配置（仅管理员可访问）

    注意：敏感信息（密钥、密码等）会被隐藏
    """
    return success_response(
        data={
            "environment": settings.ENVIRONMENT,
            "debug": settings.DEBUG,
            "api_prefix": settings.API_V1_PREFIX,
            "database": {
                "type": "SQLite" if "sqlite" in settings.DATABASE_URL else "PostgreSQL",
                "pool_size": settings.DB_POOL_SIZE,
                "max_overflow": settings.DB_MAX_OVERFLOW,
            },
            "storage": {
                "backend": settings.STORAGE_BACKEND,
                "path": (
                    settings.STORAGE_PATH
                    if settings.STORAGE_BACKEND == "local"
                    else None
                ),
                "max_file_size_mb": settings.MAX_FILE_SIZE_MB,
            },
            "cache": {"backend": settings.CACHE_BACKEND},
            "jwt": {
                "algorithm": settings.JWT_ALGORITHM,
                "access_token_expire_minutes": settings.ACCESS_TOKEN_EXPIRE_MINUTES,
                "refresh_token_expire_days": settings.REFRESH_TOKEN_EXPIRE_DAYS,
            },
            "cors_origins": settings.CORS_ORIGINS,
            "log_level": settings.LOG_LEVEL,
        }
    )


@router.get("/feature-flags", response_model=dict, summary="获取功能开关状态（管理员）")
async def get_feature_flags(admin_user: User = Depends(get_admin_user)):
    """返回 AIDD 首月发布门禁开关，便于上线前审计。"""
    flags = settings.aidd_feature_flags()
    return success_response(
        data={
            "environment": settings.ENVIRONMENT,
            "items": flags,
            "enabled_count": sum(1 for item in flags if item["enabled"]),
            "total": len(flags),
        }
    )
