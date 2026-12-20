"""Campaign 后台任务占位（DD01，Wave 1 骨架）。

这些函数将由 worker 注册为 Celery 任务；本模块刻意**不导入 celery app**，
避免在导入时产生副作用。实际注册时须同时修改 worker 启动项、Beat、健康探针
与部署清单（设计 §2.3）。

所有函数均为纯端口占位：不打开数据库连接、不访问网络。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 租约与回收周期（设计 §6.4 初始值）。
HEARTBEAT_INTERVAL_SECONDS = 15
LEASE_TTL_SECONDS = 60
LEASE_REAP_INTERVAL_SECONDS = 30

#: 预留的 Celery 任务名（注册时使用，当前未注册）。
TASK_REAP_EXPIRED_LEASES = "campaigns.reap_expired_leases"
TASK_DELIVER_OUTBOX = "campaigns.deliver_outbox"
TASK_RECONCILE_EXECUTION_INTENTS = "campaigns.reconcile_execution_intents"
TASK_RECOVER_ON_STARTUP = "campaigns.recover_on_startup"


@dataclass(frozen=True)
class TaskRunSummary:
    """任务执行摘要，便于 worker 日志与健康探测。"""

    task_name: str
    processed: int = 0
    skipped: int = 0
    failed: int = 0


def reap_expired_leases(*, now_iso: str | None = None) -> TaskRunSummary:
    """回收过期的执行租约。

    由 worker 定时注册（建议间隔 30 秒）。实现时先核对已记录动作与工具回执，
    再从检查点新建 Run；过期者条件更新 0 行即视为已失去推进权。
    """
    raise NotImplementedError("Wave 1 skeleton: reap_expired_leases")


def deliver_outbox(*, limit: int = 100) -> TaskRunSummary:
    """投递未发出的 outbox 通知（按 event + topic 去重，重发不生成新业务尝试）。"""
    raise NotImplementedError("Wave 1 skeleton: deliver_outbox")


def reconcile_execution_intents() -> TaskRunSummary:
    """对账执行意图：找回唯一运行、核对后端状态与预算预留。"""
    raise NotImplementedError("Wave 1 skeleton: reconcile_execution_intents")


def recover_on_startup() -> TaskRunSummary:
    """worker 启动时的恢复入口：找回已提交但未推进的运行与未决意图。"""
    raise NotImplementedError("Wave 1 skeleton: recover_on_startup")


__all__ = [
    "HEARTBEAT_INTERVAL_SECONDS",
    "LEASE_REAP_INTERVAL_SECONDS",
    "LEASE_TTL_SECONDS",
    "TASK_DELIVER_OUTBOX",
    "TASK_RECOVER_ON_STARTUP",
    "TASK_RECONCILE_EXECUTION_INTENTS",
    "TASK_REAP_EXPIRED_LEASES",
    "TaskRunSummary",
    "deliver_outbox",
    "reap_expired_leases",
    "reconcile_execution_intents",
    "recover_on_startup",
]
