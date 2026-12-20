"""Phase C 平台维护任务占位（设计 v2.0 §3、§4、§5、§8）。

这些任务将由 worker 后续注册为 Celery 定时任务（本模块刻意**不导入 celery app**，
避免导入时产生副作用）；注册时须同时修改 worker 启动项、Beat、健康探针与部署清单。
所有函数只返回统计摘要，占位实现不打开数据库连接、不访问网络。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 预留的 Celery 任务名（注册时使用，当前未注册）。
TASK_RECONCILE_INFERENCE_ATTEMPTS = "platform.reconcile_inference_attempts"
TASK_PURGE_SANDBOX_TEMP = "platform.purge_sandbox_temp"
TASK_REBUILD_MEMORY_INDEX = "platform.rebuild_memory_index"

#: 建议的巡检周期（秒），后续由 Beat 配置引用。
INFERENCE_RECONCILE_INTERVAL_SECONDS = 60
SANDBOX_PURGE_INTERVAL_SECONDS = 300
MEMORY_INDEX_REBUILD_INTERVAL_SECONDS = 120


@dataclass(frozen=True, slots=True)
class PlatformTaskSummary:
    """一次平台维护任务的执行摘要。"""

    task_name: str
    processed: int = 0
    reconciled: int = 0
    skipped: int = 0
    failed: int = 0


def reconcile_inference_attempts(
    *,
    now_iso: str | None = None,
) -> PlatformTaskSummary:
    """按推理服务回单对账未结尝试（Wave 1 占位，返回零计数摘要）。

    实现时重复回单不重复扣费，未知状态继续追查并保留预留。
    """
    return PlatformTaskSummary(task_name=TASK_RECONCILE_INFERENCE_ATTEMPTS)


def purge_sandbox_temp(*, now_iso: str | None = None) -> PlatformTaskSummary:
    """回收过期隔离暂存空间并保留受控诊断（Wave 1 占位，返回零计数摘要）。"""
    return PlatformTaskSummary(task_name=TASK_PURGE_SANDBOX_TEMP)


def rebuild_memory_index(*, now_iso: str | None = None) -> PlatformTaskSummary:
    """重建记忆反向依赖索引并清理失效检索缓存（Wave 1 占位，返回零计数摘要）。"""
    return PlatformTaskSummary(task_name=TASK_REBUILD_MEMORY_INDEX)


__all__ = [
    "INFERENCE_RECONCILE_INTERVAL_SECONDS",
    "MEMORY_INDEX_REBUILD_INTERVAL_SECONDS",
    "SANDBOX_PURGE_INTERVAL_SECONDS",
    "TASK_PURGE_SANDBOX_TEMP",
    "TASK_REBUILD_MEMORY_INDEX",
    "TASK_RECONCILE_INFERENCE_ATTEMPTS",
    "PlatformTaskSummary",
    "purge_sandbox_temp",
    "rebuild_memory_index",
    "reconcile_inference_attempts",
]
