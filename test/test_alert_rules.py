import pytest

from app.monitoring import alert_rules


@pytest.fixture(autouse=True)
def _fresh_alert_state_cache(monkeypatch):
    """每个用例一份新的共享状态缓存，避免告警去重键在用例之间串场。

    规则引擎默认通过 ``get_cache_backend()`` 找缓存；这里换成 Memory 后端，
    既覆盖了「缓存可用」的共享去重路径，也不会去连真实 Redis。
    """
    from app.cache.memory import MemoryCacheBackend

    cache = MemoryCacheBackend()
    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda *args, **kwargs: cache,
    )
    return cache


class QueueLengthCache:
    def __init__(self, value):
        self.value = value
        self.key = None

    async def get(self, key: str):
        self.key = key
        return self.value


@pytest.mark.asyncio
async def test_celery_queue_length_uses_cache_backend_factory(monkeypatch):
    """Celery 队列长度检查应使用真实缓存工厂入口。"""
    cache = QueueLengthCache("7")
    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda: cache,
    )

    length = await alert_rules.check_celery_queue_length()

    assert length == 7
    assert cache.key == "celery:queue:default:length"


@pytest.mark.asyncio
async def test_celery_queue_length_is_none_when_key_missing(monkeypatch):
    """指标键缺失 = 无数据，返回 None 而不是 0（Q-11a）。"""
    cache = QueueLengthCache(None)
    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda: cache,
    )

    assert await alert_rules.check_celery_queue_length() is None


@pytest.mark.asyncio
async def test_celery_queue_length_is_none_on_cache_error(monkeypatch):
    """缓存读取失败时队列长度应为「无数据」None，不能谎报 0 条（Q-11a）。"""
    class FailingCache:
        async def get(self, key: str):
            raise RuntimeError("cache unavailable")

    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda: FailingCache(),
    )

    assert await alert_rules.check_celery_queue_length() is None


@pytest.mark.asyncio
async def test_rule_engine_skips_none_metric_without_marking_healthy():
    """规则引擎收到 None：不触发、也不把正在告警的规则当成已恢复（Q-11a）。"""
    from datetime import timedelta

    from app.common.time import utcnow
    from app.monitoring.alert_manager import AlertSeverity

    engine = alert_rules.AlertRuleEngine()
    rule = alert_rules.AlertRuleConfig(
        name="celery_queue_backlog",
        description="Celery queue has significant backlog",
        rule_type=alert_rules.RuleType.THRESHOLD,
        metric_name="celery_queue_length",
        severity=AlertSeverity.WARNING,
        threshold=100,
        operator=alert_rules.ComparisonOperator.GT,
        duration=0,
        cooldown=0,
    )
    engine.register_rule(rule)

    async def no_data():
        return None

    engine.register_metric_provider("celery_queue_length", no_data)

    state = engine.states[rule.name]
    # 模拟该规则此前已因积压处于 firing：无数据时不能被「恢复」。
    state.is_firing = True
    state.firing_since = utcnow() - timedelta(seconds=600)

    assert await engine.check_rule(rule.name) is None
    assert state.is_firing is True
    assert state.trigger_count == 0

    # 读数恢复且低于阈值，才允许恢复。
    async def below_threshold():
        return 3

    engine.register_metric_provider("celery_queue_length", below_threshold)
    assert await engine.check_rule(rule.name) is None
    assert state.is_firing is False


# ---------------------------------------------------------------------------
# Q-22：磁盘检查失败不得折算成「用了 0%」，挂载点可配置
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disk_usage_failure_returns_none_and_does_not_mark_recovered(monkeypatch):
    """``shutil.disk_usage`` 抛异常 → provider 返回 None，正在告警的规则不恢复。"""

    def failing_disk_usage(path):
        raise OSError(f"cannot stat {path}")

    monkeypatch.setattr("shutil.disk_usage", failing_disk_usage)

    assert await alert_rules.check_disk_usage() is None

    from datetime import timedelta

    from app.common.time import utcnow

    engine = alert_rules.AlertRuleEngine()
    rule = next(
        item
        for item in alert_rules.create_default_rules()
        if item.name == "disk_usage_high"
    )
    engine.register_rule(rule)
    engine.register_metric_provider(
        "disk_usage_percent", alert_rules.check_disk_usage
    )

    state = engine.states[rule.name]
    # 磁盘此前已经处于告警中：取不到读数时不能被静默标记为已恢复。
    state.is_firing = True
    state.firing_since = utcnow() - timedelta(seconds=rule.duration + 60)

    assert await engine.check_rule(rule.name) is None
    assert state.is_firing is True
    assert state.trigger_count == 0


@pytest.mark.asyncio
async def test_disk_usage_is_none_when_total_is_zero(monkeypatch):
    """总容量为 0 无法计算使用率，按「无数据」返回 None。"""

    monkeypatch.setattr("shutil.disk_usage", lambda path: (0, 0, 0))

    assert await alert_rules.check_disk_usage() is None


@pytest.mark.asyncio
async def test_disk_usage_85_percent_triggers_80_threshold_rule():
    """85% 读数在默认 80% 阈值规则上触发告警（Q-22 验收 2）。"""

    from datetime import timedelta

    from app.common.time import utcnow

    engine = alert_rules.AlertRuleEngine()
    rule = next(
        item
        for item in alert_rules.create_default_rules()
        if item.name == "disk_usage_high"
    )
    engine.register_rule(rule)

    async def high_disk_usage():
        return 85.0

    engine.register_metric_provider("disk_usage_percent", high_disk_usage)

    state = engine.states[rule.name]
    # 第一次评估只进入 firing（duration=300 秒尚未满足）。
    assert await engine.check_rule(rule.name) is None
    assert state.is_firing is True

    # 模拟「连续 85% 已超过持续时间」。
    state.firing_since = utcnow() - timedelta(seconds=rule.duration + 1)
    alert = await engine.check_rule(rule.name)

    assert alert is not None
    assert alert["rule_name"] == "disk_usage_high"
    assert alert["current_value"] == 85.0
    assert alert["threshold"] == 80.0


@pytest.mark.asyncio
async def test_disk_usage_uses_configured_mount_point(monkeypatch, tmp_path):
    """挂载点可由 ``DISK_USAGE_CHECK_PATH`` 覆盖（Q-22 验收 3）。"""

    observed: dict[str, str] = {}

    def fake_disk_usage(path):
        observed["path"] = path
        return (200, 170, 30)

    monkeypatch.setattr("shutil.disk_usage", fake_disk_usage)
    monkeypatch.setenv("DISK_USAGE_CHECK_PATH", str(tmp_path))

    assert await alert_rules.check_disk_usage() == pytest.approx(85.0)
    assert observed["path"] == str(tmp_path)


@pytest.mark.asyncio
async def test_disk_usage_defaults_to_root(monkeypatch):
    """未配置时仍检查 ``/``，不改变既有部署行为（Q-22 验收 3）。"""

    observed: dict[str, str] = {}

    def fake_disk_usage(path):
        observed["path"] = path
        return (100, 42, 58)

    monkeypatch.setattr("shutil.disk_usage", fake_disk_usage)
    monkeypatch.delenv("DISK_USAGE_CHECK_PATH", raising=False)

    assert await alert_rules.check_disk_usage() == pytest.approx(42.0)
    assert observed["path"] == "/"


@pytest.mark.asyncio
async def test_task_failure_rate_counts_timeout_as_failed(monkeypatch):
    """失败率必须把 TIMEOUT 计入失败：超时率升高同样意味着任务没跑成。"""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.database.base import Base, utcnow
    from app.models import projects as _project_models  # noqa: F401
    from app.models import tasks as _task_models  # noqa: F401
    from app.models import tools as _tool_models  # noqa: F401
    from app.models import users as _user_models  # noqa: F401
    from app.models.tasks import Task

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        for index, status in enumerate(("SUCCESS", "FAILURE", "TIMEOUT", "RUNNING")):
            session.add(
                Task(
                    tool_id=f"alert-tool-{index}",
                    tool_version_id="alert-version",
                    status=status,
                    created_at=utcnow(),
                )
            )
        await session.commit()

    monkeypatch.setattr("app.database.session.async_session_factory", factory)

    rate = await alert_rules.check_task_failure_rate()

    assert rate == pytest.approx(2 / 4)
    await engine.dispose()


def _alert_engine(
    clock,
    *,
    duration: int = 300,
    cooldown: int = 600,
    alert_manager=None,
    cache=None,
):
    engine = alert_rules.AlertRuleEngine(
        alert_manager=alert_manager,
        cache=cache,
    )
    engine.register_metric_provider("test.metric", lambda: clock["value"])
    engine.register_rule(
        alert_rules.AlertRuleConfig(
            name="test-rule",
            description="test rule",
            rule_type=alert_rules.RuleType.THRESHOLD,
            metric_name="test.metric",
            severity=alert_rules.AlertSeverity.WARNING,
            threshold=100,
            operator=alert_rules.ComparisonOperator.GT,
            duration=duration,
            cooldown=cooldown,
        )
    )
    return engine


@pytest.fixture
def virtual_clock(monkeypatch):
    """把 utcnow 换成可推进的虚拟时钟，避免用 sleep 验证分钟级窗口。"""
    from datetime import datetime, timedelta

    clock = {"now": datetime(2026, 1, 1, 0, 0, 0), "value": 101}
    monkeypatch.setattr(alert_rules, "utcnow", lambda: clock["now"])

    def advance(seconds: int) -> None:
        clock["now"] += timedelta(seconds=seconds)

    clock["advance"] = advance
    return clock


@pytest.mark.asyncio
async def test_sustained_threshold_alerts_only_once_despite_cooldown(virtual_clock):
    """同一段持续超阈值只告警一次；冷却不能让它按周期反复告警。"""
    engine = _alert_engine(virtual_clock)

    events = [await engine.check_rule("test-rule")]  # 首次进入 firing
    virtual_clock["advance"](300)
    events.append(await engine.check_rule("test-rule"))  # 达到 duration，告警
    # 远超 cooldown（10 分钟）仍持续超阈值：不得再告警。
    for _ in range(5):
        virtual_clock["advance"](600)
        events.append(await engine.check_rule("test-rule"))

    firing = [event for event in events if event and event["event"] == "firing"]
    recovery = [event for event in events if event and event["event"] == "recovery"]
    assert len(firing) == 1
    assert recovery == []
    assert engine.states["test-rule"].trigger_count == 1


@pytest.mark.asyncio
async def test_recovery_then_new_episode_alerts_again_after_cooldown(virtual_clock):
    """恢复后再次超阈值是新的一轮：冷却在这里才该起作用。"""
    engine = _alert_engine(virtual_clock)

    await engine.check_rule("test-rule")
    virtual_clock["advance"](300)
    first = await engine.check_rule("test-rule")
    assert first["event"] == "firing"

    # 回落：确实告过警，发一条恢复。
    virtual_clock["advance"](100)
    virtual_clock["value"] = 0
    recovery = await engine.check_rule("test-rule")
    assert recovery["event"] == "recovery"

    # 再次超阈值：先进入新一轮，duration 内不告警。
    virtual_clock["value"] = 101
    virtual_clock["advance"](10)
    assert await engine.check_rule("test-rule") is None
    virtual_clock["advance"](300)
    # 距上次告警仅 410 秒，仍在 600 秒冷却内。
    assert await engine.check_rule("test-rule") is None
    # 冷却结束且持续超阈值：新的一轮允许再告警一次。
    virtual_clock["advance"](200)
    second = await engine.check_rule("test-rule")
    assert second["event"] == "firing"
    # 同一轮继续超阈值，仍然只这一条。
    virtual_clock["advance"](600)
    assert await engine.check_rule("test-rule") is None
    assert engine.states["test-rule"].trigger_count == 2


@pytest.mark.asyncio
async def test_recovery_within_duration_sends_no_empty_recovery(virtual_clock):
    """首次超阈值但在 duration 内回落：既没告警，也不该发恢复。"""
    engine = _alert_engine(virtual_clock)

    assert await engine.check_rule("test-rule") is None  # 进入 firing，未告警
    virtual_clock["advance"](100)
    virtual_clock["value"] = 0
    assert await engine.check_rule("test-rule") is None

    state = engine.states["test-rule"]
    assert state.is_firing is False
    assert state.alerted_in_episode is False
    assert state.trigger_count == 0


@pytest.mark.asyncio
async def test_metric_collection_failure_alerts_after_three_stale_cycles(virtual_clock):
    """指标连续 3 个采集周期读不到：只产生一条独立的采集失效告警。"""
    engine = _alert_engine(virtual_clock)
    virtual_clock["value"] = 0
    assert await engine.check_all_rules() == []

    virtual_clock["value"] = None
    events = []
    for _ in range(4):
        virtual_clock["advance"](60)
        events.extend(await engine.check_all_rules())

    collection_alerts = [
        event
        for event in events
        if event["rule_name"].startswith(alert_rules.METRIC_COLLECTION_ALERT_PREFIX)
    ]
    assert len(collection_alerts) == 1
    alert = collection_alerts[0]
    assert alert["event"] == "firing"
    assert alert["severity"] == "warning"
    assert alert["metric_name"] == "test.metric"
    assert alert["threshold"] == alert_rules.METRIC_STALE_AFTER_SECONDS == 180
    assert alert["stale_seconds"] >= 180
    assert alert["last_success_at"] is not None
    # 采集失效是独立告警，不改变业务规则状态
    assert engine.states["test-rule"].is_firing is False


@pytest.mark.asyncio
async def test_metric_collection_recovery_requires_readable_value(virtual_clock):
    """读不到不算恢复；键恢复并读到正常值后才发恢复。"""
    engine = _alert_engine(virtual_clock)
    virtual_clock["value"] = 0
    await engine.check_all_rules()

    virtual_clock["value"] = None
    for _ in range(3):
        virtual_clock["advance"](60)
        await engine.check_all_rules()

    # 已发出采集失效告警但继续读不到：不得出现任何恢复（尤其 None 恢复）
    virtual_clock["advance"](60)
    events = await engine.check_all_rules()
    assert [event for event in events if event["event"] == "recovery"] == []

    # 键恢复写入，读到正常值后才发恢复
    virtual_clock["value"] = 7
    virtual_clock["advance"](60)
    events = await engine.check_all_rules()
    recoveries = [event for event in events if event["event"] == "recovery"]
    assert len(recoveries) == 1
    assert recoveries[0]["metric_name"] == "test.metric"
    assert recoveries[0]["current_value"] == 7
    assert recoveries[0]["severity"] == "info"


@pytest.mark.asyncio
async def test_real_provider_deleted_key_keeps_business_firing(virtual_clock, monkeypatch):
    """真实 provider + 缓存键复现评审探针（Q-27b）。

    写键 101 → 业务规则告警 → 删键 → 3 个采集周期后产生独立的
    ``metric_collection_stale:*`` 告警；业务规则保持 firing，绝不出现
    ``current_value=0`` 的业务恢复。写回键值后只恢复采集告警，业务规则
    仍在阈值上。
    """
    from app.cache.memory import MemoryCacheBackend

    cache = MemoryCacheBackend()
    await cache.set("celery:queue:default:length", 101)
    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda: cache,
    )

    engine = alert_rules.AlertRuleEngine()
    rule = next(
        item
        for item in alert_rules.create_default_rules()
        if item.name == "celery_queue_backlog"
    )
    engine.register_rule(rule)
    engine.register_metric_provider(
        "celery_queue_length", alert_rules.check_celery_queue_length
    )

    # 真实缓存读到 101：先进入 firing，达到 duration 后告警。
    assert await engine.check_rule(rule.name) is None
    virtual_clock["advance"](rule.duration)
    firing = await engine.check_rule(rule.name)
    assert firing["event"] == "firing"
    assert firing["current_value"] == 101
    state = engine.states[rule.name]
    assert state.is_firing is True
    assert state.trigger_count == 1

    # 删键：真实 provider 返回 None（Q-11a），3 个周期后报采集失效。
    await cache.delete("celery:queue:default:length")
    events = []
    for _ in range(3):
        virtual_clock["advance"](alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS)
        events.extend(await engine.check_all_rules())

    collection_alerts = [
        event
        for event in events
        if event["rule_name"].startswith(alert_rules.METRIC_COLLECTION_ALERT_PREFIX)
    ]
    assert len(collection_alerts) == 1
    assert collection_alerts[0]["event"] == "firing"
    assert collection_alerts[0]["metric_name"] == "celery_queue_length"

    # 关键回归：读不到期间不得出现任何业务事件，尤其 current_value=0 的恢复。
    assert [event for event in events if event["rule_name"] == rule.name] == []
    assert state.is_firing is True
    assert state.alerted_in_episode is True
    assert state.trigger_count == 1

    # 写回键值：只发采集恢复，业务规则仍超阈值、保持 firing。
    await cache.set("celery:queue:default:length", 101)
    virtual_clock["advance"](alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS)
    events = await engine.check_all_rules()
    recoveries = [event for event in events if event["event"] == "recovery"]
    assert len(recoveries) == 1
    assert recoveries[0]["rule_name"] == (
        f"{alert_rules.METRIC_COLLECTION_ALERT_PREFIX}:celery_queue_length"
    )
    assert recoveries[0]["current_value"] == 101
    assert [event for event in events if event["rule_name"] == rule.name] == []
    assert state.is_firing is True
    assert state.alerted_in_episode is True
    assert state.trigger_count == 1


# ---------------------------------------------------------------------------
# 评审整改：告警去重状态跨进程共享（prefork / 重启 / 多副本）
# ---------------------------------------------------------------------------


class _RecordingAlertManager:
    def __init__(self):
        self.calls = []

    async def send_alert(self, **kwargs):
        self.calls.append(kwargs)
        return object()


class _FlakyAlertManager:
    def __init__(self):
        self.fail = True
        self.calls = 0

    async def send_alert(self, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("notification channel down")
        return object()


@pytest.mark.asyncio
async def test_two_engines_share_cache_emit_single_firing_and_recovery(
    virtual_clock,
):
    """两个引擎实例共享一份 cache：同一轮只发一次告警、一次恢复。

    dev compose / k8s 的 worker 默认 prefork，同一规则会落到不同子进程；
    这条用例直接模拟两个独立引擎实例，约束共享去重选型的边界。
    """
    from app.cache.memory import MemoryCacheBackend

    cache = MemoryCacheBackend()
    manager = _RecordingAlertManager()
    engines = [
        _alert_engine(virtual_clock, alert_manager=manager, cache=cache)
        for _ in range(2)
    ]

    for engine in engines:
        assert await engine.check_rule("test-rule") is None
    virtual_clock["advance"](300)

    events = [await engine.check_rule("test-rule") for engine in engines]
    firing = [event for event in events if event and event["event"] == "firing"]
    assert len(firing) == 1
    assert len(
        [
            call
            for call in manager.calls
            if call["annotations"].get("event") == "firing"
        ]
    ) == 1

    # 持续超阈值多轮：共享 episode 仍然只允许一条告警。
    for _ in range(3):
        virtual_clock["advance"](60)
        round_events = [
            await engine.check_rule("test-rule") for engine in engines
        ]
        assert [event for event in round_events if event] == []

    # 恢复：任意一个子进程观察到都行，但只有一个进程能删除 episode 并发恢复。
    virtual_clock["value"] = 0
    virtual_clock["advance"](60)
    events = [await engine.check_rule("test-rule") for engine in engines]
    recovery = [
        event for event in events if event and event["event"] == "recovery"
    ]
    assert len(recovery) == 1
    assert len(
        [
            call
            for call in manager.calls
            if call["annotations"].get("event") == "recovery"
        ]
    ) == 1


@pytest.mark.asyncio
async def test_alert_manager_cooldown_shared_across_instances(
    _fresh_alert_state_cache,
):
    """AlertManager 的冷却不再依赖进程内 ``_last_alert_times``。"""
    from app.monitoring.alert_manager import AlertManager, AlertSeverity

    first = AlertManager()
    second = AlertManager()

    first_alert = await first.send_alert(
        title="shared dedupe",
        message="x",
        severity=AlertSeverity.WARNING,
        source="test",
        dedupe_key="review:shared",
        cooldown=300,
    )
    suppressed = await second.send_alert(
        title="shared dedupe",
        message="x",
        severity=AlertSeverity.WARNING,
        source="test",
        dedupe_key="review:shared",
        cooldown=300,
    )

    assert first_alert is not None
    assert suppressed is None


@pytest.mark.asyncio
async def test_failed_notification_does_not_consume_episode(virtual_clock):
    """通知发送失败不得先记 firing：下一轮必须还能重试（#325 P2）。"""
    from app.cache.memory import MemoryCacheBackend

    manager = _FlakyAlertManager()
    engine = _alert_engine(
        virtual_clock,
        alert_manager=manager,
        cache=MemoryCacheBackend(),
    )

    assert await engine.check_rule("test-rule") is None
    virtual_clock["advance"](300)

    failures_before = alert_rules.ALERT_NOTIFY_FAILURE_TOTAL
    assert await engine.check_rule("test-rule") is None
    state = engine.states["test-rule"]
    assert state.alerted_in_episode is False
    assert state.trigger_count == 0
    assert state.last_triggered is None
    assert alert_rules.ALERT_NOTIFY_FAILURE_TOTAL == failures_before + 1

    # 通道恢复后下一轮重新发送，且只记一次。
    manager.fail = False
    event = await engine.check_rule("test-rule")
    assert event is not None
    assert event["event"] == "firing"
    assert state.alerted_in_episode is True
    assert state.trigger_count == 1


# ---------------------------------------------------------------------------
# #326：从未采集到的指标不告警；提供者长期异常要告警并能恢复
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_never_collected_metric_never_warns(virtual_clock):
    """写入方尚未部署时指标键一直缺失：不得在 180s 后发永久 WARNING。"""
    from app.cache.memory import MemoryCacheBackend

    engine = _alert_engine(virtual_clock, cache=MemoryCacheBackend())
    virtual_clock["value"] = None

    events = []
    for _ in range(10):
        virtual_clock["advance"](
            alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS
        )
        events.extend(await engine.check_all_rules())

    assert events == []
    assert engine.states["test-rule"].is_firing is False


@pytest.mark.asyncio
async def test_provider_error_long_term_warns_once_and_recovers(virtual_clock):
    """提供者持续抛异常：不同于「从未观测到数据」，必须告警且能恢复。"""
    from app.cache.memory import MemoryCacheBackend

    provider_state = {"raise": True, "value": 7}

    def provider():
        if provider_state["raise"]:
            raise RuntimeError("metric source unavailable")
        return provider_state["value"]

    engine = alert_rules.AlertRuleEngine(cache=MemoryCacheBackend())
    engine.register_rule(
        alert_rules.AlertRuleConfig(
            name="test-rule",
            description="test rule",
            rule_type=alert_rules.RuleType.THRESHOLD,
            metric_name="test.metric",
            severity=alert_rules.AlertSeverity.WARNING,
            threshold=100,
            operator=alert_rules.ComparisonOperator.GT,
            duration=0,
        )
    )
    engine.register_metric_provider("test.metric", provider)

    events = []
    for _ in range(4):
        virtual_clock["advance"](
            alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS
        )
        events.extend(await engine.check_all_rules())

    provider_alerts = [
        event
        for event in events
        if event["rule_name"].startswith(
            alert_rules.METRIC_PROVIDER_ERROR_PREFIX
        )
    ]
    assert len(provider_alerts) == 1
    assert provider_alerts[0]["failure_reason"] == "provider_error"
    assert provider_alerts[0]["current_value"] is None

    # 继续异常不重复告警。
    virtual_clock["advance"](alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS)
    again = await engine.check_all_rules()
    assert not [
        event
        for event in again
        if event["rule_name"].startswith(
            alert_rules.METRIC_PROVIDER_ERROR_PREFIX
        )
    ]

    # 提供者恢复后读到真实值：发一条恢复，带上真实读数。
    provider_state["raise"] = False
    virtual_clock["advance"](alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS)
    recovered = await engine.check_all_rules()
    recoveries = [
        event for event in recovered if event["event"] == "recovery"
    ]
    assert len(recoveries) == 1
    assert recoveries[0]["rule_name"] == (
        f"{alert_rules.METRIC_PROVIDER_ERROR_PREFIX}:test.metric"
    )
    assert recoveries[0]["current_value"] == 7
    assert recoveries[0]["failure_reason"] == "provider_error"


@pytest.mark.asyncio
async def test_two_engines_share_collection_health_single_alert(virtual_clock):
    """两个引擎共享采集健康状态：一条采集失效告警、一条恢复。"""
    from app.cache.memory import MemoryCacheBackend

    cache = MemoryCacheBackend()
    manager = _RecordingAlertManager()
    engines = [
        _alert_engine(virtual_clock, alert_manager=manager, cache=cache)
        for _ in range(2)
    ]

    virtual_clock["value"] = 0
    for engine in engines:
        await engine.check_all_rules()

    virtual_clock["value"] = None
    events = []
    for _ in range(3):
        virtual_clock["advance"](
            alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS
        )
        for engine in engines:
            events.extend(await engine.check_all_rules())

    stale_alerts = [
        event
        for event in events
        if event["rule_name"].startswith(
            alert_rules.METRIC_COLLECTION_ALERT_PREFIX
        )
    ]
    assert len(stale_alerts) == 1
    assert stale_alerts[0]["event"] == "firing"

    virtual_clock["value"] = 7
    virtual_clock["advance"](alert_rules.METRIC_COLLECTION_INTERVAL_SECONDS)
    events = []
    for engine in engines:
        events.extend(await engine.check_all_rules())
    recoveries = [event for event in events if event["event"] == "recovery"]
    assert len(recoveries) == 1
    assert recoveries[0]["current_value"] == 7


@pytest.mark.asyncio
async def test_all_channel_failure_does_not_record_and_rolls_back_cooldown(
    virtual_clock, _fresh_alert_state_cache,
):
    """渠道全部失败：引擎不记账，AlertManager 回滚冷却，下一轮可重试。

    第二次复审 P2：``send_alert`` 以前逐渠道吞异常后仍 return alert，引擎
    便以为投递成功、开始记账；冷却键又是在真正投递之前占的，导致失败后的
    重试被自己占的冷却窗口挡住。
    """
    from app.cache.memory import MemoryCacheBackend
    from app.monitoring import alert_manager as alert_manager_module

    manager = alert_manager_module.AlertManager()
    log_channel = alert_manager_module.AlertChannel.LOG
    working_handler = manager._handlers[log_channel]

    async def failing_handler(alert):
        raise RuntimeError("log sink down")

    manager._handlers[log_channel] = failing_handler

    engine = _alert_engine(
        virtual_clock,
        alert_manager=manager,
        cache=MemoryCacheBackend(),
    )
    assert await engine.check_rule("test-rule") is None  # 进入 firing
    virtual_clock["advance"](300)

    assert await engine.check_rule("test-rule") is None
    state = engine.states["test-rule"]
    assert state.alerted_in_episode is False
    assert state.trigger_count == 0
    assert state.last_triggered is None
    assert manager._alert_history == []
    # 冷却占位已回滚，不会把下一轮重试挡在窗口外。
    assert await _fresh_alert_state_cache.get(
        "alert:cooldown:rule:test-rule"
    ) is None

    # 渠道恢复后同一轮立即重试成功，并且只记一次。
    manager._handlers[log_channel] = working_handler
    event = await engine.check_rule("test-rule")
    assert event is not None
    assert event["event"] == "firing"
    assert state.trigger_count == 1
    assert state.alerted_in_episode is True
    assert len(manager._alert_history) == 1
