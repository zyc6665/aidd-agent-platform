# apps/api/app/services/notification_gateway.py
"""业务消息通知网关（附件1 §3.5.1）。

把平台业务事件（目前是计算任务终态：完成 / 失败 / 超时）推送到甲方内网
消息网关。约束：

* 默认关闭（``NOTIFY_GATEWAY_ENABLED=False``），关闭时不创建任何 HTTP 客户端；
* 网络错误、超时与 5xx 按指数退避重试，4xx 不重试；``X-Event-Id`` 作幂等键；
* **硬总截止**：``NOTIFY_GATEWAY_TIMEOUT_SECONDS``（默认 2s）是一次投递的总预算。
  所有尝试与退避等待都按 ``time.monotonic()`` 计算的剩余预算执行：单次请求超时取
  ``min(总预算, 剩余预算)`` 并以 ``asyncio.wait_for`` 硬性截断；剩余预算不足以
  「退避 + 再试一次」时直接放弃重试；
* **绝不抛异常**：失败只记脱敏日志（URL 只记 ``scheme://host/path``，不记 query /
  userinfo / token / 响应体），返回 :class:`NotificationDeliveryResult`。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Optional

import httpx

from app.common.redact import quiet_http_client_loggers, redact_url
from app.common.time import utcnow_iso
from app.config import settings

logger = logging.getLogger(__name__)
# 真实生效点：API（uvicorn）与 Celery worker 都不经 setup_logging，模块加载即把
# httpx/httpcore 压到 WARNING，避免授权码、令牌随完整请求 URL 进日志。
quiet_http_client_loggers()

EVENT_SOURCE = "aidd-platform"

#: 任务终态 -> 事件类型 / 标题。
TASK_TERMINAL_EVENTS: dict[str, tuple[str, str]] = {
    "completed": ("task.completed", "计算任务已完成"),
    "failed": ("task.failed", "计算任务执行失败"),
    "timeout": ("task.timeout", "计算任务执行超时"),
}

_BACKOFF_BASE_SECONDS = 0.5
_BACKOFF_MAX_SECONDS = 4.0
#: 剩余预算低于该值时不再发起新的尝试（发出去也来不及收到响应）。
_MIN_ATTEMPT_SECONDS = 0.05

SleepFn = Callable[[float], Awaitable[Any]]
ClockFn = Callable[[], float]


@dataclass(frozen=True)
class BusinessNotificationEvent:
    """推送给消息网关的业务事件。"""

    event_type: str
    resource_type: str
    resource_id: str
    status: str
    title: str
    user_id: Optional[str] = None
    project_id: Optional[str] = None
    message: Optional[str] = None
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    occurred_at: str = field(default_factory=utcnow_iso)

    def to_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["source"] = EVENT_SOURCE
        return payload


@dataclass(frozen=True)
class NotificationDeliveryResult:
    """投递结果；``error`` 只含本模块生成的脱敏短码。"""

    delivered: bool
    skipped: bool = False
    attempts: int = 0
    status_code: Optional[int] = None
    error: Optional[str] = None


def notification_budget_seconds() -> float:
    """一次投递（含全部重试与退避）的硬总预算。"""
    try:
        return max(0.0, float(settings.NOTIFY_GATEWAY_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        return 0.0


def _backoff_delay(attempt: int) -> float:
    return min(_BACKOFF_BASE_SECONDS * (2 ** attempt), _BACKOFF_MAX_SECONDS)


async def send_business_notification(
    event: BusinessNotificationEvent,
    *,
    client: Optional[httpx.AsyncClient] = None,
    sleep: Optional[SleepFn] = None,
    clock: Optional[ClockFn] = None,
) -> NotificationDeliveryResult:
    """在硬总预算内投递一条业务事件；任何情况下都不抛异常。"""
    if not settings.NOTIFY_GATEWAY_ENABLED:
        return NotificationDeliveryResult(delivered=False, skipped=True, error="disabled")

    url = (settings.NOTIFY_GATEWAY_URL or "").strip()
    if not url:
        logger.warning("业务消息通知网关已启用但未配置 NOTIFY_GATEWAY_URL，跳过推送")
        return NotificationDeliveryResult(
            delivered=False, skipped=True, error="not_configured"
        )

    safe_url = redact_url(url)
    owns_client = client is None
    http: Optional[httpx.AsyncClient] = None
    attempts = 0
    last_status: Optional[int] = None
    last_error: Optional[str] = None
    try:
        sleep_fn = sleep or asyncio.sleep
        now = clock or time.monotonic
        budget = notification_budget_seconds()
        deadline = now() + budget
        max_retries = max(0, int(settings.NOTIFY_GATEWAY_MAX_RETRIES))
        headers = {
            "Content-Type": "application/json",
            "X-Event-Id": event.event_id,
        }
        token = (settings.NOTIFY_GATEWAY_API_TOKEN or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = event.to_payload()
        if client is None:
            quiet_http_client_loggers()
        http = client or httpx.AsyncClient(timeout=max(budget, _MIN_ATTEMPT_SECONDS))

        for attempt in range(max_retries + 1):
            remaining = deadline - now()
            if remaining <= _MIN_ATTEMPT_SECONDS:
                last_error = last_error or "deadline_exceeded"
                break
            attempts = attempt + 1
            per_attempt = min(budget, remaining)
            try:
                response = await asyncio.wait_for(
                    http.post(url, json=payload, headers=headers, timeout=per_attempt),
                    timeout=per_attempt,
                )
            except asyncio.TimeoutError:
                last_status = None
                last_error = "timeout"
            except httpx.HTTPError as exc:
                last_status = None
                last_error = f"network:{type(exc).__name__}"
            else:
                last_status = response.status_code
                if 200 <= response.status_code < 300:
                    return NotificationDeliveryResult(
                        delivered=True, attempts=attempts, status_code=last_status
                    )
                last_error = f"http_{response.status_code}"
                if response.status_code < 500:
                    # 4xx（及非预期的 1xx/3xx）是请求本身的问题，重试无意义。
                    break
            if attempt >= max_retries:
                break
            delay = _backoff_delay(attempt)
            if delay + _MIN_ATTEMPT_SECONDS >= deadline - now():
                # 剩余预算不够「退避 + 再试一次」，立即放弃，绝不超出总截止时间。
                break
            await sleep_fn(delay)
    except Exception as exc:  # noqa: BLE001  兜底：通知绝不阻断业务主流程
        last_error = f"unexpected:{type(exc).__name__}"
    finally:
        if owns_client and http is not None:
            try:
                await http.aclose()
            except Exception:  # noqa: BLE001
                pass

    logger.warning(
        "业务消息通知投递失败 event_id=%s event_type=%s gateway=%s attempts=%s error=%s",
        event.event_id,
        event.event_type,
        safe_url,
        attempts,
        last_error,
    )
    return NotificationDeliveryResult(
        delivered=False, attempts=attempts, status_code=last_status, error=last_error
    )


async def notify_task_terminal(
    task_id: str,
    status: str,
    *,
    user_id: Optional[str] = None,
    project_id: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
    sleep: Optional[SleepFn] = None,
    clock: Optional[ClockFn] = None,
) -> NotificationDeliveryResult:
    """任务终态通知。消息体只带状态文案，不带原始异常（避免泄露路径/参数）。"""
    if not settings.NOTIFY_GATEWAY_ENABLED:
        return NotificationDeliveryResult(delivered=False, skipped=True, error="disabled")
    try:
        event_type, title = TASK_TERMINAL_EVENTS.get(
            status, (f"task.{status}", "计算任务状态变更")
        )
        event = BusinessNotificationEvent(
            event_type=event_type,
            resource_type="task",
            resource_id=str(task_id),
            status=status,
            title=title,
            user_id=str(user_id) if user_id else None,
            project_id=str(project_id) if project_id else None,
            message=title,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("业务消息通知事件构造失败（已忽略）: %s", type(exc).__name__)
        return NotificationDeliveryResult(
            delivered=False, error=f"unexpected:{type(exc).__name__}"
        )
    return await send_business_notification(
        event, client=client, sleep=sleep, clock=clock
    )
