"""Q-11b：队列长度写入侧（beat → cache → 告警规则）。

这里刻意走**真实入口**：用例从内存 broker 真实入队 101 条消息，再按
``celery_app.conf.beat_schedule`` 找到周期任务的注册名，调用该注册任务的
``apply()``（即 beat 触发时执行的同一个任务对象），最后用默认告警规则与
真实指标读取函数评估。任何一环（beat 注册、任务包装、批量写入、读取侧）
被摘掉，用例都会变红。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from kombu.transport import memory

from app.cache.memory import CacheEntry, MemoryCacheBackend
from app.cache.redis_backend import RedisCacheBackend
from app.common.async_runtime import run_coro_sync
from app.common.time import utcnow
from app.monitoring import alert_rules
from app.monitoring.alert_rules import AlertRuleEngine, create_default_rules
from app.worker import queue_metrics


BEAT_ENTRY_NAME = "collect-celery-queue-lengths"


def _clear_memory_broker() -> None:
    memory.Channel.queues.clear()


def _enqueue_default_messages(count: int) -> None:
    from app.worker.celery_app import celery_app

    with celery_app.connection_for_write() as connection:
        channel = connection.default_channel
        for _ in range(count):
            channel._put("default", "payload")


def _queue_length_keys() -> dict[str, str]:
    return {
        name: queue_metrics.QUEUE_LENGTH_KEY_TEMPLATE.format(name=name)
        for name in queue_metrics.CELERY_QUEUE_NAMES
    }


def _build_queue_rule_engine() -> AlertRuleEngine:
    engine = AlertRuleEngine()
    for rule in create_default_rules():
        if rule.metric_name == "celery_queue_length":
            engine.register_rule(rule)
    engine.register_metric_provider(
        "celery_queue_length",
        alert_rules.check_celery_queue_length,
    )
    return engine


def test_collect_queue_lengths_reads_broker_size_for_all_queues() -> None:
    """从 broker 读出 101 条，且覆盖 AGENTS.md §4 的全部 8 个队列。"""
    _clear_memory_broker()
    try:
        _enqueue_default_messages(101)

        lengths = queue_metrics.collect_queue_lengths()

        assert lengths is not None
        assert lengths["default"] == 101
        assert set(lengths) == set(queue_metrics.CELERY_QUEUE_NAMES)
        # 空队列是真实的 0，要能被读出来；它不是「无数据」。
        assert lengths["monitoring"] == 0
    finally:
        _clear_memory_broker()


def test_beat_registered_task_records_backlog_and_real_rule_fires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """101 条真实消息 → beat 注册的任务入口 → 真实规则自动读到 101。

    反向验证：把 beat 注册项删掉（KeyError）、把任务包装改成不写缓存
    （``written`` 为空 → 规则读到 0 → 不触发），本用例都会失败。
    """
    from app.worker.celery_app import celery_app

    cache = MemoryCacheBackend()
    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda *args, **kwargs: cache,
    )

    beat_entry = celery_app.conf.beat_schedule[BEAT_ENTRY_NAME]
    assert beat_entry["schedule"] == 60.0
    assert celery_app.conf.task_routes[beat_entry["task"]] == {"queue": "monitoring"}

    _clear_memory_broker()
    try:
        _enqueue_default_messages(101)
        # 走 beat 配置里注册的任务对象，而不是直接调写入函数。
        result = celery_app.tasks[beat_entry["task"]].apply().get()
    finally:
        _clear_memory_broker()

    written = result["written"]
    assert written["default"] == 101
    assert set(written) == set(queue_metrics.CELERY_QUEUE_NAMES)

    for name, key in _queue_length_keys().items():
        assert run_coro_sync(cache.get(key)) == written[name]

    # 规则要求持续超阈值 duration 秒才真正告警；把 firing_since 提前模拟
    # 「上一轮已开始 firing」，本轮由真实规则完成持续时间判断。
    engine = _build_queue_rule_engine()
    state = engine.states["celery_queue_backlog"]
    state.is_firing = True
    state.firing_since = utcnow() - timedelta(seconds=301)

    alert = run_coro_sync(engine.check_rule("celery_queue_backlog"))

    assert alert is not None
    assert alert["current_value"] == 101
    assert alert["threshold"] == 100


def test_broker_unavailable_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """broker/Redis 不可用时不得写 0：读取侧应看到「无数据」。"""
    cache = MemoryCacheBackend()
    monkeypatch.setattr(queue_metrics, "collect_queue_lengths", lambda: None)

    written = run_coro_sync(
        queue_metrics.collect_and_record_queue_lengths(cache=cache)
    )

    assert written == {}
    assert run_coro_sync(cache.keys("celery:queue:*")) == []


def test_collection_error_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """采集抛错时同样一个键都不写，异常不向上冒泡。"""
    cache = MemoryCacheBackend()

    def boom() -> None:
        raise RuntimeError("broker down")

    monkeypatch.setattr(queue_metrics, "collect_queue_lengths", boom)

    written = run_coro_sync(
        queue_metrics.collect_and_record_queue_lengths(cache=cache)
    )

    assert written == {}
    assert run_coro_sync(cache.keys("celery:queue:*")) == []


class _AtomicOnlyCache(MemoryCacheBackend):
    """只允许批量写入的缓存：逐键 ``set`` 直接判失败。"""

    def __init__(self) -> None:
        super().__init__()
        self.batch_calls: list[tuple[dict[str, int], int | None]] = []

    async def set(self, *args, **kwargs):  # type: ignore[override]
        raise AssertionError("queue lengths must be published as one atomic batch")

    async def set_many(self, values, *, ex=None):  # type: ignore[override]
        self.batch_calls.append((dict(values), ex))
        return await super().set_many(values, ex=ex)


def test_record_queue_lengths_publishes_one_atomic_batch() -> None:
    """一轮采样只发起一次批量写入，带 TTL，且不夹带逐键 SET。"""
    cache = _AtomicOnlyCache()

    written = run_coro_sync(
        queue_metrics.record_queue_lengths(
            {"default": 101, "monitoring": 0, "not_a_queue": 7},
            cache=cache,
        )
    )

    assert written == {"default": 101, "monitoring": 0}
    assert len(cache.batch_calls) == 1
    batch, ttl = cache.batch_calls[0]
    assert batch == {
        "celery:queue:default:length": 101,
        "celery:queue:monitoring:length": 0,
    }
    assert ttl == queue_metrics.QUEUE_LENGTH_TTL_SECONDS


class _InterruptedMapping(dict):
    """读到第二个键时抛异常，模拟整批写入中途被打断。"""

    def items(self):
        items = list(super().items())
        yield items[0]
        raise ConnectionError("write interrupted mid-batch")


class _InterruptedBatchCache(MemoryCacheBackend):
    """真实内存缓存，但写入阶段被打断；用于验证 0/8 而不是只看返回值。"""

    def __init__(self) -> None:
        super().__init__()
        self.attempted_batch: dict[str, int] | None = None

    async def set_many(self, values, *, ex=None):  # type: ignore[override]
        self.attempted_batch = dict(values)
        return await super().set_many(_InterruptedMapping(values), ex=ex)


class _CleanupExplodingCache(MemoryCacheBackend):
    """写入前的过期清理抛异常；此时这一批键必须还没动过。"""

    async def _cleanup_expired(self):
        raise RuntimeError("cleanup failed before batch write")


def _assert_queue_lengths_absent(cache: MemoryCacheBackend) -> None:
    """逐键读真实缓存：存在性与 “返回失败” 必须一致。"""
    for key in _queue_length_keys().values():
        assert run_coro_sync(cache.exists(key)) is False
        assert run_coro_sync(cache.get(key)) is None


def test_batch_failure_leaves_zero_new_keys() -> None:
    """写入中途失败时，8 个键一个都不能新增（逐键读真实缓存确认）。"""
    cache = _InterruptedBatchCache()
    lengths = {name: index for index, name in enumerate(queue_metrics.CELERY_QUEUE_NAMES)}

    written = run_coro_sync(
        queue_metrics.record_queue_lengths(lengths, cache=cache)
    )

    assert written == {}
    # 整批键确实被尝试写入过（不是只写了一部分就返回）。
    assert cache.attempted_batch == {
        key: lengths[name] for name, key in _queue_length_keys().items()
    }
    _assert_queue_lengths_absent(cache)


def test_cleanup_failure_leaves_zero_new_keys() -> None:
    """清理异常发生在写入之前：报告失败时 8 个键必须一个都不存在。"""
    cache = _CleanupExplodingCache()
    # 92 个存量条目 + 8 个新键恰好凑到 100，复现审核触发清理的条件。
    for index in range(92):
        cache._cache[f"filler:{index}"] = CacheEntry(value=index)
    lengths = {name: index for index, name in enumerate(queue_metrics.CELERY_QUEUE_NAMES)}

    written = run_coro_sync(
        queue_metrics.record_queue_lengths(lengths, cache=cache)
    )

    assert written == {}
    _assert_queue_lengths_absent(cache)


def test_normal_batch_writes_all_keys_with_ttl() -> None:
    """正常路径：8 个键都在、值正确、TTL 生效。"""
    cache = MemoryCacheBackend()
    lengths = {name: index for index, name in enumerate(queue_metrics.CELERY_QUEUE_NAMES)}

    written = run_coro_sync(
        queue_metrics.record_queue_lengths(lengths, cache=cache)
    )

    assert written == lengths
    for name, key in _queue_length_keys().items():
        assert run_coro_sync(cache.exists(key)) is True
        assert run_coro_sync(cache.get(key)) == lengths[name]
        ttl = run_coro_sync(cache.ttl(key))
        assert 0 < ttl <= queue_metrics.QUEUE_LENGTH_TTL_SECONDS


class _FakePipeline:
    def __init__(self, redis_owner: "_FakeRedis") -> None:
        self.owner = redis_owner

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def set(self, key, value, ex=None):
        self.owner.queued.append((key, value, ex))

    async def execute(self):
        if self.owner.fail_before_exec:
            self.owner.queued.clear()
            raise ConnectionError("lost before EXEC")
        self.owner.store.update(
            {key: value for key, value, _ex in self.owner.queued}
        )
        self.owner.queued.clear()


class _FakeRedis:
    def __init__(self, *, fail_before_exec: bool = False) -> None:
        self.fail_before_exec = fail_before_exec
        self.queued: list[tuple[str, object, int | None]] = []
        self.store: dict[str, object] = {}
        self.transactions: list[bool] = []

    def pipeline(self, transaction: bool = False):
        self.transactions.append(transaction)
        return _FakePipeline(self)

    async def set(self, *args, **kwargs):
        raise AssertionError("set_many must not fall back to per-key SET")


def _redis_backend_with(fake_redis: _FakeRedis) -> RedisCacheBackend:
    backend = RedisCacheBackend(url="redis://127.0.0.1:1/0")
    backend._redis_for_current_loop = lambda: fake_redis  # type: ignore[method-assign]
    return backend


def test_redis_set_many_uses_one_transaction() -> None:
    """Redis 侧用一条 MULTI/EXEC 提交整批键，且每个键都带 TTL。"""
    fake = _FakeRedis()
    backend = _redis_backend_with(fake)

    stored = run_coro_sync(
        backend.set_many(
            {"celery:queue:default:length": 101},
            ex=queue_metrics.QUEUE_LENGTH_TTL_SECONDS,
        )
    )

    assert stored is True
    assert fake.transactions == [True]
    assert fake.store == {"scitool:celery:queue:default:length": 101}
    assert fake.queued == []


def test_redis_set_many_interrupted_before_exec_writes_no_key() -> None:
    """EXEC 前断开：整批命令不生效，缓存里一个键都不新增。"""
    fake = _FakeRedis(fail_before_exec=True)
    backend = _redis_backend_with(fake)

    with pytest.raises(ConnectionError):
        run_coro_sync(
            backend.set_many(
                {
                    "celery:queue:default:length": 101,
                    "celery:queue:monitoring:length": 0,
                },
                ex=queue_metrics.QUEUE_LENGTH_TTL_SECONDS,
            )
        )

    assert fake.store == {}
