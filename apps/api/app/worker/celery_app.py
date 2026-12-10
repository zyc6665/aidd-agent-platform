# apps/api/app/worker/celery_app.py
"""Celery 应用配置"""

from celery import Celery
from celery.signals import worker_process_init, worker_process_shutdown, worker_ready

from app.config import settings
from app.common.async_runtime import run_coro_sync


_kubernetes_runtime = None


def configure_managed_execution_runtime():
    """Register the configured managed execution Gateway in this worker process."""
    from app.execution.runtime import configure_execution_service
    from app.execution.transports.kubernetes_runtime import build_kubernetes_runtime

    runtime = build_kubernetes_runtime(settings)
    if runtime is not None:
        configure_execution_service(runtime.service)
    return runtime


def _ensure_managed_execution_runtime() -> None:
    """幂等地把执行器网关注册到当前进程。"""
    global _kubernetes_runtime
    if _kubernetes_runtime is None:
        _kubernetes_runtime = configure_managed_execution_runtime()


@worker_process_init.connect
def _configure_managed_execution_runtime_on_worker_start(**kwargs):
    # `prefork` 池才有子进程初始化；`threads`/`solo` 池不会触发这个信号，
    # 所以下面还必须再挂 `worker_ready`，否则执行器表是空的，
    # 提交任务时报「不支持的执行器类型: k8s_job」。
    _ensure_managed_execution_runtime()


@worker_ready.connect
def _configure_managed_execution_runtime_on_worker_ready(**kwargs):
    _ensure_managed_execution_runtime()


@worker_process_shutdown.connect
def _close_managed_execution_runtime_on_worker_shutdown(**kwargs):
    global _kubernetes_runtime
    if _kubernetes_runtime is not None:
        run_coro_sync(_kubernetes_runtime.close())
        _kubernetes_runtime = None


def create_celery_app() -> Celery:
    """
    创建 Celery 应用

    支持两种模式：
    1. 开发模式：使用内存队列（同步执行）
    2. 生产模式：使用 Redis 作为消息代理
    """
    # 根据环境选择消息代理
    if settings.CELERY_BROKER_URL:
        broker_url = settings.CELERY_BROKER_URL
        result_backend = settings.CELERY_RESULT_BACKEND or settings.CELERY_BROKER_URL
    else:
        # 开发模式：使用内存
        broker_url = "memory://"
        result_backend = "cache+memory://"

    app = Celery(
        "scitool_worker",
        broker=broker_url,
        backend=result_backend,
        include=[
            "app.worker.tasks",
        ]
    )

    heartbeat_queues = [
        queue.strip()
        for queue in (settings.WORKER_CAPABILITY_HEARTBEAT_QUEUES or "default").split(",")
        if queue.strip()
    ]
    heartbeat_schedule = {
        f"heartbeat-worker-capability-{queue}": {
            "task": "app.worker.tasks.heartbeat_worker_capability",
            "schedule": 30.0,
            "options": {"queue": queue},
        }
        for queue in heartbeat_queues
    }

    # Celery 配置
    app.conf.update(
        # 任务序列化
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",

        # 时区
        timezone=settings.CELERY_TIMEZONE,
        enable_utc=True,

        # 任务路由
        task_routes={
            "app.worker.tasks.execute_tool_task": {"queue": "tool_tasks"},
            "app.worker.tasks.cleanup_expired_files": {"queue": "maintenance"},
            "app.worker.tasks.reclaim_stale_gpu_leases": {"queue": "maintenance"},
            "app.worker.tasks.reclaim_stale_resource_reservations": {"queue": "maintenance"},
            "app.worker.tasks.reclaim_stale_cancellations": {"queue": "maintenance"},
            "app.worker.tasks.reconcile_execution_records": {"queue": "maintenance"},
            "app.worker.tasks.collect_celery_queue_lengths": {"queue": "monitoring"},
            "app.worker.tasks.collect_gpu_stats": {"queue": "monitoring"},
            "app.worker.tasks.run_alert_checks": {"queue": "monitoring"},
            "app.worker.tasks.deliver_business_notification": {"queue": "monitoring"},
        },

        # 默认队列
        task_default_queue="default",

        # 任务结果过期时间（1天）
        result_expires=86400,

        # 任务超时
        task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
        task_time_limit=settings.CELERY_TASK_TIME_LIMIT,

        # 并发控制
        worker_prefetch_multiplier=1,
        worker_concurrency=4,
        # 限制 Redis broker 建连与读写超时，防止通知等后台 publish 无限挂起
        broker_transport_options=(
            {"socket_connect_timeout": 2.0, "socket_timeout": 5.0}
            if broker_url.startswith(("redis://", "rediss://"))
            else {}
        ),

        # 任务重试
        task_acks_late=True,
        task_reject_on_worker_lost=True,

        # 定时任务
        beat_schedule={
            # 每小时清理过期文件
            "cleanup-expired-files": {
                "task": "app.worker.tasks.cleanup_expired_files",
                "schedule": 3600.0,
            },
            "reclaim-stale-gpu-leases": {
                "task": "app.worker.tasks.reclaim_stale_gpu_leases",
                "schedule": 60.0,
            },
            "reclaim-stale-resource-reservations": {
                "task": "app.worker.tasks.reclaim_stale_resource_reservations",
                "schedule": 60.0,
            },
            "reclaim-stale-cancellations": {
                "task": "app.worker.tasks.reclaim_stale_cancellations",
                "schedule": 60.0,
            },
            **heartbeat_schedule,
            "reconcile-execution-records": {
                "task": "app.worker.tasks.reconcile_execution_records",
                "schedule": float(settings.EXECUTION_RECORD_RECONCILE_INTERVAL_SECONDS),
            },
            # 每分钟收集 GPU 统计
            "collect-gpu-stats": {
                "task": "app.worker.tasks.collect_gpu_stats",
                "schedule": 60.0,
            },
            # 每分钟把各队列 LLEN 写入 celery:queue:<name>:length，供积压告警读取（Q-11b）
            "collect-celery-queue-lengths": {
                "task": "app.worker.tasks.collect_celery_queue_lengths",
                "schedule": 60.0,
            },
            # 每分钟执行一轮告警规则检查（Q-23）
            "run-alert-checks": {
                "task": "app.worker.tasks.run_alert_checks",
                "schedule": 60.0,
            },
        },
    )

    return app


# 创建 Celery 实例
celery_app = create_celery_app()


# 开发模式同步执行支持
class SyncTaskExecutor:
    """
    同步任务执行器

    开发环境下不启动 Celery Worker 时使用
    """

    @staticmethod
    async def execute_tool_task(task_id: str, params: dict):
        """同步执行工具任务"""
        from app.worker.tasks import _execute_tool_task_impl
        return await _execute_tool_task_impl(task_id, params)


def get_task_executor():
    """
    获取任务执行器

    开发模式返回同步执行器，生产模式返回 Celery
    """
    if settings.CELERY_BROKER_URL:
        return celery_app
    return SyncTaskExecutor()
