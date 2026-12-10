# apps/api/app/common/redact.py
"""日志脱敏工具：URL 只保留 ``scheme://host[:port]/path``。

query string、fragment 与 userinfo（``user:pass@``）里常带签名、令牌或口令，
任何日志都不应记录它们；记录外部端点地址时统一走 :func:`redact_url`。
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

INVALID_URL = "<invalid-url>"


def redact_url(url: Any) -> str:
    """返回剥离 userinfo / query / fragment 后的 URL；无法解析时返回占位符。"""
    text = str(url or "").strip()
    if not text:
        return INVALID_URL
    try:
        parts = urlsplit(text)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return INVALID_URL
    if not parts.scheme or not host:
        return INVALID_URL
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"{parts.scheme}://{netloc}{parts.path}"


#: httpx / httpcore 在 INFO/DEBUG 级别会打印完整请求 URL（含 query：OIDC code、网关令牌等）。
HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")


def quiet_http_client_loggers() -> None:
    """把 httpx / httpcore logger 至少压到 WARNING；已显式设为更高级别的保持不变。

    ``app.logging.config.setup_logging`` 在 API（uvicorn）与 Celery worker 的启动路径上
    都不会被调用，只在那里降级等于没降级；因此会发起外部 HTTP 请求的模块在加载时
    （以及创建客户端时）调用本函数。``NOTSET`` 也按低于 WARNING 处理：它继承根 logger
    的级别，根若为 INFO/DEBUG 照样会泄露 URL。
    """
    for name in HTTP_CLIENT_LOGGERS:
        http_logger = logging.getLogger(name)
        if http_logger.level < logging.WARNING:
            http_logger.setLevel(logging.WARNING)
