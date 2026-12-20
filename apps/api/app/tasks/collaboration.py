"""AI 协作维护任务占位（Phase B / 设计 v2.0 §4.1、§5）。

这些任务将由 worker 后续注册为 Celery 定时任务（本模块刻意**不导入 celery app**，
避免导入时产生副作用）；注册时须同时修改 worker 启动项、Beat、健康探针与部署
清单。所有函数只返回统计摘要，占位实现不打开数据库连接、不访问网络。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 预留的 Celery 任务名（注册时使用，当前未注册）。
TASK_EXPIRE_WAITPOINTS = "collaboration.expire_waitpoints"
TASK_REAP_STALE_DELEGATIONS = "collaboration.reap_stale_delegations"
TASK_CLOSE_STALE_CYCLES = "collaboration.close_stale_cycles"

#: 建议的巡检周期（秒），后续由 Beat 配置引用。
WAITPOINT_EXPIRE_INTERVAL_SECONDS = 30
DELEGATION_REAP_INTERVAL_SECONDS = 60
CYCLE_CLOSE_INTERVAL_SECONDS = 300


@dataclass(frozen=True, slots=True)
class CollaborationTaskSummary:
    """一次协作维护任务的执行摘要。"""

    task_name: str
    processed: int = 0
    expired: int = 0
    skipped: int = 0
    failed: int = 0


def expire_waitpoints(*, now_iso: str | None = None) -> CollaborationTaskSummary:
    """扫描到期的等待点并触发一次兜底整理（Wave 1 占位，返回零计数摘要）。

    实现时须保证 ``thread_id + turn + generation`` 唯一与单次唤醒；超时只记缺口，
    禁止把超时当作不合格，后到结果保留在收件箱。
    """
    return CollaborationTaskSummary(task_name=TASK_EXPIRE_WAITPOINTS)


def reap_stale_delegations(*, now_iso: str | None = None) -> CollaborationTaskSummary:
    """回收过期委派与陈旧租约（Wave 1 占位，返回零计数摘要）。

    实现时按 delivered/blocked/failed/timeout 分别记录名单并生成必要组缺口；
    禁止把超时当作失败，允许重试、等待输入或部分交付。
    """
    return CollaborationTaskSummary(task_name=TASK_REAP_STALE_DELEGATIONS)


def close_stale_cycles(*, now_iso: str | None = None) -> CollaborationTaskSummary:
    """关闭长期停滞的迭代轮次（Wave 1 占位，返回零计数摘要）。

    实现时记录停止原因与仍未满足的缺口，不派发新作业，并继续追踪未结算后台任务。
    """
    return CollaborationTaskSummary(task_name=TASK_CLOSE_STALE_CYCLES)


__all__ = [
    "CYCLE_CLOSE_INTERVAL_SECONDS",
    "DELEGATION_REAP_INTERVAL_SECONDS",
    "TASK_CLOSE_STALE_CYCLES",
    "TASK_EXPIRE_WAITPOINTS",
    "TASK_REAP_STALE_DELEGATIONS",
    "WAITPOINT_EXPIRE_INTERVAL_SECONDS",
    "CollaborationTaskSummary",
    "close_stale_cycles",
    "expire_waitpoints",
    "reap_stale_delegations",
]
