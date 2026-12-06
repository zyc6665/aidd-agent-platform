import pytest

from app.monitoring import alert_rules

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
