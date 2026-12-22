"""最小 LLM 客户端：OpenAI 兼容 ``/chat/completions``。

只依赖平台已有的 ``httpx``。地址走内网网关（``127.0.0.1``），不触公网，
离线合规扫描允许 loopback 地址。

工作台需要把「思考过程」和「正文」分开呈现：
- 网关 ``group/workbuddy`` / ``group/hy4`` 原生返回 ``delta.reasoning_content``；
- 部分模型把 ``思考...`` 混在 ``delta.content`` 里，这里用轻状态机拆开；
- 因此对外暴露 :func:`chat_stream_events`，逐步 yield ``reasoning`` / ``content`` 事件。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import ssl
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, AsyncIterator

import certifi
import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_API_KEY = "magpie"
DEFAULT_MODEL = "group/workbuddy"
# 思考链也计入 max_tokens：默认给足 4096，否则推理稍长就会把正文挤空。
DEFAULT_MAX_TOKENS = 4096
# 单次流读取的硬上限：网关完全不发数据时也不能无限挂住会话。
STREAM_READ_TIMEOUT_SECONDS = 120.0
# 瞬时故障重试：AGENT_LLM_RETRIES 为额外尝试次数（0 关闭）。只针对
# 连接错误 / 超时 / 429 / 5xx / 上游「overloaded」这类可恢复故障；
# 参数错误、鉴权失败、finish_reason 截断等确定性失败不重试。
_TRANSIENT_STATUS = {408, 409, 425, 429}
_TRANSIENT_MARKERS = (
    "overloaded", "rate limit", "too many requests", "temporarily",
    "unavailable", "try again", "timeout", "timed out", "connection",
    "reset by peer", "closed", "eof",
)


def _max_retries() -> int:
    try:
        return max(0, min(5, int(os.getenv("AGENT_LLM_RETRIES", "2"))))
    except ValueError:
        return 2


def _backoff_delay(attempt: int) -> float:
    """指数退避 + 抖动：1s、2s、4s…，封顶 8s。"""
    return min(1.0 * (2 ** attempt), 8.0) * random.uniform(0.8, 1.2)


def _is_retryable_status(code: int) -> bool:
    return code in _TRANSIENT_STATUS or code >= 500


def _is_transient_text(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _TRANSIENT_MARKERS)


class _TransientStreamError(RuntimeError):
    """上游在流里回报的可恢复错误（overloaded / rate limit 等），触发重试。"""

# 工作台可选的模型清单（与 GET /agent/models 的返回逐字一致）。
CURATED_MODELS: list[dict[str, Any]] = [
    {
        "id": "group/workbuddy",
        "label": "WorkBuddy",
        "tag": "深度思考",
        "supports_reasoning": True,
        "description": "均衡推理与工具链编排，支持实时思考过程",
    },
    {
        "id": "group/hy4",
        "label": "Hy4",
        "tag": "深度思考",
        "supports_reasoning": True,
        "description": "中文推理强化，支持实时思考过程",
    },
    {
        "id": "group/opus",
        "label": "Opus",
        "tag": "高精度",
        "supports_reasoning": False,
        "description": "复杂科研解读与多维结果分析",
    },
]


def list_curated_models(configured_model: str | None = None) -> list[dict[str, Any]]:
    """返回工作台模型清单的副本，避免调用方修改模块常量。

    当前部署通过 ``AGENT_LLM_MODEL`` 配置的模型即使不在内置三项里，也必须
    出现在清单中，否则前端无法选择、后端白名单又会把它静默回退。
    """
    items = [dict(item) for item in CURATED_MODELS]
    configured = str(configured_model or "").strip()
    if configured and all(item.get("id") != configured for item in items):
        items.append(
            {
                "id": configured,
                "label": configured,
                "tag": "部署配置",
                "supports_reasoning": True,
                "description": "当前部署通过 AGENT_LLM_MODEL 指定的默认模型",
            }
        )
    return items


def model_ids(configured_model: str | None = None) -> set[str]:
    """返回与 ``GET /agent/models`` 完全一致的可选模型 id 集合。"""
    return {str(item.get("id")) for item in list_curated_models(configured_model)}


def llm_settings() -> dict[str, Any]:
    return {
        "base_url": os.getenv("AGENT_LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
        "api_key": os.getenv("AGENT_LLM_API_KEY", DEFAULT_API_KEY),
        "model": os.getenv("AGENT_LLM_MODEL", DEFAULT_MODEL),
        "timeout": float(os.getenv("AGENT_LLM_TIMEOUT_SECONDS", "180")),
    }


def _resolve_settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """解析单次调用使用的配置快照。

    ``config`` 为 ``None`` 时沿用全局 :func:`llm_settings`（向后兼容）；
    显式传入快照时只使用快照本身，不再重新读取环境变量，避免「校验后
    配置漂移」导致请求发往未校验的地址或凭据。缺省字段回落到模块常量
    而非全局环境，保证快照语义独立。
    """
    if config is None:
        return llm_settings()
    resolved = dict(config)
    resolved.setdefault("base_url", DEFAULT_BASE_URL)
    resolved.setdefault("api_key", DEFAULT_API_KEY)
    resolved.setdefault("model", DEFAULT_MODEL)
    resolved.setdefault("timeout", 180.0)
    resolved["base_url"] = str(resolved["base_url"]).rstrip("/")
    resolved["timeout"] = float(resolved["timeout"])
    return resolved


def _normalize_pin_host(host: Any) -> str:
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    text = str(host or "").strip().lower()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if ":" not in text:
        text = text.rstrip(".")
    return text


def _pin_violation(message: str) -> Exception:
    import httpcore

    return httpcore.ConnectError(message)


class _PinnedNetworkBackend:
    """httpcore 网络后端包装：只拨号校验阶段固定的 IP，连接时不再解析 DNS。

    httpcore 仍以原主机名计算 ``Host`` 头与 TLS SNI（``server_hostname``），
    本后端仅替换 ``connect_tcp`` 的拨号目标，从而消除校验后 DNS
    TOCTOU / rebinding 绕过白名单的窗口。
    """

    def __init__(
        self,
        inner: Any,
        *,
        expected_host: str,
        addresses: Sequence[str],
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._inner = inner
        self._expected_host = _normalize_pin_host(expected_host)
        self._addresses = tuple(
            str(item).strip() for item in addresses if str(item).strip()
        )
        self._clock = clock or time.monotonic
        if not self._expected_host:
            raise ValueError("pinned host 不能为空")
        if not self._addresses:
            raise ValueError("pinned_addresses 不能为空")

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any | None = None,
    ) -> Any:
        if _normalize_pin_host(host) != self._expected_host:
            raise _pin_violation(f"拒绝连接未校验主机: {host}")
        clock = self._clock
        deadline = None if timeout is None else clock() + max(0.0, float(timeout))
        last_exc: Exception | None = None
        budget_exhausted = deadline is not None and deadline - clock() <= 0
        for address in self._addresses:
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - clock()
                if remaining <= 0:
                    budget_exhausted = True
                    break
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=remaining,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:  # 一个固定地址失败时仅尝试其余已校验地址
                last_exc = exc
                if deadline is not None and deadline - clock() <= 0:
                    budget_exhausted = True
                    break
        import httpcore

        if last_exc is not None and not budget_exhausted:
            raise last_exc
        error = httpcore.ConnectTimeout("固定地址连接总超时预算已耗尽")
        if last_exc is not None:
            raise error from last_exc
        raise error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any | None = None,
    ) -> Any:
        raise _pin_violation("内网推理适配器禁用 Unix 域套接字连接")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _build_pinned_ssl_context() -> ssl.SSLContext:
    """构造固定 IP 传输层的 TLS 校验上下文。

    固定 IP 路径必须禁用环境代理（``trust_env=False``），但 httpx 在
    ``trust_env=False`` 时不再读取 ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``，
    会丢弃部署方注入的私有 CA 信任。这里在保留默认根证书（与 httpx 默认
    使用的 certifi 一致）的基础上，显式合并环境变量指向的私有 CA，供
    固定 IP 的 HTTPS 连接继续做证书链与主机名（SNI）校验。
    """
    context = ssl.create_default_context(cafile=certifi.where())
    cert_file = os.environ.get("SSL_CERT_FILE")
    cert_dir = os.environ.get("SSL_CERT_DIR")
    if cert_file:
        context.load_verify_locations(cafile=cert_file)
    if cert_dir:
        context.load_verify_locations(capath=cert_dir)
    return context


def _build_pinned_transport(cfg: Mapping[str, Any], pinned_addresses: Sequence[str]) -> Any:
    """构造固定 IP 传输层：禁用环境代理，并把拨号目标固定为已校验地址。"""
    transport = httpx.AsyncHTTPTransport(
        verify=_build_pinned_ssl_context(), trust_env=False
    )
    pool = getattr(transport, "_pool", None)
    base_backend = getattr(pool, "_network_backend", None)
    if pool is None or base_backend is None:  # pragma: no cover - httpx 版本兼容防线
        raise RuntimeError("无法初始化固定 IP 传输层")
    expected_host = httpx.URL(str(cfg["base_url"])).host
    pool._network_backend = _PinnedNetworkBackend(
        base_backend,
        expected_host=str(expected_host or ""),
        addresses=pinned_addresses,
    )
    return transport


def _resolve_pinned_addresses(
    config: Mapping[str, Any] | None,
    pinned_addresses: Sequence[str] | None,
) -> tuple[str, ...] | None:
    if pinned_addresses is not None:
        raw: Any = pinned_addresses
    elif config is not None:
        raw = config.get("pinned_addresses")
    else:
        return None
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)):
        raise ValueError("pinned_addresses 必须为地址序列")
    addresses = tuple(str(item).strip() for item in raw if str(item).strip())
    if not addresses:
        raise ValueError("pinned_addresses 不能为空")
    return addresses


def _client_kwargs(
    cfg: Mapping[str, Any],
    transport: Any | None,
    *,
    trust_env: bool | None = None,
    pinned_addresses: Sequence[str] | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"timeout": cfg["timeout"]}
    if trust_env is not None:
        kwargs["trust_env"] = bool(trust_env)
    elif pinned_addresses is not None:
        # 固定 IP 传输路径绝不依赖环境代理。
        kwargs["trust_env"] = False
    if transport is not None:
        kwargs["transport"] = transport
    elif pinned_addresses is not None:
        kwargs["transport"] = _build_pinned_transport(cfg, pinned_addresses)
    elif trust_env is False:
        # 显式关闭环境代理时同样不能丢掉私有 CA 信任。
        kwargs["verify"] = _build_pinned_ssl_context()
    return kwargs


def _normalize_content_parts(value: Any) -> str:
    """少数网关把 content 返回成分段数组，拼成字符串。"""
    if isinstance(value, list):
        return "".join(
            str(part.get("text") or "")
            for part in value
            if isinstance(part, dict)
        )
    if value is None:
        return ""
    return str(value)


async def chat(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    config: Mapping[str, Any] | None = None,
    transport: Any | None = None,
    trust_env: bool | None = None,
    pinned_addresses: Sequence[str] | None = None,
) -> str:
    """调用对话补全，返回助手文本。瞬时故障按退避重试，最终失败仍抛异常。

    ``config`` 可传入调用方已校验过的配置快照（缺省读取全局配置）；
    ``transport`` 可注入可捕获的传输层（缺省使用 httpx 默认传输）；
    ``trust_env`` 缺省沿用 httpx 默认（读取环境代理），内网适配器显式传
    ``False`` 禁用环境代理；``pinned_addresses`` 非空时连接阶段固定拨号
    这些已校验 IP，不重新解析主机名（缺省保持原行为）。
    """
    cfg = _resolve_settings(config)
    pinned = _resolve_pinned_addresses(config, pinned_addresses)
    payload = {
        "model": model or cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    retries = _max_retries()
    for attempt in range(retries + 1):
        try:
            async with httpx.AsyncClient(
                **_client_kwargs(
                    cfg, transport, trust_env=trust_env, pinned_addresses=pinned
                )
            ) as client:
                resp = await client.post(
                    f"{cfg['base_url']}/chat/completions", json=payload, headers=headers
                )
                resp.raise_for_status()
                data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                # 空 choices 可能是网关过载时的畸形返回，视情况重试。
                err = RuntimeError(f"LLM 返回空 choices: {str(data)[:300]}")
                if attempt < retries and _is_transient_text(str(data)):
                    logger.warning("LLM 空 choices（瞬时），重试 %s/%s", attempt + 1, retries)
                    await asyncio.sleep(_backoff_delay(attempt))
                    continue
                raise err
            message = choices[0].get("message") or {}
            return _normalize_content_parts(message.get("content"))
        except (httpx.TransportError, asyncio.TimeoutError) as exc:
            if attempt >= retries:
                raise
            logger.warning("LLM 调用失败（%s），重试 %s/%s", type(exc).__name__, attempt + 1, retries)
            await asyncio.sleep(_backoff_delay(attempt))
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            if attempt >= retries or not _is_retryable_status(code):
                raise
            logger.warning("LLM HTTP %s，重试 %s/%s", code, attempt + 1, retries)
            await asyncio.sleep(_backoff_delay(attempt))
    raise RuntimeError("LLM chat 重试循环异常退出")  # pragma: no cover


async def chat_stream(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.3,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    config: Mapping[str, Any] | None = None,
    transport: Any | None = None,
    trust_env: bool | None = None,
    pinned_addresses: Sequence[str] | None = None,
):
    """流式对话：按 SSE 逐段 yield 文本增量（异步生成器）。失败时直接抛异常。"""
    cfg = _resolve_settings(config)
    pinned = _resolve_pinned_addresses(config, pinned_addresses)
    payload = {
        "model": model or cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(
        **_client_kwargs(cfg, transport, trust_env=trust_env, pinned_addresses=pinned)
    ) as client:
        async with client.stream(
            "POST", f"{cfg['base_url']}/chat/completions", json=payload, headers=headers
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if not chunk or chunk == "[DONE]":
                    if chunk == "[DONE]":
                        break
                    continue
                try:
                    obj = json.loads(chunk)
                except (ValueError, TypeError):
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text = _normalize_content_parts(delta.get("content"))
                if text:
                    yield text


class _ThinkTagSplitter:
    """把混在正文里的 ``思考...`` 标签拆成 reasoning / content 两路。

    SSE 分块可能把 ``"<thi"`` / ``"nk>"`` 切到两个 delta 里，所以遇到
    "可能是标签前缀" 的尾巴要先扣住，等下一个分块再判。
    """

    # 用相邻字符串拼接书写，避免源码里出现完整的 XML 风格标签。
    _OPEN_TAGS = ("<" "think>", "<" "thinking>")
    _CLOSE_TAGS = ("</" "think>", "</" "thinking>")

    def __init__(self) -> None:
        self._buffer = ""
        self._in_reasoning = False

    @staticmethod
    def _partial_suffix(text: str, tag: str) -> int:
        lowered = text.lower()
        tag_lower = tag.lower()
        for length in range(min(len(lowered), len(tag_lower) - 1), 0, -1):
            if tag_lower.startswith(lowered[-length:]):
                return length
        return 0

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        if not chunk:
            return []
        self._buffer += chunk
        events: list[tuple[str, str]] = []
        while self._buffer:
            lowered = self._buffer.lower()
            tags = self._CLOSE_TAGS if self._in_reasoning else self._OPEN_TAGS
            found_index = -1
            found_tag = ""
            for tag in tags:
                index = lowered.find(tag.lower())
                if index != -1 and (found_index == -1 or index < found_index):
                    found_index = index
                    found_tag = tag
            if found_index != -1:
                if found_index:
                    events.append(
                        ("reasoning" if self._in_reasoning else "content",
                         self._buffer[:found_index])
                    )
                self._buffer = self._buffer[found_index + len(found_tag):]
                self._in_reasoning = not self._in_reasoning
                continue
            hold = 0
            for tag in tags:
                hold = max(hold, self._partial_suffix(self._buffer, tag))
            if hold:
                if len(self._buffer) > hold:
                    events.append(
                        ("reasoning" if self._in_reasoning else "content",
                         self._buffer[:-hold])
                    )
                    self._buffer = self._buffer[-hold:]
                # 余下全是「可能是标签前缀」的尾巴：等下一块，绝不能原地循环。
                break
            else:
                events.append(
                    ("reasoning" if self._in_reasoning else "content", self._buffer)
                )
                self._buffer = ""
        return events

    def finish(self) -> list[tuple[str, str]]:
        if not self._buffer:
            return []
        kind = "reasoning" if self._in_reasoning else "content"
        text = self._buffer
        self._buffer = ""
        return [(kind, text)]


_STREAM_END = object()


async def _next_stream_line(
    iterator: Any,
    cancel_event: Any | None,
    timeout: float,
) -> Any:
    """等待下一行 SSE；同时监听取消事件，并给单次读取加硬超时。

    直接 ``async for`` 在网关完全不发数据时只能等 httpx 的 180s 读超时，
    期间 stop/cancel 无法唤醒协程。这里把「读下一行」与「取消事件」竞速，
    任何一方先完成都会立即返回。
    """
    next_task = asyncio.ensure_future(iterator.__anext__())
    tasks: set[asyncio.Future[Any]] = {next_task}
    cancel_task: asyncio.Future[Any] | None = None
    if cancel_event is not None:
        cancel_task = asyncio.ensure_future(cancel_event.wait())
        tasks.add(cancel_task)
    try:
        done, _pending = await asyncio.wait(
            tasks,
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise asyncio.TimeoutError("LLM 流式读取超时")
        if cancel_task is not None and cancel_task in done and cancel_task.result():
            next_task.cancel()
            try:
                await next_task
            except (asyncio.CancelledError, StopAsyncIteration):
                pass
            return _STREAM_END
        try:
            return next_task.result()
        except StopAsyncIteration:
            return _STREAM_END
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ToolCallingUnsupportedError(RuntimeError):
    """上游网关或模型不支持 OpenAI tools 参数时抛出，由调度层回退单次模式。"""


def _looks_like_tool_calling_unsupported(body: str) -> bool:
    """只有明确抱怨 tools/function 参数的 400/422 才当作「不支持工具调用」。

    上下文超长、鉴权失败、模型名不存在同样是 400/422；如果一律归类为
    「不支持 tools」，调度层会丢掉工具证据并错误回退成单次问答。
    """
    lowered = str(body or "").lower()
    mentions_tools = any(
        token in lowered for token in ("tool", "function", "tool_choice")
    )
    mentions_unsupported = any(
        token in lowered
        for token in (
            "unsupported",
            "not supported",
            "does not support",
            "doesn't support",
            "unknown",
            "unrecognized",
            "unexpected",
            "not allowed",
            "not permitted",
            "invalid",
        )
    )
    return mentions_tools and mentions_unsupported


def _finish_reason_error(reason: str) -> str | None:
    if reason == "length":
        return "模型输出因达到 max_tokens 上限被截断（finish_reason=length）"
    if reason == "content_filter":
        return "模型输出被上游内容安全策略拦截（finish_reason=content_filter）"
    return None


async def chat_stream_events(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    cancel_event: Any | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    transport: Any | None = None,
    trust_env: bool | None = None,
    pinned_addresses: Sequence[str] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """流式调用对话补全，把思考与正文拆成事件字典。

    事件形状：``{"type": "reasoning"|"content", "text": "..."}``。
    传入 ``cancel_event``（``asyncio.Event`` 兼容对象）时，一旦被 set 就尽快退出。

    流中断处理：上游无法从断点续传，所以「续跑」= 整轮重发请求。若中断发生
    在已流出事件之后，先发 ``{"type": "stream_reset"}`` 通知消费方回退本轮
    已累积的文本，再重跑，避免正文重复。
    """
    cfg = _resolve_settings(config)
    pinned = _resolve_pinned_addresses(config, pinned_addresses)
    payload: dict[str, Any] = {
        "model": model or cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    if tools:
        payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }

    def _cancelled() -> bool:
        return cancel_event is not None and bool(cancel_event.is_set())

    if _cancelled():
        return
    retries = _max_retries()
    attempt = 0
    while True:
        tool_calls_acc: dict[int, dict[str, Any]] = {}
        splitter = _ThinkTagSplitter()
        emitted = False
        try:
            async with httpx.AsyncClient(
                **_client_kwargs(
                    cfg, transport, trust_env=trust_env, pinned_addresses=pinned
                )
            ) as client:
                async with client.stream(
                    "POST", f"{cfg['base_url']}/chat/completions", json=payload, headers=headers
                ) as resp:
                    if tools and getattr(resp, "status_code", None) in (400, 422):
                        body = (await resp.aread()).decode("utf-8", errors="replace")
                        if _looks_like_tool_calling_unsupported(body):
                            raise ToolCallingUnsupportedError(
                                f"模型或网关不支持 tools 参数（HTTP {resp.status_code}）: {body[:300]}"
                            )
                        raise RuntimeError(
                            f"LLM 请求失败（HTTP {resp.status_code}）: {body[:300]}"
                        )
                    resp.raise_for_status()
                    iterator = resp.aiter_lines().__aiter__()
                    while True:
                        line = await _next_stream_line(
                            iterator,
                            cancel_event,
                            STREAM_READ_TIMEOUT_SECONDS,
                        )
                        if line is _STREAM_END:
                            break
                        if not line or not line.startswith("data:"):
                            continue
                        chunk = line[5:].strip()
                        if not chunk:
                            continue
                        if chunk == "[DONE]":
                            break
                        try:
                            obj = json.loads(chunk)
                        except (ValueError, TypeError):
                            continue
                        if isinstance(obj, dict) and obj.get("error"):
                            err = obj.get("error")
                            if isinstance(err, dict):
                                err_text = str(err.get("message") or err.get("code") or err)
                            else:
                                err_text = str(err)
                            if tools and _looks_like_tool_calling_unsupported(err_text):
                                raise ToolCallingUnsupportedError(
                                    f"模型或网关不支持 tools 参数: {err_text[:300]}"
                                )
                            if _is_transient_text(err_text):
                                raise _TransientStreamError(f"LLM 流式返回瞬时错误: {err_text[:300]}")
                            raise RuntimeError(f"LLM 流式返回错误: {err_text[:300]}")
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        finish_reason = str(choices[0].get("finish_reason") or "").strip()
                        if finish_reason:
                            reason_error = _finish_reason_error(finish_reason)
                            if reason_error:
                                # 先把已到达的正文吐给上层，再以异常终止本轮：Harness 会
                                # 保留已流出的文本并给出真实提示，而不是假装正常结束。
                                emitted = True
                                yield {"type": "finish", "reason": finish_reason, "error": reason_error}
                                raise RuntimeError(reason_error)
                        delta = choices[0].get("delta") or {}
                        for tc in delta.get("tool_calls") or []:
                            if not isinstance(tc, dict):
                                continue
                            idx = int(tc.get("index") or 0)
                            slot = tool_calls_acc.setdefault(
                                idx,
                                {
                                    "id": "",
                                    "type": str(tc.get("type") or "function"),
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc.get("id"):
                                slot["id"] = str(tc["id"])
                            if tc.get("type"):
                                slot["type"] = str(tc["type"])
                            fn = tc.get("function") or {}
                            if isinstance(fn, dict):
                                if fn.get("name"):
                                    slot["function"]["name"] += str(fn["name"])
                                if fn.get("arguments") is not None:
                                    slot["function"]["arguments"] += str(fn["arguments"])
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        reasoning_text = _normalize_content_parts(reasoning)
                        if reasoning_text:
                            emitted = True
                            yield {"type": "reasoning", "text": reasoning_text}
                        content = _normalize_content_parts(delta.get("content"))
                        if content:
                            for kind, text in splitter.feed(content):
                                if text:
                                    emitted = True
                                    yield {"type": kind, "text": text}
            if not _cancelled():
                for kind, text in splitter.finish():
                    if text:
                        emitted = True
                        yield {"type": kind, "text": text}
                if tool_calls_acc:
                    ordered = [tool_calls_acc[idx] for idx in sorted(tool_calls_acc)]
                    for pos, item in enumerate(ordered):
                        if not item.get("id"):
                            item["id"] = f"call_{pos}"
                    yield {"type": "tool_calls", "tool_calls": ordered}
        except (httpx.TransportError, asyncio.TimeoutError, _TransientStreamError) as exc:
            if attempt >= retries or _cancelled():
                raise
            attempt += 1
            if emitted:
                yield {"type": "stream_reset"}
            logger.warning(
                "LLM 流式调用中断（%s: %s），第 %s/%s 次重试",
                type(exc).__name__, str(exc)[:120], attempt, retries,
            )
            await asyncio.sleep(_backoff_delay(attempt - 1))
            continue
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            if attempt >= retries or _cancelled() or not _is_retryable_status(code):
                raise
            attempt += 1
            if emitted:
                yield {"type": "stream_reset"}
            logger.warning("LLM 流式 HTTP %s，第 %s/%s 次重试", code, attempt, retries)
            await asyncio.sleep(_backoff_delay(attempt - 1))
            continue
        break


_FENCE_RE = re.compile(r"```[a-zA-Z_0-9-]*\s*(.*?)```", re.S)


def extract_json(text: str) -> dict[str, Any] | None:
    """从模型输出里尽力抠出一个 JSON 对象。"""
    if not text:
        return None
    candidates: list[str] = []
    fenced = _FENCE_RE.findall(text)
    candidates.extend(block.strip() for block in fenced)
    candidates.append(text.strip())
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    logger.warning("无法从模型输出解析 JSON: %s", text[:400])
    return None
