"""业务消息通知网关测试（Issue #386，附件1 §3.5.1）。

网关用 httpx.MockTransport 模拟；sleep / clock 注入为假实现，重试类测试不真实等待。
只有「硬截止」类用例用真实时间验证 wait_for 截断。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.common.redact import INVALID_URL, redact_url  # noqa: E402
from app.config import settings  # noqa: E402
from app.services import notification_gateway as gateway  # noqa: E402

GATEWAY_URL = "http://notify.internal.local/api/v1/events"
API_TOKEN = "notify-gateway-token-value"


class RecordingLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def _record(self, msg, *args, **kwargs):
        self.messages.append(msg % args if args else str(msg))

    warning = _record
    info = _record
    debug = _record
    error = _record


class Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0) if self.responses else 200
        if isinstance(item, Exception):
            raise item
        return httpx.Response(item, json={"ok": item < 400})


class FakeClock:
    """单调时钟替身：sleep 时推进时间，不真实等待。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def gateway_on(monkeypatch):
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_ENABLED", True)
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_URL", GATEWAY_URL)
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_API_TOKEN", API_TOKEN)
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_MAX_RETRIES", 2)


@pytest.fixture
def log(monkeypatch) -> RecordingLogger:
    recorder = RecordingLogger()
    monkeypatch.setattr(gateway, "logger", recorder)
    return recorder


def _event(**overrides) -> gateway.BusinessNotificationEvent:
    fields = dict(
        event_type="task.completed",
        resource_type="task",
        resource_id="task-1",
        status="completed",
        title="计算任务已完成",
        user_id="user-1",
    )
    fields.update(overrides)
    return gateway.BusinessNotificationEvent(**fields)


def _sleeps():
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    return calls, fake_sleep


# --------------------------------------------------------------------------- #
# 开关 / 基本投递
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_disabled_by_default_makes_no_request():
    assert settings.NOTIFY_GATEWAY_ENABLED is False
    recorder = Recorder([200])
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.send_business_notification(_event(), client=client)
    assert result.skipped is True
    assert result.delivered is False
    assert recorder.requests == []


@pytest.mark.asyncio
async def test_enabled_without_url_is_skipped(gateway_on, monkeypatch, log):
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_URL", None)
    result = await gateway.send_business_notification(_event())
    assert result.skipped is True
    assert result.error == "not_configured"


@pytest.mark.asyncio
async def test_success_sends_payload_and_idempotency_headers(gateway_on):
    recorder = Recorder([200])
    calls, fake_sleep = _sleeps()
    event = _event()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.send_business_notification(
            event, client=client, sleep=fake_sleep
        )
    assert result.delivered is True
    assert result.attempts == 1
    assert result.status_code == 200
    assert calls == []

    request = recorder.requests[0]
    assert str(request.url) == GATEWAY_URL
    assert request.headers["X-Event-Id"] == event.event_id
    assert request.headers["Authorization"] == f"Bearer {API_TOKEN}"
    body = json.loads(request.content)
    assert body["event_id"] == event.event_id
    assert body["event_type"] == "task.completed"
    assert body["resource_id"] == "task-1"
    assert body["source"] == gateway.EVENT_SOURCE
    assert body["occurred_at"]


@pytest.mark.asyncio
async def test_5xx_is_retried_with_backoff_and_same_event_id(gateway_on, monkeypatch):
    # 预算足够容纳两次退避时才完整重试。
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_TIMEOUT_SECONDS", 10.0)
    recorder = Recorder([503, 502, 200])
    clock = FakeClock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.send_business_notification(
            _event(), client=client, sleep=clock.sleep, clock=clock
        )
    assert result.delivered is True
    assert result.attempts == 3
    assert clock.sleeps == [0.5, 1.0]
    event_ids = {req.headers["X-Event-Id"] for req in recorder.requests}
    assert len(event_ids) == 1


@pytest.mark.asyncio
async def test_4xx_is_not_retried(gateway_on, log):
    recorder = Recorder([400, 200])
    calls, fake_sleep = _sleeps()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.send_business_notification(
            _event(), client=client, sleep=fake_sleep
        )
    assert result.delivered is False
    assert result.attempts == 1
    assert result.status_code == 400
    assert result.error == "http_400"
    assert len(recorder.requests) == 1
    assert calls == []


@pytest.mark.asyncio
async def test_network_errors_exhaust_retries_without_raising(gateway_on, log, monkeypatch):
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_TIMEOUT_SECONDS", 10.0)
    recorder = Recorder([httpx.ConnectError("refused")] * 3)
    clock = FakeClock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.send_business_notification(
            _event(), client=client, sleep=clock.sleep, clock=clock
        )
    assert result.delivered is False
    assert result.attempts == 3
    assert result.error == "network:ConnectError"
    assert clock.sleeps == [0.5, 1.0]

    joined = "\n".join(log.messages)
    assert "http://notify.internal.local/api/v1/events" in joined
    assert API_TOKEN not in joined
    assert "user-1" not in joined


@pytest.mark.asyncio
async def test_failure_log_strips_query_and_userinfo(gateway_on, log, monkeypatch):
    monkeypatch.setattr(
        settings,
        "NOTIFY_GATEWAY_URL",
        "http://svc:pw-SHOULD-NOT-LOG@notify.internal.local/api/v1/events?sig=sig-SHOULD-NOT-LOG",
    )
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_MAX_RETRIES", 0)
    recorder = Recorder([500])
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.send_business_notification(
            _event(), client=client, sleep=_sleeps()[1]
        )
    assert result.delivered is False
    assert result.error == "http_500"
    joined = "\n".join(log.messages)
    assert "gateway=http://notify.internal.local/api/v1/events " in joined
    assert "SHOULD-NOT-LOG" not in joined
    assert "svc" not in joined
    assert "?" not in joined
    assert API_TOKEN not in joined


@pytest.mark.asyncio
async def test_unexpected_client_error_never_raises(gateway_on, log):
    class BrokenClient:
        async def post(self, *args, **kwargs):
            raise RuntimeError("boom with secret path /etc/x")

    result = await gateway.send_business_notification(
        _event(), client=BrokenClient(), sleep=_sleeps()[1]
    )
    assert result.delivered is False
    assert result.error == "unexpected:RuntimeError"
    assert "/etc/x" not in "\n".join(log.messages)


# --------------------------------------------------------------------------- #
# 硬总截止时间
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_total_deadline_caps_attempts_and_backoff(gateway_on, log, monkeypatch):
    """每次尝试的超时都不越过总截止；预算不够「退避 + 再试」时停止重试。"""
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_MAX_RETRIES", 5)
    clock = FakeClock()
    deadline = clock.now + 1.0
    calls: list[tuple[float, float]] = []

    class SlowClient:
        async def post(self, url, *, json, headers, timeout):
            calls.append((clock.now, timeout))
            clock.now += min(0.3, timeout)  # 模拟每次请求耗时 0.3s
            return httpx.Response(503)

    result = await gateway.send_business_notification(
        _event(), client=SlowClient(), sleep=clock.sleep, clock=clock
    )
    assert result.delivered is False
    assert result.attempts == 2 < 6
    assert clock.sleeps == [0.5]
    for started, timeout in calls:
        assert started + timeout <= deadline + 1e-9
    assert clock.now <= deadline + 1e-9


@pytest.mark.asyncio
async def test_zero_budget_makes_no_attempt(gateway_on, log, monkeypatch):
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_TIMEOUT_SECONDS", 0)
    recorder = Recorder([200])
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.send_business_notification(_event(), client=client)
    assert result.delivered is False
    assert result.attempts == 0
    assert result.error == "deadline_exceeded"
    assert recorder.requests == []


@pytest.mark.asyncio
async def test_hanging_gateway_is_cut_off_at_total_deadline(gateway_on, log, monkeypatch):
    """真实时间：网关挂起时 wait_for 硬截断，总耗时不超过预算。"""
    budget = 0.3
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_TIMEOUT_SECONDS", budget)
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_MAX_RETRIES", 3)

    class HangingClient:
        def __init__(self) -> None:
            self.calls = 0

        async def post(self, *args, **kwargs):
            self.calls += 1
            await asyncio.sleep(30)

    client = HangingClient()
    started = time.monotonic()
    result = await gateway.send_business_notification(_event(), client=client)
    elapsed = time.monotonic() - started
    assert result.delivered is False
    assert result.error == "timeout"
    assert client.calls == 1
    assert elapsed < budget + 0.4


# --------------------------------------------------------------------------- #
# 任务终态 / worker 集成
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_notify_task_terminal_maps_timeout(gateway_on):
    recorder = Recorder([200])
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        result = await gateway.notify_task_terminal(
            "task-9", "timeout", user_id="u-9", project_id=None, client=client
        )
    assert result.delivered is True
    body = json.loads(recorder.requests[0].content)
    assert body["event_type"] == "task.timeout"
    assert body["status"] == "timeout"
    assert body["user_id"] == "u-9"
    assert body["project_id"] is None


# --------------------------------------------------------------------------- #
# worker 终态钩子：后台 daemon 线程 apply_async(retry=False)，主路径零阻塞
# --------------------------------------------------------------------------- #


class EnqueueRecorder:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self.error = error

    def __call__(self, *args, **kwargs):
        self.calls.append({"args": args, **kwargs})
        if self.error is not None:
            raise self.error


def _join_enqueue_threads(timeout: float = 5.0) -> None:
    """等待有界通知发布队列被常驻 daemon 线程排空。"""
    from app.worker import tasks as worker_tasks

    deadline = time.monotonic() + timeout
    while worker_tasks._business_notification_queue.unfinished_tasks > 0:
        if time.monotonic() >= deadline:
            raise AssertionError("business notification queue did not drain in time")
        time.sleep(0.01)


@pytest.fixture
def worker_tasks(monkeypatch):
    from app.worker import tasks as module

    async def must_not_be_awaited(*args, **kwargs):
        raise AssertionError("主路径不应直接调用通知网关")

    monkeypatch.setattr(gateway, "notify_task_terminal", must_not_be_awaited)
    monkeypatch.setattr(module, "use_direct_task_execution", lambda: False)
    return module


@pytest.mark.asyncio
async def test_worker_helper_is_noop_when_disabled(worker_tasks, monkeypatch):
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_ENABLED", False)
    enqueue = EnqueueRecorder(AssertionError("关闭时不应投递"))
    monkeypatch.setattr(worker_tasks.deliver_business_notification, "apply_async", enqueue)
    await worker_tasks.notify_business_gateway(
        SimpleNamespace(id="t-1", user_id="u-1", project_id=None), "completed"
    )
    _join_enqueue_threads()
    assert enqueue.calls == []


@pytest.mark.asyncio
async def test_worker_helper_enqueues_to_monitoring_queue(gateway_on, worker_tasks, monkeypatch):
    enqueue = EnqueueRecorder()
    monkeypatch.setattr(worker_tasks.deliver_business_notification, "apply_async", enqueue)
    await worker_tasks.notify_business_gateway(
        SimpleNamespace(id="t-2", user_id="u-2", project_id="p-2"), "failed"
    )
    _join_enqueue_threads()
    assert enqueue.calls == [
        {
            "args": ["t-2", "failed"],
            "kwargs": {"user_id": "u-2", "project_id": "p-2"},
            "queue": "monitoring",
            "retry": False,
        }
    ]


@pytest.mark.asyncio
async def test_worker_helper_returns_immediately_even_if_gateway_would_hang(
    gateway_on, worker_tasks, monkeypatch
):
    """投递不 await 网关：即便网关会挂 30s，钩子也立即返回。"""
    monkeypatch.setattr(
        worker_tasks.deliver_business_notification, "apply_async", EnqueueRecorder()
    )
    started = time.monotonic()
    await worker_tasks.notify_business_gateway(
        SimpleNamespace(id="t-3", user_id=None, project_id=None), "completed"
    )
    elapsed = time.monotonic() - started
    _join_enqueue_threads()
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_worker_helper_swallows_enqueue_exceptions(gateway_on, worker_tasks, monkeypatch):
    log = RecordingLogger()
    monkeypatch.setattr(worker_tasks, "logger", log)
    enqueue = EnqueueRecorder(RuntimeError(f"broker down {GATEWAY_URL}?token={API_TOKEN}"))
    monkeypatch.setattr(worker_tasks.deliver_business_notification, "apply_async", enqueue)
    await worker_tasks.notify_business_gateway(
        SimpleNamespace(id="t-4", user_id="u-4", project_id=None), "timeout"
    )
    _join_enqueue_threads()
    assert len(enqueue.calls) == 1
    joined = "\n".join(log.messages)
    assert "RuntimeError" in joined
    assert API_TOKEN not in joined
    assert "?" not in joined


@pytest.mark.asyncio
async def test_worker_helper_is_noop_in_direct_mode(gateway_on, worker_tasks, monkeypatch):
    monkeypatch.setattr(worker_tasks, "use_direct_task_execution", lambda: True)
    enqueue = EnqueueRecorder(AssertionError("直连模式不应投递"))
    monkeypatch.setattr(worker_tasks.deliver_business_notification, "apply_async", enqueue)
    await worker_tasks.notify_business_gateway(
        SimpleNamespace(id="t-5", user_id="u-5", project_id=None), "completed"
    )
    _join_enqueue_threads()
    assert enqueue.calls == []


@pytest.mark.asyncio
async def test_worker_helper_publishes_in_daemon_thread_without_blocking(
    gateway_on, worker_tasks, monkeypatch
):
    """同步 broker publish 卡住（broker 抖动）时，终态钩子仍立即返回。"""
    entered = threading.Event()
    release = threading.Event()
    seen: dict = {}

    def slow_apply_async(*args, **kwargs):
        seen.update(kwargs)
        seen["thread"] = threading.current_thread()
        entered.set()
        release.wait(10)

    monkeypatch.setattr(
        worker_tasks.deliver_business_notification, "apply_async", slow_apply_async
    )
    try:
        started = time.monotonic()
        await worker_tasks.notify_business_gateway(
            SimpleNamespace(id="t-6", user_id="u-6", project_id=None), "completed"
        )
        elapsed = time.monotonic() - started
        assert elapsed < 0.5
        assert entered.wait(5)
        assert seen["retry"] is False
        assert seen["queue"] == "monitoring"
        assert seen["args"] == ["t-6", "completed"]
        assert seen["thread"] is not threading.main_thread()
        assert seen["thread"].daemon is True
        assert seen["thread"].name == worker_tasks.BUSINESS_NOTIFICATION_THREAD_NAME
    finally:
        release.set()
        _join_enqueue_threads()


@pytest.mark.asyncio
async def test_worker_helper_swallows_thread_start_failure(gateway_on, worker_tasks, monkeypatch):
    log = RecordingLogger()
    monkeypatch.setattr(worker_tasks, "logger", log)

    class BrokenThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(worker_tasks, "_business_notification_worker_thread", None)
    monkeypatch.setattr(
        worker_tasks,
        "threading",
        SimpleNamespace(Thread=BrokenThread, Lock=threading.Lock),
    )
    enqueue = EnqueueRecorder(AssertionError("线程未启动时不应投递"))
    monkeypatch.setattr(worker_tasks.deliver_business_notification, "apply_async", enqueue)
    await worker_tasks.notify_business_gateway(
        SimpleNamespace(id="t-7", user_id=None, project_id=None), "failed"
    )
    assert enqueue.calls == []
    assert "RuntimeError" in "\n".join(log.messages)


@pytest.mark.asyncio
async def test_worker_helper_drops_when_bounded_queue_is_full(
    gateway_on, worker_tasks, monkeypatch
):
    """队列满时直接丢弃并记 warning，绝不堆积无界线程。"""
    import queue

    log = RecordingLogger()
    monkeypatch.setattr(worker_tasks, "logger", log)
    full_queue: queue.Queue = queue.Queue(maxsize=1)
    full_queue.put_nowait(("placeholder", [], {}))
    monkeypatch.setattr(worker_tasks, "_business_notification_queue", full_queue)
    monkeypatch.setattr(worker_tasks, "_ensure_business_notification_worker", lambda: None)

    enqueue = EnqueueRecorder()
    monkeypatch.setattr(worker_tasks.deliver_business_notification, "apply_async", enqueue)
    await worker_tasks.notify_business_gateway(
        SimpleNamespace(id="t-full", user_id="u-1", project_id=None), "completed"
    )
    assert enqueue.calls == []
    assert any("队列已满" in msg for msg in log.messages)


def test_deliver_task_is_routed_to_monitoring_queue():
    from app.worker.celery_app import celery_app

    routes = celery_app.conf.task_routes
    assert routes["app.worker.tasks.deliver_business_notification"] == {"queue": "monitoring"}


def test_deliver_task_runs_gateway(gateway_on, monkeypatch):
    from app.worker import tasks as worker_tasks

    calls: list[tuple] = []

    async def fake_notify(task_id, status, **kwargs):
        calls.append((task_id, status, kwargs))
        return SimpleNamespace(delivered=True, skipped=False, attempts=2, error=None)

    monkeypatch.setattr(gateway, "notify_task_terminal", fake_notify)
    result = worker_tasks.deliver_business_notification(
        "t-6", "completed", user_id="u-6", project_id="p-6"
    )
    assert calls == [("t-6", "completed", {"user_id": "u-6", "project_id": "p-6"})]
    assert result == {"delivered": True, "skipped": False, "attempts": 2, "error": None}


def test_deliver_task_is_noop_when_disabled(monkeypatch):
    from app.worker import tasks as worker_tasks

    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_ENABLED", False)

    async def must_not_be_called(*args, **kwargs):
        raise AssertionError("关闭时不应调用通知网关")

    monkeypatch.setattr(gateway, "notify_task_terminal", must_not_be_called)
    result = worker_tasks.deliver_business_notification("t-7", "completed")
    assert result["skipped"] is True


def test_deliver_task_swallows_gateway_exceptions(gateway_on, monkeypatch):
    from app.worker import tasks as worker_tasks

    async def exploding(*args, **kwargs):
        raise RuntimeError("gateway exploded")

    monkeypatch.setattr(gateway, "notify_task_terminal", exploding)
    result = worker_tasks.deliver_business_notification("t-8", "failed")
    assert result["delivered"] is False
    assert result["error"] == "unexpected:RuntimeError"


def test_deliver_task_bounds_hanging_notification(gateway_on, monkeypatch):
    """即便通知协程整体挂起，monitoring worker 也在「预算 + 0.5s」内放行。"""
    from app.worker import tasks as worker_tasks

    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_TIMEOUT_SECONDS", 0.2)

    async def hanging(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(gateway, "notify_task_terminal", hanging)
    started = time.monotonic()
    result = worker_tasks.deliver_business_notification("t-9", "completed")
    elapsed = time.monotonic() - started
    assert elapsed < 0.2 + 0.5 + 0.5
    assert result["delivered"] is False


# --------------------------------------------------------------------------- #
# 日志：httpx / httpcore 不得打印带 query 的完整 URL
# --------------------------------------------------------------------------- #


@pytest.fixture
def restore_logging():
    import logging

    root = logging.getLogger()
    saved_root = (root.level, list(root.handlers))
    saved = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    yield
    root.handlers[:] = saved_root[1]
    root.setLevel(saved_root[0])
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


def test_setup_logging_silences_httpx_url_logging(restore_logging, caplog):
    import logging

    from app.logging.config import LogConfig, setup_logging

    setup_logging(LogConfig(format="text"))
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

    caplog.set_level(logging.DEBUG)
    secret_url = f"{GATEWAY_URL}?code=portal-code-123&token={API_TOKEN}"
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        client.get(secret_url)
    assert "portal-code-123" not in caplog.text
    assert API_TOKEN not in caplog.text
    assert "?code=" not in caplog.text


@pytest.mark.parametrize(
    "module_name", ["app.services.notification_gateway", "app.auth.oidc_provider"]
)
def test_importing_http_module_quiets_httpx_loggers(module_name):
    """真实导入：API / worker 不经 setup_logging，模块加载本身就要把 httpx 压到 WARNING。"""
    script = (
        "import importlib, logging, sys\n"
        "logging.getLogger('httpx').setLevel(logging.DEBUG)\n"
        "logging.getLogger('httpcore').setLevel(logging.ERROR)\n"
        "importlib.import_module(sys.argv[1])\n"
        "print(logging.getLogger('httpx').level, logging.getLogger('httpcore').level)\n"
    )
    backend_dir = Path(__file__).resolve().parents[1] / "apps" / "api"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(backend_dir), env.get("PYTHONPATH")) if part
    )
    result = subprocess.run(
        [sys.executable, "-c", script, module_name],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    httpx_level, httpcore_level = (int(v) for v in result.stdout.split()[-2:])
    assert httpx_level == logging.WARNING
    # 已显式设为更高级别的不被降低
    assert httpcore_level == logging.ERROR


def test_quiet_http_client_loggers_never_lowers_explicit_level(restore_logging):
    from app.common.redact import quiet_http_client_loggers

    logging.getLogger("httpx").setLevel(logging.NOTSET)
    logging.getLogger("httpcore").setLevel(logging.CRITICAL)
    quiet_http_client_loggers()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.CRITICAL


def test_oidc_client_factory_reapplies_http_log_level(restore_logging):
    from app.auth import oidc_provider

    logging.getLogger("httpx").setLevel(logging.DEBUG)
    client = oidc_provider._build_http_client()
    try:
        assert logging.getLogger("httpx").level == logging.WARNING
    finally:
        asyncio.run(client.aclose())


@pytest.mark.asyncio
async def test_gateway_client_creation_reapplies_http_log_level(
    gateway_on, restore_logging, monkeypatch
):
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    logging.getLogger("httpcore").setLevel(logging.DEBUG)
    recorder = Recorder([200])
    real_async_client = httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(recorder.handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(gateway.httpx, "AsyncClient", fake_async_client)
    res = await gateway.notify_task_terminal("t-log-guard", "completed")
    assert res.delivered is True
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


@pytest.mark.asyncio
async def test_gateway_delivery_logs_never_contain_query_urls(
    gateway_on, restore_logging, caplog, monkeypatch
):
    import logging

    from app.logging.config import LogConfig, setup_logging

    setup_logging(LogConfig(format="text"))
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "NOTIFY_GATEWAY_URL", f"{GATEWAY_URL}?token={API_TOKEN}")
    recorder = Recorder([500, httpx.ConnectError("boom"), 200])
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        await gateway.notify_task_terminal("t-10", "completed", client=client)
    assert recorder.requests, "应实际发出请求"
    assert API_TOKEN not in caplog.text
    assert "?token=" not in caplog.text


# --------------------------------------------------------------------------- #
# redact_url
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("http://u:p@host.internal.local:8080/a/b?x=1#frag", "http://host.internal.local:8080/a/b"),
        ("https://notify.internal.local/api?token=abc", "https://notify.internal.local/api"),
        ("http://[::1]:9000/p?q=1", "http://[::1]:9000/p"),
        ("http://127.0.0.1", "http://127.0.0.1"),
        ("", INVALID_URL),
        (None, INVALID_URL),
        ("not a url", INVALID_URL),
        ("http://host.internal.local:badport/x", INVALID_URL),
    ],
)
def test_redact_url(raw, expected):
    assert redact_url(raw) == expected
