"""Celery 队列积压指标写入侧（Q-11b）。

``app/monitoring/alert_rules.check_celery_queue_length`` 读取
``celery:queue:<name>:length``；Q-11a 之后读取侧在「无数据」时返回 None，
但在此之前全仓**没有任何写入方**，所以队列积压告警永远不会触发。

本模块由 beat 周期任务调用：从 broker 读取每个队列的待消费消息数（LLEN），
写入缓存键供告警规则读取。口径与读取侧对齐：

* 读到真实长度（包含 0）就写整数 —— 空队列是「健康」，不是「无数据」；
* broker / Redis 不可用时返回 None / 抛错，**一个键都不写**，让读取侧看到
  「无数据」而不是被伪造的 0（否则 Redis 挂了会显示「队列很健康」）。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.cache.base import CacheBackend


logger = logging.getLogger(__name__)

# 与 AGENTS.md §4 的启动命令保持一致：worker 必须消费这 8 个队列。
CELERY_QUEUE_NAMES: tuple[str, ...] = (
    "high_priority",
    "gpu_queue",
    "heavy_compute",
    "cpu_queue",
    "default",
    "tool_tasks",
    "maintenance",
    "monitoring",
)

QUEUE_LENGTH_KEY_TEMPLATE = "celery:queue:{name}:length"
# 比 beat 周期（60s）长，短暂一次任务丢失不会立刻让指标变成「无数据」；
# 但 beat 长时间不跑时键会自然过期，避免把陈旧长度当成实时值。
QUEUE_LENGTH_TTL_SECONDS = 600  # ≥ 2× 采集周期（60s），避免采集一停就自然过期导致"刚好恢复"


def collect_queue_lengths() -> dict[str, int] | None:
    """从 broker 读取各队列长度；broker 不可用时返回 None。"""
    # 延迟导入：queue_metrics 会被 worker/celery_app 的 beat 配置引用，
    # 顶层 import celery_app 会形成循环。
    from app.worker.celery_app import celery_app

    connection: Any = None
    try:
        connection = celery_app.connection_for_write()
        connection.ensure_connection(max_retries=1)
        channel = connection.default_channel
        size = getattr(channel, "_size", None)
        if size is None:
            logger.warning("Celery transport does not expose queue size; skip metrics")
            return None
        return {name: int(size(name)) for name in CELERY_QUEUE_NAMES}
    except Exception as exc:  # noqa: BLE001 - 指标收集失败不得影响 beat
        logger.warning("Failed to read Celery queue lengths: %s", exc)
        return None
    finally:
        if connection is not None:
            try:
                connection.release()
            except Exception:  # noqa: BLE001 - 关闭失败无需处理
                pass


async def record_queue_lengths(
    lengths: dict[str, int],
    *,
    cache: CacheBackend | None = None,
    ttl_seconds: int = QUEUE_LENGTH_TTL_SECONDS,
) -> dict[str, int]:
    """把本轮队列长度作为**一批**原子写入缓存，返回实际写入的项。

    一轮采样必须整批生效或整批不生效：逐键 SET 在连接中途失败时会留下
    「部分新值 + 部分旧值/缺失」的残缺快照，读侧无法分辨哪些键属于同一轮。
    写入失败时返回空 dict，且不该有任何键被新增。
    """
    if not lengths:
        return {}
    if cache is None:
        from app.cache.factory import get_cache_backend

        cache = get_cache_backend()

    batch = {
        name: int(lengths[name])
        for name in CELERY_QUEUE_NAMES
        if name in lengths
    }
    if not batch:
        return {}

    ttl = max(int(ttl_seconds), 1)
    keys = {
        QUEUE_LENGTH_KEY_TEMPLATE.format(name=name): value
        for name, value in batch.items()
    }
    try:
        stored = await cache.set_many(keys, ex=ttl)
    except Exception:  # noqa: BLE001 - 指标写入失败不得影响 beat
        logger.exception(
            "Failed to record Celery queue lengths as one atomic batch; no key written"
        )
        return {}
    if not stored:
        logger.warning("Celery queue length batch was not stored; no key written")
        return {}
    return batch


async def collect_and_record_queue_lengths(
    *,
    cache: CacheBackend | None = None,
) -> dict[str, int]:
    """读取 broker 长度并写入缓存；broker 不可用时返回空 dict（不写 0）。"""
    try:
        lengths = await asyncio.to_thread(collect_queue_lengths)
    except Exception:  # noqa: BLE001 - 采集失败视为无数据
        logger.exception("Celery queue length collection failed")
        return {}
    if not lengths:
        return {}
    return await record_queue_lengths(lengths, cache=cache)


__all__ = [
    "CELERY_QUEUE_NAMES",
    "QUEUE_LENGTH_KEY_TEMPLATE",
    "QUEUE_LENGTH_TTL_SECONDS",
    "collect_and_record_queue_lengths",
    "collect_queue_lengths",
    "record_queue_lengths",
]
