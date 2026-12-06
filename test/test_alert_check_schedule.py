"""Q-23：告警规则检查接入 beat（端到端自动执行、幂等、恢复、异常隔离）。

用例全部从 ``celery_app.conf.beat_schedule`` 找到注册的任务对象，调用
``apply()`` —— 也就是 beat 触发的同一个入口，不手工调用
``run_alert_checks()``。
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.cache.memory import MemoryCacheBackend
from app.common.async_runtime import run_coro_sync
from app.common.time import utcnow
from app.monitoring import alert_manager as alert_manager_module
from app.monitoring import alert_rules
from app.monitoring.alert_rules import AlertRuleConfig, RuleState, RuleType


BEAT_ENTRY_NAME = "run-alert-checks"
QUEUE_LENGTH_KEY = "celery:queue:default:length"
QUEUE_RULE = "celery_queue_backlog"


@pytest.fixture(autouse=True)
def _reset_alert_singletons(monkeypatch: pytest.MonkeyPatch):
    """每个用例用全新的规则引擎与告警管理器，避免 firing/冷却状态串场。

    同时把与本用例无关的 DB / NVML 指标换成常量：全局规则引擎每次都会评估
    全部默认规则，让它们去连测试库或探测显卡只会拖慢用例，还会在进程退出时
    留下未释放的 aiosqlite 线程。
    """
    alert_rules._rule_engine = None
    alert_manager_module._alert_manager = None

    # 告警去重与采集健康状态现在放在共享缓存里：每个用例换一份新的
    # Memory 后端，既不跨用例串状态，也不会去连真实 Redis。
    shared_cache = MemoryCacheBackend()
    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda *args, **kwargs: shared_cache,
    )

    async def _constant_metric() -> float:
        return 0.0

    monkeypatch.setattr(alert_rules, "check_task_failure_rate", _constant_metric)
    monkeypatch.setattr(alert_rules, "check_gpu_temperature", _constant_metric)

    yield
    alert_rules._rule_engine = None
    alert_manager_module._alert_manager = None


def _celery_app():
    from app.worker.celery_app import celery_app

    return celery_app


def _run_alert_round() -> dict:
    """通过 beat 注册的任务入口自动执行一轮告警检查。"""
    app = _celery_app()
    entry = app.conf.beat_schedule[BEAT_ENTRY_NAME]
    return app.tasks[entry["task"]].apply().get()


def _use_queue_length(monkeypatch: pytest.MonkeyPatch, value: int) -> MemoryCacheBackend:
    cache = MemoryCacheBackend()
    run_coro_sync(cache.set(QUEUE_LENGTH_KEY, value))
    monkeypatch.setattr(
        "app.cache.factory.get_cache_backend",
        lambda *args, **kwargs: cache,
    )
    return cache


def test_alert_checks_registered_in_beat_on_monitoring_queue() -> None:
    app = _celery_app()
    entry = app.conf.beat_schedule[BEAT_ENTRY_NAME]

    assert entry["task"] == "app.worker.tasks.run_alert_checks"
    assert entry["schedule"] == 60.0
    assert app.conf.task_routes[entry["task"]] == {"queue": "monitoring"}
    # 任务对象真实注册在 app 上：beat 发出去的消息能被执行。
    assert entry["task"] in app.tasks


def test_over_threshold_metric_fires_alert_without_manual_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超阈值 → 下一轮 beat 自动执行 → 告警产生；冷却期内不刷屏。"""
    _use_queue_length(monkeypatch, 101)

    # 第 1 轮：真实任务入口自动执行，规则进入 firing，但持续时间未满。
    first = _run_alert_round()
    assert first == {"events": []}
    engine = alert_rules.get_rule_engine()
    state = engine.states[QUEUE_RULE]
    assert state.is_firing is True

    # 模拟持续时间已满（仍然只走 beat 任务入口，不手工调用检查函数）。
    state.firing_since = utcnow() - timedelta(seconds=301)
    second = _run_alert_round()
    fired = [
        event
        for event in second["events"]
        if event["event"] == "firing" and event["rule_name"] == QUEUE_RULE
    ]
    assert len(fired) == 1
    assert fired[0]["current_value"] == 101
    assert fired[0]["threshold"] == 100
    assert state.trigger_count == 1
    # 通知渠道真实收到告警（不是只改了状态）。
    history = alert_manager_module.get_alert_manager()._alert_history
    assert any(alert.title == f"Alert: {QUEUE_RULE}" for alert in history)

    # 连续多轮仍超阈值：冷却期内不再重复告警。
    for _ in range(3):
        repeat = _run_alert_round()
        assert [
            event for event in repeat["events"] if event["event"] == "firing"
        ] == []
    assert state.trigger_count == 1


def test_recovery_emits_single_recovery_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _use_queue_length(monkeypatch, 101)
    _run_alert_round()
    engine = alert_rules.get_rule_engine()
    state = engine.states[QUEUE_RULE]
    state.firing_since = utcnow() - timedelta(seconds=301)
    _run_alert_round()
    assert state.is_firing is True

    # 指标回到阈值以下（仍在上一轮告警的冷却期内）：恢复不能等到冷却结束。
    run_coro_sync(cache.set(QUEUE_LENGTH_KEY, 0))
    recovered = _run_alert_round()
    recovery_events = [
        event
        for event in recovered["events"]
        if event["event"] == "recovery" and event["rule_name"] == QUEUE_RULE
    ]
    assert len(recovery_events) == 1
    assert recovery_events[0]["current_value"] == 0
    assert state.is_firing is False
    assert state.firing_since is None

    # 已经恢复后再跑一轮：不重复发恢复事件。
    again = _run_alert_round()
    assert [
        event for event in again["events"] if event["event"] == "recovery"
    ] == []


def test_alert_check_failure_is_contained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """检查函数整体抛错时任务不失败、不冒泡，其它 beat 任务照常注册。"""

    def boom():
        raise RuntimeError("rule engine exploded")

    monkeypatch.setattr("app.monitoring.alert_rules.run_alert_checks", boom)

    result = _run_alert_round()

    assert result == {"events": [], "error": "alert checks failed"}
    app = _celery_app()
    assert "collect-gpu-stats" in app.conf.beat_schedule
    assert "cleanup-expired-files" in app.conf.beat_schedule


def test_one_broken_rule_does_not_block_other_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单条规则在评估中抛错时，其余规则仍会被评估并触发。"""
    _use_queue_length(monkeypatch, 101)
    engine = alert_rules.get_rule_engine()

    # 故意把 severity 写成普通字符串：持续时间为 0 时读取 severity.value
    # 会抛 AttributeError，用来验证 check_all_rules 的单规则隔离。
    broken = AlertRuleConfig(
        name="broken_rule",
        description="intentionally broken",
        rule_type=RuleType.THRESHOLD,
        metric_name="celery_queue_length",
        severity="warning",  # type: ignore[arg-type]
        threshold=0,
        duration=0,
    )
    engine.rules = {"broken_rule": broken, **engine.rules}
    engine.states = {"broken_rule": RuleState(rule_name="broken_rule"), **engine.states}

    _run_alert_round()  # broken_rule 与正常规则都进入 firing
    engine.states[QUEUE_RULE].firing_since = utcnow() - timedelta(seconds=301)

    events = _run_alert_round()["events"]

    # broken_rule 抛错被吞掉，正常规则仍然产生 firing 事件。
    assert [
        event
        for event in events
        if event["event"] == "firing" and event["rule_name"] == QUEUE_RULE
    ]
    assert not [event for event in events if event["rule_name"] == "broken_rule"]
