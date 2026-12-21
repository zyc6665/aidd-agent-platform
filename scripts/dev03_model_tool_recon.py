#!/usr/bin/env python3
"""DEV03 模型端点与工具摸底：可复现、离线合规的只读回执脚本。
仅连接白名单内网地址；主机名连接前解析并校验全部地址（DNS/连接/读取受同一截止时间约束），连接固定到
已校验 IP，保留 Host 与 TLS 主机名校验，不跟随重定向。统一凭据上下文在回执构建、receipt_id 计算、
错误文本、stdout/落盘与 argparse 错误输出前完成脱敏并清洗控制字符；外部端点默认拒绝，仅在
--allow-external-pilot 时于 pilot_external[] 单列。仅 HTTP 200 且数据有效才标记 verified。
"""
from __future__ import annotations
import argparse, ast, contextlib, functools, hashlib, http.client, importlib, importlib.util, io, ipaddress
import json, math, os, re, socket, ssl, stat, sys, tempfile, threading, time, types, urllib.error, urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None  # type: ignore
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_BASE_URL, DEFAULT_MODEL_NAME, DEFAULT_TIMEOUT_SECONDS = "http://127.0.0.1:3425/v1", "group/workbuddy", 5.0
ENV_MODEL_BASE_URL, ENV_MODEL_NAME, ENV_MODEL_API_KEY, ENV_PLATFORM_TOKEN = "AGENT_LLM_BASE_URL", "AGENT_LLM_MODEL", "AGENT_LLM_API_KEY", "PLATFORM_API_TOKEN"
SOURCE_CATALOG_REL = Path("packages") / "tool-catalog" / "catalog.yaml"
BUNDLED_CATALOG_REL = Path("apps") / "api" / "app" / "data" / "tool_catalog.yaml"
SEEDING_MODULE_REL = Path("apps") / "api" / "app" / "services" / "platform_tool_seeding.py"
CATALOG_MODULE_REL = Path("apps") / "api" / "app" / "services" / "tool_catalog.py"
_MAX_BODY_BYTES, _RUNTIME_PAGE_SIZE, _RUNTIME_MAX_PAGES, _SHORT_SECRET_LEN = 1024 * 1024, 100, 50, 4
_LOOPBACK_HOSTS = {"localhost"}
_INTERNAL_SUFFIXES = (".local", ".internal", ".svc", ".cluster.local", ".svc.cluster.local")
_LOOPBACK_NETS = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
_PRIVATE_NETS = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"), ipaddress.ip_network("192.168.0.0/16"))
_ALLOWED_NETS = _LOOPBACK_NETS + _PRIVATE_NETS
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_USERINFO_RE = re.compile(r"//[^/@\s]+@")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&][^=&\s#]*(?:key|token|secret|pass|auth|cred|sig)[^=&\s#]*=)[^&\s#]*")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{3,}")
_CREDENTIAL_VALUE_RE = re.compile(r"(?i)\b(?:sk|pk|api|tok)[-_][A-Za-z0-9._-]{8,}\b")
_SENSITIVE_KEY_TOKENS = ("key", "token", "secret", "pass", "auth", "cred", "sig")
def utc_now_iso() -> str: return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
def _canonical_json(payload: Any) -> str: return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
def _receipt_id(prefix: str, payload: dict[str, Any]) -> str: return f"{prefix}-{hashlib.sha256(_canonical_json(payload).encode('utf-8')).hexdigest()[:16]}"
# 统一凭据上下文：原始值 + URL 编码/解码/部分编码变体 + 短值边界感知
def _secret_variants(raw: Any) -> list[str]:
    base = str(raw or "").strip()
    if not base: return []
    out: set[str] = {base}; decoded = base
    for _ in range(2):
        decoded = urllib.parse.unquote_plus(decoded); out.update((decoded, urllib.parse.unquote(decoded)))
    out.update((urllib.parse.quote(base, safe=""), urllib.parse.quote_plus(base, safe="")))
    for ch in set(base):
        if ch.isalnum() or ch in "-._~": continue
        enc = urllib.parse.quote(ch, safe=""); out.update((base.replace(ch, enc), base.replace(ch, enc.lower())))
    return [item for item in out if item.strip()]
def _collect_secrets(initial: list[Any] | tuple[Any, ...], *urls: str) -> list[str]:
    values = [item for item in initial if isinstance(item, str)]
    for raw_url in urls:
        try: parts = urllib.parse.urlsplit(str(raw_url or ""))
        except ValueError: continue
        values.extend([parts.username, parts.password])
        for pair in parts.query.split("&"):
            if "=" in pair:
                key, value = pair.split("=", 1)
                if any(token in urllib.parse.unquote_plus(key).lower() for token in _SENSITIVE_KEY_TOKENS): values.append(value)
    variants: set[str] = set()
    for value in values:
        if isinstance(value, str): variants.update(_secret_variants(value))
    return sorted((item for item in variants if item), key=len, reverse=True)
def _collect_env_secrets(initial: list[Any] | tuple[Any, ...] = (), *urls: str) -> list[str]:
    return _collect_secrets(list(initial) + [os.environ.get(ENV_MODEL_API_KEY, ""), os.environ.get(ENV_PLATFORM_TOKEN, "")], *urls)
def _partial_pattern(text: str) -> str:
    parts: list[str] = []
    for ch in text:
        pct = "".join(f"%{byte:02X}" for byte in ch.encode("utf-8"))
        alts = {re.escape(ch), re.escape(pct), re.escape(pct.lower())}
        if ch == " ": alts.add(r"\+")
        parts.append("(?:" + "|".join(sorted(alts)) + ")")
    return "".join(parts)
@functools.lru_cache(maxsize=64)
def _secret_patterns(secrets: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    patterns = []
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        body = _partial_pattern(secret)
        if len(secret) < _SHORT_SECRET_LEN: body = r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])"
        patterns.append(re.compile(body))
    return tuple(patterns)
def _redact_secrets(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    for pattern in _secret_patterns(tuple(secrets)): text = pattern.sub("***", text)
    return text
def _redact(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    text = _USERINFO_RE.sub("//***@", _redact_secrets(text, secrets))
    text = _QUERY_SECRET_RE.sub(r"\1***", text)
    return _CREDENTIAL_VALUE_RE.sub("***", _BEARER_RE.sub(lambda m: f"{m.group(1)} ***", text))
def _scrub(text: Any, secrets: list[str] | tuple[str, ...] = (), max_len: int | None = 300) -> str:
    value = _redact(_CONTROL_RE.sub(" ", str("" if text is None else text)), secrets)
    return value if max_len is None else value[:max_len]
def _scrub_obj(value: Any, secrets: list[str], max_len: int = 500) -> Any:
    if isinstance(value, dict): return {k: _scrub_obj(v, secrets, max_len) for k, v in value.items()}
    if isinstance(value, list): return [_scrub_obj(v, secrets, max_len) for v in value]
    return _scrub(value, secrets, max_len) if isinstance(value, str) else value
def _clean_field(value: Any, secrets: list[str], max_len: int = 200) -> str | None:
    if isinstance(value, str): return _scrub(value, secrets, max_len).strip() or None
    if isinstance(value, (int, float)) and not isinstance(value, bool): return _scrub(str(value), secrets, max_len)
    return None
def _finalize(prefix: str, record: dict[str, Any], secrets: list[str], exclude: tuple[str, ...] = ("receipt_id", "checked_at", "latency_ms")) -> dict[str, Any]:
    record = _scrub_obj(record, secrets)
    record["receipt_id"] = _receipt_id(prefix, {k: v for k, v in record.items() if k not in exclude})
    return record
# URL 校验、端点分类与地址白名单
def _parse_endpoint(url: str) -> tuple[urllib.parse.SplitResult, str, str, int | None] | None:
    raw, stripped = str(url or ""), str(url or "").strip()
    if not stripped or _CONTROL_RE.search(raw) or any(ch.isspace() for ch in stripped): return None
    try:
        parts = urllib.parse.urlsplit(stripped); port, host = parts.port, (parts.hostname or "").lower().rstrip(".")
    except ValueError: return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc or not host or (port is not None and not (1 <= port <= 65535)): return None
    return parts, scheme, host, port
def _format_netloc(host: str, port: int | None) -> str:
    host_text = f"[{host}]" if ":" in host else host
    return host_text if port is None else f"{host_text}:{port}"
def _connection_url(url: str) -> str:
    parsed = _parse_endpoint(url)
    if parsed is None: return ""
    parts, scheme, host, port = parsed
    return f"{scheme}://{_format_netloc(host, port)}{parts.path or ''}"
def sanitize_base_url(url: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    raw = str(url or "").strip()
    if not raw: return ""
    parsed = _parse_endpoint(raw)
    if parsed is None: return "<invalid>"
    parts, scheme, host, port = parsed
    return f"{scheme}://{_format_netloc(host, port)}{_scrub(parts.path or '', secrets, 500)}"
def _ip_class(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None: addr = addr.ipv4_mapped
    if any(addr in net for net in _LOOPBACK_NETS): return "loopback"
    if any(addr in net for net in _PRIVATE_NETS): return "private"
    return "external" if addr.is_global else "invalid"
def classify_endpoint(url: str) -> str:
    parsed = _parse_endpoint(url)
    if parsed is None: return "invalid"
    host = parsed[2]
    if host in _LOOPBACK_HOSTS: return "loopback"
    try: addr = ipaddress.ip_address(host)
    except ValueError: addr = None
    if addr is not None: return _ip_class(addr)
    if any(host == suffix.lstrip(".") or host.endswith(suffix) for suffix in _INTERNAL_SUFFIXES): return "intranet"
    return "intranet" if "." not in host else "external"
def is_probe_allowed(endpoint_class: str) -> bool: return endpoint_class in {"loopback", "private", "intranet"}
def _is_ip_allowed(ip_text: str) -> bool:
    try: addr = ipaddress.ip_address(str(ip_text).split("%", 1)[0])
    except ValueError: return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None: addr = addr.ipv4_mapped
    return any(addr in net for net in _ALLOWED_NETS)
class EndpointRejected(ValueError):
    """解析地址或连接目标不在允许的内网白名单内。"""
def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0: raise TimeoutError("请求超过总超时")
    return left
def _resolve_host(host: str, port: int, deadline: float | None = None) -> str:
    try:
        ipaddress.ip_address(host); candidates = [host]
    except ValueError:
        result: dict[str, Any] = {}
        def _lookup() -> None:
            try: result["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except BaseException as exc: result["exc"] = exc  # noqa: BLE001
        worker = threading.Thread(target=_lookup, daemon=True); worker.start()
        worker.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        if worker.is_alive(): raise TimeoutError("DNS 解析超时")
        if "exc" in result: raise EndpointRejected(f"DNS 解析失败: {type(result['exc']).__name__}") from result["exc"]
        candidates = []
        for info in result.get("infos") or []:
            ip_text = str(info[4][0]).split("%", 1)[0]
            if ip_text not in candidates: candidates.append(ip_text)
        if not candidates: raise EndpointRejected("端点没有可用解析地址")
    if any(not _is_ip_allowed(item) for item in candidates): raise EndpointRejected("端点解析地址不在允许的内网白名单内")
    return candidates[0]
def _validate_timeout(timeout: Any) -> float:
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout)) or float(timeout) <= 0): raise ValueError("timeout 必须是有限正数")
    return float(timeout)
class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, pinned_ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout); self._pinned_ip = pinned_ip
    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        with contextlib.suppress(OSError): self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, pinned_ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context()); self._pinned_ip = pinned_ip
    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        with contextlib.suppress(OSError): self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
def _open_connection(scheme: str, host: str, port: int, pinned_ip: str, timeout: float) -> http.client.HTTPConnection:
    return (_PinnedHTTPSConnection if scheme == "https" else _PinnedHTTPConnection)(host, port, pinned_ip, timeout)
def _http_get(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    deadline = time.monotonic() + _validate_timeout(timeout)
    parsed = _parse_endpoint(url)
    if parsed is None or parsed[0].username is not None or parsed[0].password is not None:
        raise EndpointRejected("请求 URL 非法或不允许携带 userinfo")
    parts, scheme, host, port = parsed
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    pinned_ip = _resolve_host(host, effective_port, deadline)
    target = parts.path or "/"
    if parts.query: target = f"{target}?{parts.query}"
    conn = _open_connection(scheme, host, effective_port, pinned_ip, _remaining(deadline))
    try:
        conn.connect()
        if conn.sock is not None: conn.sock.settimeout(_remaining(deadline))
        conn.request("GET", target, headers=headers)
        if conn.sock is not None: conn.sock.settimeout(_remaining(deadline))
        response = conn.getresponse(); body = bytearray()
        while len(body) < _MAX_BODY_BYTES:
            if conn.sock is not None: conn.sock.settimeout(_remaining(deadline))
            chunk = response.read(min(65536, _MAX_BODY_BYTES - len(body)))
            if not chunk: break
            body.extend(chunk)
        return int(response.status), bytes(body)
    finally:
        conn.close()
def _request_json(url: str, *, token: str | None, timeout: float) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if token: headers["Authorization"] = f"Bearer {token}"
    started = time.perf_counter()
    def _fail(code: str, reason: str, status: int | None = None) -> dict[str, Any]:
        return {"ok": False, "http_status": status, "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "reason_code": code, "reason": reason, "payload": None}
    try:
        status, body = _http_get(url, headers, timeout)
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(exc, (socket.timeout, TimeoutError)) or isinstance(reason, (socket.timeout, TimeoutError)):
            return _fail("timeout", f"请求超时（>{timeout}s）")
        if isinstance(exc, EndpointRejected): return _fail("endpoint_rejected", f"端点被拒绝: {exc}")
        if isinstance(exc, urllib.error.URLError): return _fail("connection_error", f"连接失败: {reason}")
        return _fail("connection_error", f"请求失败: {type(exc).__name__}: {exc}")
    if status != 200: return _fail("http_error", f"非 200 响应（HTTP {status}）", status)
    try: payload = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError): return _fail("invalid_response", "响应不是合法 JSON", status)
    return {"ok": True, "http_status": status, "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "reason_code": "ok", "reason": "", "payload": payload}
def _external_pilot(*, surface: str, base_url: str, endpoint_class: str, checked_at: str, secrets: list[str], **pilot_fields: Any) -> dict[str, Any]:
    pilot: dict[str, Any] = {"pilot": True, "surface": surface, "status": "pilot_only", "probe_performed": False,
                             "endpoint_class": endpoint_class, "base_url": base_url, "checked_at": checked_at,
                             "reason_code": "external_endpoint_pilot_only",
                             "reason": ("外部模型端点仅登记为独立试点条目，未发起请求，未混入内网回执" if surface == "model"
                                        else "外部平台端点仅登记为独立试点条目，未发起请求")}
    pilot.update(pilot_fields); return _scrub_obj(pilot, secrets)
def _probe_gate(raw_url: str, *, surface: str, allow_external_pilot: bool, checked_at: str, secrets: list[str],
                pilot_fields: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None, tuple[str, str, str] | None]:
    """端点分类与放行：返回 (endpoint_class, sanitized_url, pilot, rejection=(status, code, reason))。"""
    endpoint_class, sanitized_url = classify_endpoint(raw_url), sanitize_base_url(raw_url, secrets)
    prefix = "外部" if surface == "model" else "外部平台"
    if endpoint_class == "invalid":
        label = "模型端点" if surface == "model" else "平台地址"
        return endpoint_class, sanitized_url, None, ("blocked", "invalid_endpoint", f"{label}不是合法 http(s) URL，或地址/端口不在允许的内网范围")
    if is_probe_allowed(endpoint_class): return endpoint_class, sanitized_url, None, None
    if allow_external_pilot:
        pilot = _external_pilot(surface=surface, base_url=sanitized_url, endpoint_class=endpoint_class,
                                checked_at=checked_at, secrets=secrets, **pilot_fields)
        return endpoint_class, sanitized_url, pilot, ("rejected_external", "external_endpoint_pilot_listed", f"{prefix}端点已按 --allow-external-pilot 单列试点，不发起探测")
    return endpoint_class, sanitized_url, None, ("rejected_external", "external_endpoint_rejected", f"{prefix}端点默认拒绝探测（离线合规，不发起请求）")
# 模型回执
def _extract_model_ids(payload: Any) -> tuple[list[str] | None, str]:
    candidates: Any = payload if isinstance(payload, list) else None
    if isinstance(payload, dict):
        candidates = next((payload[k] for k in ("data", "models", "items") if isinstance(payload.get(k), list)), None)
    if candidates is None: return None, "missing_list"
    if not candidates: return [], "empty_list"
    ids: list[str] = []
    for item in candidates:
        value: Any = item if isinstance(item, str) else (item.get("id") if isinstance(item, dict) else None)
        if not isinstance(value, str) or not value.strip(): return None, "invalid_item"
        ids.append(value.strip())
    return ids, ""
def build_model_receipt(*, base_url: str | None, model: str | None, api_key: str | None, timeout: float, allow_external_pilot: bool = False,
                        secrets: list[str] | None = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    timeout = _validate_timeout(timeout)
    raw_url = str(base_url or ""); raw_url = raw_url if raw_url.strip() else ""
    model_raw = (model or "").strip() or None
    if secrets is None: secrets = _collect_secrets([api_key or ""], raw_url)
    model_display = _clean_field(model_raw, secrets, 200)
    key_present, auth_mode = bool(api_key), ("bearer_env" if api_key else "unauthenticated")
    checked_at, endpoint_class, sanitized_url = utc_now_iso(), "invalid", ""
    def _base(status: str, **extra: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "receipt_id": "", "checked_at": checked_at, "kind": "model", "status": status, "endpoint_class": endpoint_class,
            "base_url": sanitized_url, "model": model_display, "api_key_present": key_present, "auth_mode": auth_mode,
            "probe_performed": False, "http_status": None, "model_listed": None, "models_available": None,
            "latency_ms": None, "reason_code": None, "reason": None}
        record.update(extra); return _finalize("model", record, secrets)
    def _blocked(outcome: dict[str, Any] | None, **extra: Any) -> dict[str, Any]:
        if outcome is not None:
            extra = {**{k: outcome[k] for k in ("http_status", "latency_ms", "reason_code", "reason")}, "probe_performed": True, **extra}
        return _base("blocked", **extra)
    if not raw_url:
        return _blocked(None, base_url="", reason_code="not_configured", reason="未配置模型端点（AGENT_LLM_BASE_URL / --model-base-url）"), None
    endpoint_class, sanitized_url, pilot, rejection = _probe_gate(
        raw_url, surface="model", allow_external_pilot=allow_external_pilot, checked_at=checked_at, secrets=secrets,
        pilot_fields={"model": model_display, "api_key_present": key_present})
    if rejection is not None:
        status, code, reason = rejection
        return _base(status, base_url=None, model=None, reason_code=code, reason=reason), pilot
    conn_base = _connection_url(raw_url).rstrip("/")
    outcome = _request_json(conn_base if conn_base.endswith("/models") else f"{conn_base}/models", token=api_key, timeout=timeout)
    if not outcome["ok"]: return _blocked(outcome), None
    model_ids, issue = _extract_model_ids(outcome["payload"])
    if issue in {"missing_list", "invalid_item"} or model_ids is None:
        message = ("HTTP 200 但响应中未找到可解析的模型列表" if issue == "missing_list"
                   else "HTTP 200 但模型列表中存在缺少有效字符串 ID 的条目")
        return _blocked(outcome, reason_code="invalid_response", reason=message), None
    if issue == "empty_list": return _blocked(outcome, reason_code="empty_model_list", reason="HTTP 200 但模型列表为空"), None
    reason = ("内网模型端点 /models 探活成功（Bearer 鉴权）" if key_present
              else "内网模型端点 /models 探活成功（未认证探活：未设置 AGENT_LLM_API_KEY）")
    return _base("verified", probe_performed=True, http_status=outcome["http_status"],
                 model_listed=bool(model_raw) and model_raw in model_ids, models_available=len(model_ids),
                 latency_ms=outcome["latency_ms"], reason_code="ok", reason=reason), None
# 工具静态回执
def _scalar(value: str) -> Any:
    lowered, stripped = value.strip().lower(), value.strip()
    if lowered in ("true", "yes", "false", "no"): return lowered in ("true", "yes")
    if lowered in ("null", "~", ""): return None
    try: return int(stripped)
    except ValueError: return stripped[1:-1] if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ("'", '"') else stripped
def _fallback_parse_catalog(text: str) -> dict[str, Any]:
    payload: dict[str, Any] = {"tools": []}; current: dict[str, Any] | None = None; in_tools = False
    for raw_line in text.splitlines():
        line, stripped = raw_line.rstrip(), raw_line.strip()
        if not stripped or stripped.startswith("#"): continue
        if not line.startswith((" ", "\t")):
            if stripped.startswith("version:"): payload["version"] = _scalar(stripped.split(":", 1)[1])
            elif stripped.startswith("tools:"): in_tools = True
            continue
        if not in_tools: continue
        if stripped.startswith("- "): current, stripped = {}, stripped[2:].strip(); payload["tools"].append(current)
        if current is not None and ":" in stripped:
            key, value = stripped.split(":", 1); current[key.strip()] = _scalar(value)
    return payload
def parse_catalog_text(text: str) -> dict[str, Any]:
    payload = yaml.safe_load(text) if yaml is not None else _fallback_parse_catalog(text)
    if not isinstance(payload, dict): raise ValueError("catalog 根节点必须是映射")
    return payload
def normalize_catalog(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    errors: list[str] = []; raw_tools = payload.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools: return [], ["catalog.tools 必须是非空列表"]
    tools: list[dict[str, Any]] = []; seen: set[str] = set()
    for index, raw in enumerate(raw_tools):
        if not isinstance(raw, dict): errors.append(f"tools[{index}] 必须是映射"); continue
        slug = _scrub(raw.get("slug") or "", (), 200).strip(); name = _scrub(raw.get("name") or "", (), 200).strip(); timeout = raw.get("timeout_minutes")
        if not slug: errors.append(f"tools[{index}] 缺少 slug")
        if not name: errors.append(f"tools[{index}] 缺少 name")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0: errors.append(f"tools[{index}] timeout_minutes 必须是正整数，实际是 {timeout!r}")
        if slug and slug in seen: errors.append(f"重复 slug: {slug}")
        if slug: seen.add(slug)
        tools.append({"slug": slug, "name": name, "category": _scrub(raw.get("category") or "model", (), 100).strip(),
                      "gpu_required": bool(raw.get("gpu_required", True)), "timeout_minutes": timeout})
    return tools, errors
def _try_import_seeding(repo_root: Path) -> tuple[list[str], dict[str, int]]:
    api_root, added = (repo_root / "apps" / "api").resolve(), False
    try:
        if str(api_root) not in sys.path: sys.path.insert(0, str(api_root)); added = True
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            module = importlib.import_module("app.services.platform_tool_seeding")
        return ([str(i) for i in tuple(getattr(module, "REQUIRED_TOOL_SLUGS"))],
                {str(k): int(v) for k, v in dict(getattr(module, "TOOL_TIMEOUT_MINUTES")).items()})
    finally:
        if added:
            with contextlib.suppress(ValueError): sys.path.remove(str(api_root))
def _load_catalog_entries(repo_root: Path, catalog_path: Path) -> tuple[Any, ...]:
    """动态加载 tool_catalog.py（临时注册 sys.modules 修复 dataclass 解析），失败则解析 catalog 文本。"""
    module_path = repo_root / CATALOG_MODULE_REL
    if yaml is not None and module_path.is_file():
        spec = importlib.util.spec_from_file_location("_dev03_tool_catalog", module_path)
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec); sys.modules[spec.name] = module
            try:
                spec.loader.exec_module(module); return tuple(module.load_tool_catalog(catalog_path))
            except Exception: pass
            finally: sys.modules.pop(spec.name, None)
    try: tools, errors = normalize_catalog(parse_catalog_text(catalog_path.read_text(encoding="utf-8", errors="replace")))
    except OSError as exc: raise RuntimeError(f"无法读取源工具目录: {exc}") from exc
    if errors or not tools: raise RuntimeError("源工具目录不可用: " + "; ".join(errors or ["无工具"]))
    return tuple(types.SimpleNamespace(**item) for item in tools)
_STATIC_STUB_MODULES = ("sqlalchemy", "app", "app.common", "app.common.time", "app.config", "app.services", "app.services.tool_catalog")
def _exec_seeding_static(repo_root: Path, entries: tuple[Any, ...]) -> tuple[list[str], dict[str, int]]:
    """在无 SQLAlchemy 环境下真实执行 seeding 的投影表达式，而不是用 catalog 自比自。"""
    seeding_path = repo_root / SEEDING_MODULE_REL
    source = seeding_path.read_text(encoding="utf-8", errors="replace")
    try: tree = ast.parse(source)
    except SyntaxError as exc: raise RuntimeError(f"platform_tool_seeding.py 无法解析: {exc}") from exc
    assigned: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and node.value is not None: assigned[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None: assigned[node.target.id] = node.value
    if {"REQUIRED_TOOL_SLUGS", "TOOL_TIMEOUT_MINUTES", "_CATALOG"} - set(assigned):
        raise RuntimeError("platform_tool_seeding.py 未按 catalog_entries 投影 REQUIRED_TOOL_SLUGS/TOOL_TIMEOUT_MINUTES")
    if "catalog_entries" not in {n.id for n in ast.walk(assigned["_CATALOG"]) if isinstance(n, ast.Name)}:
        raise RuntimeError("platform_tool_seeding.py 的 _CATALOG 不是来自 catalog_entries()")
    for name in ("REQUIRED_TOOL_SLUGS", "TOOL_TIMEOUT_MINUTES"):
        if "_CATALOG" not in {n.id for n in ast.walk(assigned[name]) if isinstance(n, ast.Name)}:
            raise RuntimeError(f"platform_tool_seeding.py 的 {name} 未从 _CATALOG 投影")
    stub_name = "_dev03_seeding_static_probe"; saved = {name: sys.modules.get(name) for name in (*_STATIC_STUB_MODULES, stub_name)}
    def _stub(name: str) -> types.ModuleType:
        module = types.ModuleType(name)
        if name in ("app", "app.common", "app.services"): module.__path__ = []  # type: ignore[attr-defined]
        return module
    try:
        stubs = {name: _stub(name) for name in _STATIC_STUB_MODULES}; sys.modules.update(stubs)
        stubs["app"].common, stubs["app"].services = stubs["app.common"], stubs["app.services"]  # type: ignore[attr-defined]
        stubs["app.common"].time = stubs["app.common.time"]  # type: ignore[attr-defined]
        stubs["app.common.time"].utcnow = lambda: datetime.now(timezone.utc).replace(tzinfo=None)  # type: ignore[attr-defined]
        stubs["app.config"].settings = types.SimpleNamespace(AIDD_SYSTEM_USER_ID=None)  # type: ignore[attr-defined]
        stubs["app.services.tool_catalog"].catalog_entries = lambda: entries  # type: ignore[attr-defined]
        probe = types.ModuleType(stub_name); probe.__file__ = str(seeding_path); sys.modules[stub_name] = probe
        exec(compile(source, str(seeding_path), "exec"), probe.__dict__)
        return ([str(i) for i in tuple(probe.REQUIRED_TOOL_SLUGS)],
                {str(k): int(v) for k, v in dict(probe.TOOL_TIMEOUT_MINUTES).items()})
    finally:
        for name, previous in saved.items():
            if previous is None: sys.modules.pop(name, None)
            else: sys.modules[name] = previous
def _static_seeding_constants(repo_root: Path) -> tuple[list[str], dict[str, int]]:
    return _exec_seeding_static(repo_root, _load_catalog_entries(repo_root, repo_root / SOURCE_CATALOG_REL))
def load_seeding_constants(repo_root: Path, secrets: list[str] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"available": False, "source": None, "required_slugs": [], "timeout_minutes": {}, "error": None}
    if secrets is None: secrets = _collect_env_secrets()
    if not (repo_root / SEEDING_MODULE_REL).is_file():
        result["error"] = f"缺少 {SEEDING_MODULE_REL.as_posix()}"; return result
    try:
        required, timeouts = _try_import_seeding(repo_root)
        result.update(available=True, source="import", required_slugs=required, timeout_minutes=timeouts); return result
    except Exception as exc: import_error = _scrub(f"{type(exc).__name__}: {exc}", secrets)
    try:
        required, timeouts = _static_seeding_constants(repo_root)
        result.update(available=True, source="catalog_static", required_slugs=required, timeout_minutes=timeouts); return result
    except Exception as exc:
        result["error"] = f"import: {import_error}; static: {_scrub(f'{type(exc).__name__}: {exc}', secrets)}"; return result
def build_tool_catalog_receipt(*, repo_root: Path | None = None, seeding: dict[str, Any] | None = None,
                               secrets: list[str] | None = None) -> dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    if secrets is None: secrets = _collect_env_secrets()
    errors: list[str] = []
    source_bytes = (root / SOURCE_CATALOG_REL).read_bytes() if (root / SOURCE_CATALOG_REL).is_file() else None
    bundled_bytes = (root / BUNDLED_CATALOG_REL).read_bytes() if (root / BUNDLED_CATALOG_REL).is_file() else None
    for label, rel, data in (("源目录", SOURCE_CATALOG_REL, source_bytes), ("后端副本", BUNDLED_CATALOG_REL, bundled_bytes)):
        if data is None: errors.append(f"缺少{label} {rel.as_posix()}")
    source_sha = hashlib.sha256(source_bytes).hexdigest() if source_bytes is not None else None
    bundled_sha = hashlib.sha256(bundled_bytes).hexdigest() if bundled_bytes is not None else None
    bytes_equal = source_bytes is not None and bundled_bytes is not None and source_bytes == bundled_bytes
    def _parse(label: str, data: bytes | None) -> tuple[Any, list[dict[str, Any]]]:
        if data is None: return None, []
        try:
            payload = parse_catalog_text(data.decode("utf-8", errors="replace")); tools, item_errors = normalize_catalog(payload)
            errors.extend(f"{label}: {item}" for item in item_errors); return payload.get("version"), tools
        except Exception as exc: errors.append(f"{label}解析失败: {type(exc).__name__}: {exc}"); return None, []
    source_version, source_tools = _parse("源目录", source_bytes); bundled_version, bundled_tools = _parse("后端副本", bundled_bytes)
    semantic_equal = source_bytes is not None and bundled_bytes is not None and source_version == bundled_version and source_tools == bundled_tools
    seeding_data = seeding if seeding is not None else load_seeding_constants(root, secrets)
    available = bool(seeding_data.get("available")); required_slugs = [str(i) for i in seeding_data.get("required_slugs") or []]
    seeding_timeouts = {str(k): v for k, v in (seeding_data.get("timeout_minutes") or {}).items()}
    catalog_slugs = [i["slug"] for i in source_tools if i.get("slug")]; catalog_timeouts = {i["slug"]: i["timeout_minutes"] for i in source_tools if i.get("slug")}
    slugs_match, timeouts_match = available and catalog_slugs == required_slugs, available and catalog_timeouts == seeding_timeouts
    missing_in_catalog, extra_in_catalog = sorted(set(required_slugs) - set(catalog_slugs)), sorted(set(catalog_slugs) - set(required_slugs))
    timeout_mismatches = [{"slug": slug, "catalog": catalog_timeouts.get(slug), "seeding": seeding_timeouts.get(slug)}
                          for slug in sorted(set(catalog_timeouts) | set(seeding_timeouts)) if catalog_timeouts.get(slug) != seeding_timeouts.get(slug)]
    if source_bytes is not None and not source_tools and not any("tools" in i for i in errors): errors.append("源目录没有可用工具条目")
    if not available: errors.append("无法读取 platform_tool_seeding 常量: " + str(seeding_data.get("error") or "unknown"))
    else:
        if not slugs_match: errors.append("catalog 工具 slug 清单/顺序与 REQUIRED_TOOL_SLUGS 不一致")
        if not timeouts_match: errors.append("catalog 时限与 TOOL_TIMEOUT_MINUTES 不一致")
        missing_runtime = sorted(set(required_slugs) - {i["slug"] for i in bundled_tools})
        if missing_runtime: errors.append("后端副本缺少必需工具: " + ", ".join(missing_runtime))
    if not bytes_equal: errors.append("两处 catalog 内容不一致（parity=false）")
    receipt: dict[str, Any] = {
        "receipt_id": "", "checked_at": utc_now_iso(), "kind": "tool_catalog", "status": "verified_static" if not errors else "blocked",
        "source_path": SOURCE_CATALOG_REL.as_posix(), "bundled_path": BUNDLED_CATALOG_REL.as_posix(),
        "source_sha256": source_sha, "bundled_sha256": bundled_sha, "parity": bool(bytes_equal), "bytes_equal": bytes_equal,
        "semantic_equal": semantic_equal, "version": source_version, "tool_count": len(source_tools), "tools": source_tools, "reasons": errors,
        "seeding": {"available": available, "source": seeding_data.get("source"), "required_slug_count": len(required_slugs),
                    "slugs_match": slugs_match, "timeouts_match": timeouts_match, "missing_in_catalog": missing_in_catalog,
                    "extra_in_catalog": extra_in_catalog, "timeout_mismatches": timeout_mismatches, "error": seeding_data.get("error")}}
    return _finalize("catalog", receipt, secrets, exclude=("receipt_id", "checked_at"))
# 工具运行时回执
def _int_meta(value: Any, minimum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum: return None
    return value
_PAGINATION_FIELDS = ("items", "total", "page", "page_size", "total_pages")
def _extract_tools_page(payload: Any) -> tuple[list[Any], int, int, int, int] | str:
    """严格要求平台公开分页契约：items/total/page/page_size/total_pages 齐全、类型合法且 total_pages 与 total/page_size 一致；失败返回原因码。"""
    if isinstance(payload, list): return "pagination_metadata_missing"
    if not isinstance(payload, dict): return "invalid_response"
    container: Any = payload["data"] if "data" in payload else payload
    if isinstance(container, list): return "pagination_metadata_missing"
    if not isinstance(container, dict): return "pagination_metadata_missing" if container is None else "invalid_response"
    if any(key not in container for key in _PAGINATION_FIELDS): return "pagination_metadata_missing"
    items = container["items"]
    if not isinstance(items, list): return "invalid_response"
    total, page_size = _int_meta(container.get("total"), 0), _int_meta(container.get("page_size"), 1)
    page_num, total_pages = _int_meta(container.get("page"), 1), _int_meta(container.get("total_pages"), 0)
    if total is None or page_size is None or page_num is None or total_pages is None: return "invalid_response"
    expected_pages = math.ceil(total / page_size) if total else 0
    if total_pages != expected_pages or (total and page_num > total_pages): return "pagination_mismatch"
    return items, total, page_size, page_num, total_pages
def _normalize_runtime_tool(item: Any, secrets: list[str]) -> dict[str, Any] | None:
    if not isinstance(item, dict): return None
    slug_raw, name_raw, status_raw = item.get("slug"), item.get("name"), item.get("status")
    if not isinstance(slug_raw, str) or not slug_raw.strip(): return None
    if (name_raw is not None and not isinstance(name_raw, str)) or (status_raw is not None and not isinstance(status_raw, str)): return None
    cv = item.get("current_version")
    cv_id = cv.get("id") if isinstance(cv, dict) else None; cv_ver = cv.get("version") if isinstance(cv, dict) else None
    is_active = cv.get("is_active") if isinstance(cv, dict) else None; deprecated = cv.get("deprecated") if isinstance(cv, dict) else None
    cv_id_ok = isinstance(cv_id, str) and bool(cv_id.strip()); cv_ver_ok = isinstance(cv_ver, str) and bool(cv_ver.strip())
    top_present = "current_version_id" in item and item.get("current_version_id") is not None; top_id = item.get("current_version_id")
    top_ok = (not top_present) or (isinstance(top_id, str) and bool(top_id.strip()) and cv_id_ok and top_id.strip() == cv_id.strip())
    verified = (isinstance(status_raw, str) and status_raw.strip() == "published" and isinstance(cv, dict)
                and cv_id_ok and cv_ver_ok and is_active is True and deprecated is False and top_ok)
    slug = _clean_field(slug_raw, secrets, 200)
    if not slug: return None
    version_id = cv_id if cv_id_ok else (top_id if isinstance(top_id, str) and top_id.strip() else None)
    return {"slug": slug, "name": _clean_field(name_raw, secrets, 200) if isinstance(name_raw, str) else None,
            "status": _clean_field(status_raw, secrets, 50) if isinstance(status_raw, str) else None,
            "version": _clean_field(cv_ver, secrets, 100) if cv_ver_ok else None,
            "current_version_id": _clean_field(version_id, secrets, 100) if isinstance(version_id, str) and version_id.strip() else None,
            "is_active": is_active if isinstance(is_active, bool) else None, "deprecated": deprecated if isinstance(deprecated, bool) else None,
            "published_verified": verified}
def _is_verified_published(tool: dict[str, Any]) -> bool: return tool.get("published_verified") is True
def build_tool_runtime_receipt(*, platform_base_url: str | None, platform_token: str | None, timeout: float, catalog_slugs: list[str],
                               allow_external_pilot: bool = False, secrets: list[str] | None = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    timeout = _validate_timeout(timeout)
    raw_url = str(platform_base_url or ""); raw_url = raw_url if raw_url.strip() else ""
    if secrets is None: secrets = _collect_secrets([platform_token or ""], raw_url)
    token_present = bool(platform_token); checked_at, endpoint_class, sanitized_url = utc_now_iso(), "invalid", ""
    def _base(status: str, **extra: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "receipt_id": "", "checked_at": checked_at, "kind": "tool_runtime", "status": status, "endpoint_class": endpoint_class,
            "platform_base_url": sanitized_url or None, "platform_token_present": token_present, "probe_performed": False,
            "http_status": None, "latency_ms": None, "tool_count": None, "unique_tool_count": None, "published_tool_count": None,
            "duplicate_slugs": [], "tools": [], "pages_fetched": 0, "total_reported": None, "pagination_complete": None,
            "expected_catalog_tool_count": len(catalog_slugs), "missing_runtime_slugs": None, "extra_runtime_slugs": None,
            "runtime_matches_catalog_slugs": None, "reason_code": None, "reason": None}
        record.update(extra); return _finalize("runtime", record, secrets)
    def _blocked(**extra: Any) -> tuple[dict[str, Any], None]:
        extra.setdefault("probe_performed", True); return _base("blocked", **extra), None
    if not raw_url:
        return _base("blocked", platform_base_url=None, reason_code="platform_not_provided", reason="未提供平台地址（--platform-base-url），未执行运行时工具回执"), None
    endpoint_class, sanitized_url, pilot, rejection = _probe_gate(raw_url, surface="platform", allow_external_pilot=allow_external_pilot,
        checked_at=checked_at, secrets=secrets, pilot_fields={"platform_token_present": token_present})
    if rejection is not None:
        status, code, reason = rejection
        return _base(status, platform_base_url=None, reason_code=code, reason=reason), pilot
    conn_base = _connection_url(raw_url).rstrip("/")
    tools_url = conn_base if conn_base.endswith("/api/v1/tools") else f"{conn_base}/api/v1/tools"
    collected: list[Any] = []; pages_fetched, total_reported, latency_total, last_status, complete = 0, None, 0.0, None, False
    previous_signature, page, page_meta = None, 1, {}
    def _fail(code: str, reason: str, **extra: Any) -> tuple[dict[str, Any], None]:
        return _blocked(**page_meta, pagination_complete=False, reason_code=code, reason=reason, **extra)
    while page <= _RUNTIME_MAX_PAGES:
        outcome = _request_json(f"{tools_url}?page={page}&page_size={_RUNTIME_PAGE_SIZE}", token=platform_token, timeout=timeout)
        latency_total += float(outcome.get("latency_ms") or 0.0); last_status = outcome.get("http_status"); lat = round(latency_total, 2)
        page_meta = dict(http_status=outcome["http_status"], latency_ms=lat, pages_fetched=pages_fetched, total_reported=total_reported)
        if not outcome["ok"]:
            if page == 1: return _blocked(http_status=outcome["http_status"], latency_ms=lat, reason_code=outcome["reason_code"], reason=outcome["reason"])
            return _fail("incomplete_pagination", f"分页未取完：第 {page} 页请求失败（{outcome['reason_code']}）")
        payload = outcome["payload"]
        if isinstance(payload, dict) and "code" in payload and payload.get("code") not in (200, "200", None):
            return _fail("invalid_response", "HTTP 200 但响应业务码不是 200")
        extracted = _extract_tools_page(payload)
        if isinstance(extracted, str):
            reason = ("HTTP 200 但响应缺少完整分页元数据（需 items/total/page/page_size/total_pages）" if extracted == "pagination_metadata_missing"
                      else "HTTP 200 但响应不是合法分页对象，或分页元数据字段类型/取值非法")
            return _fail(extracted, reason)
        items_page, page_total, page_size, returned_page, total_pages = extracted
        if returned_page != page: return _fail("pagination_mismatch", f"返回页码 {returned_page} 与请求页码 {page} 不一致")
        if page_size != _RUNTIME_PAGE_SIZE: return _fail("pagination_mismatch", f"返回 page_size={page_size} 与请求 page_size={_RUNTIME_PAGE_SIZE} 不一致")
        if page == 1: total_reported = page_total
        elif page_total != total_reported: return _fail("pagination_unstable", f"total 在不同页不一致：{total_reported} vs {page_total}")
        expected_pages = math.ceil(total_reported / _RUNTIME_PAGE_SIZE) if total_reported else 0
        if total_pages != expected_pages:
            return _fail("pagination_mismatch", f"total_pages={total_pages} 与 total/page_size 推导 {expected_pages} 不一致")
        signature = _canonical_json(items_page)
        if page > 1 and signature == previous_signature:
            return _fail("incomplete_pagination", f"第 {page} 页与上一页内容完全相同（疑似忽略分页参数）")
        previous_signature = signature; pages_fetched = page; collected.extend(items_page)
        if expected_pages == 0:
            if items_page: return _fail("pagination_mismatch", "total=0 但返回了非空条目")
            complete = True; break
        expected_len = _RUNTIME_PAGE_SIZE if page < expected_pages else total_reported - (expected_pages - 1) * _RUNTIME_PAGE_SIZE
        if len(items_page) != expected_len:
            return _fail("pagination_mismatch", f"第 {page} 页条目数 {len(items_page)} 与预期 {expected_len} 不一致（total/page_size）")
        if page >= expected_pages: complete = True; break
        page += 1
    done_meta = dict(http_status=last_status, latency_ms=round(latency_total, 2), pages_fetched=pages_fetched,
                     total_reported=total_reported, pagination_complete=complete)
    if not complete:
        return _blocked(**done_meta, reason_code="incomplete_pagination", reason=f"分页未取完（已取 {len(collected)} / 报告总数 {total_reported!r}），不宣称完整对照")
    if total_reported is None or len(collected) != total_reported:
        return _blocked(**done_meta, pagination_complete=False, reason_code="pagination_mismatch", reason=f"累计条目数 {len(collected)} 与 total={total_reported} 不一致")
    if not collected:
        return _blocked(**done_meta, tool_count=0, unique_tool_count=0, published_tool_count=0, reason_code="empty_tool_list", reason="HTTP 200 但工具列表为空")
    tools: list[dict[str, Any]] = []
    for item in collected:
        entry = _normalize_runtime_tool(item, secrets)
        if entry is None:
            return _blocked(**done_meta, reason_code="invalid_response", reason="工具列表中存在无法解析的条目（需为含有效字符串 slug 的对象）")
        tools.append(entry)
    slugs = [str(entry["slug"]) for entry in tools]; duplicates = sorted({slug for slug in slugs if slugs.count(slug) > 1}); unique_count = len(set(slugs))
    if duplicates or unique_count != len(slugs):
        return _blocked(**done_meta, tool_count=len(tools), unique_tool_count=unique_count, duplicate_slugs=duplicates,
                        reason_code="duplicate_tool_slug", reason="分页结果存在重复/重叠工具 slug（不宣称完整对照）: " + ", ".join(duplicates[:10]))
    if unique_count != total_reported:
        return _blocked(**done_meta, tool_count=len(tools), unique_tool_count=unique_count, duplicate_slugs=[],
                        reason_code="pagination_mismatch", reason=f"唯一工具数 {unique_count} 与 total={total_reported} 不一致")
    tools.sort(key=lambda e: (str(e.get("slug") or ""), str(e.get("name") or "")))
    published_count = sum(1 for e in tools if _is_verified_published(e))
    if published_count == 0:
        return _blocked(**done_meta, tool_count=len(tools), unique_tool_count=unique_count, published_tool_count=0, tools=tools,
                        reason_code="no_published_tool", reason="未取得任何已发布且带有效当前版本的工具，不能标记 verified_runtime")
    runtime_slugs = {str(e["slug"]) for e in tools if e.get("slug")}; expected = {str(s) for s in catalog_slugs}
    return _base("verified_runtime", probe_performed=True, **done_meta, tool_count=len(tools), unique_tool_count=unique_count,
                 published_tool_count=published_count, tools=tools,
                 missing_runtime_slugs=sorted(expected - runtime_slugs) if expected else [], extra_runtime_slugs=sorted(runtime_slugs - expected) if expected else [],
                 runtime_matches_catalog_slugs=(expected == runtime_slugs if expected else None), reason_code="ok",
                 reason="平台 /api/v1/tools 探活成功（分页完整、无重复 slug），已提取工具版本与状态"), None
# 汇总与渲染
def build_report(*, model_base_url: str | None = None, model_name: str | None = None, timeout: float = DEFAULT_TIMEOUT_SECONDS,
                 platform_base_url: str | None = None, platform_token: str | None = None, allow_external_pilot: bool = False,
                 repo_root: Path | None = None, secrets: list[str] | None = None) -> dict[str, Any]:
    timeout = _validate_timeout(timeout); root = Path(repo_root) if repo_root is not None else REPO_ROOT
    env_base, env_model = os.environ.get(ENV_MODEL_BASE_URL), os.environ.get(ENV_MODEL_NAME)
    api_key, token = os.environ.get(ENV_MODEL_API_KEY) or None, platform_token or os.environ.get(ENV_PLATFORM_TOKEN) or None
    resolved_model_url = ((env_base if env_base is not None else DEFAULT_MODEL_BASE_URL) if model_base_url is None else model_base_url)
    resolved_model_name = ((env_model if env_model is not None else DEFAULT_MODEL_NAME) if model_name is None else model_name)
    if secrets is None:
        secrets = _collect_env_secrets([api_key or "", token or "", platform_token or ""], resolved_model_url or "", platform_base_url or "")
    model_receipt, model_pilot = build_model_receipt(base_url=resolved_model_url, model=resolved_model_name, api_key=api_key, timeout=timeout,
                                                     allow_external_pilot=allow_external_pilot, secrets=secrets)
    catalog_receipt = build_tool_catalog_receipt(repo_root=root, secrets=secrets)
    catalog_slugs = [t["slug"] for t in catalog_receipt.get("tools", []) if t.get("slug")]
    runtime_receipt, runtime_pilot = build_tool_runtime_receipt(platform_base_url=platform_base_url, platform_token=token, timeout=timeout,
                                                                catalog_slugs=catalog_slugs, allow_external_pilot=allow_external_pilot, secrets=secrets)
    pilots = [p for p in (model_pilot, runtime_pilot) if p is not None]
    report: dict[str, Any] = {"generated_at": utc_now_iso(), "workspace": root.resolve().as_posix(), "scheme_version": 1,
                              "model_receipt": model_receipt, "tool_catalog_receipt": catalog_receipt, "tool_runtime_receipt": runtime_receipt}
    if pilots: report["pilot_external"] = pilots
    report["summary"] = {
        "model_status": model_receipt["status"], "model_verified": model_receipt["status"] == "verified",
        "model_api_key_present": model_receipt["api_key_present"], "model_auth_mode": model_receipt["auth_mode"],
        "tool_catalog_status": catalog_receipt["status"], "tool_catalog_verified": catalog_receipt["status"] == "verified_static",
        "tool_catalog_parity": catalog_receipt["parity"], "tool_catalog_count": catalog_receipt["tool_count"],
        "tool_runtime_status": runtime_receipt["status"], "tool_runtime_verified": runtime_receipt["status"] == "verified_runtime",
        "external_rejected": any(i["status"] == "rejected_external" for i in (model_receipt, runtime_receipt)),
        "pilot_external_count": len(pilots)}
    return report
def render_markdown(report: dict[str, Any]) -> str:
    model, catalog = report["model_receipt"], report["tool_catalog_receipt"]
    runtime, summary = report["tool_runtime_receipt"], report["summary"]; seeding = catalog["seeding"]
    lines = [
        "# DEV03 模型端点与工具摸底回执摘要", "", f"- 生成时间（UTC）：`{report['generated_at']}`", f"- 工作区：`{report['workspace']}`",
        "", "## 模型回执", "", f"- 状态：`{model['status']}`（reason_code=`{model['reason_code']}`）",
        f"- 端点分类：`{model['endpoint_class']}`，地址：`{model['base_url']}`",
        f"- 目标模型：`{model['model']}`，API key 存在：`{model['api_key_present']}`，鉴权模式：`{model['auth_mode']}`",
        f"- HTTP 状态：`{model['http_status']}`，模型列表命中：`{model['model_listed']}`", f"- 回执 ID：`{model['receipt_id']}`",
        "", "## 工具目录静态回执", "", f"- 状态：`{catalog['status']}`，工具数：`{catalog['tool_count']}`，两处 parity：`{catalog['parity']}`",
        f"- 源摘要（sha256）：`{catalog['source_sha256']}`", f"- 副本摘要（sha256）：`{catalog['bundled_sha256']}`",
        f"- seeding 对照（来源 `{seeding['source']}`）：slug 一致=`{seeding['slugs_match']}`，时限一致=`{seeding['timeouts_match']}`",
        f"- 回执 ID：`{catalog['receipt_id']}`", "", "## 工具运行时回执", "",
        f"- 状态：`{runtime['status']}`（reason_code=`{runtime['reason_code']}`）",
        f"- 平台地址：`{runtime['platform_base_url']}`，token 存在：`{runtime['platform_token_present']}`",
        f"- 工具数：`{runtime['tool_count']}`，唯一工具数：`{runtime['unique_tool_count']}`，已发布工具数：`{runtime['published_tool_count']}`，HTTP 状态：`{runtime['http_status']}`",
        f"- 分页：`pages_fetched={runtime['pages_fetched']}`，`total_reported={runtime['total_reported']}`，`pagination_complete={runtime['pagination_complete']}`",
        f"- 回执 ID：`{runtime['receipt_id']}`", "", "## 汇总", "",
        f"- 模型已验证：`{summary['model_verified']}`；工具目录已验证：`{summary['tool_catalog_verified']}`；运行时工具已验证：`{summary['tool_runtime_verified']}`",
        f"- 外部端点被拒绝：`{summary['external_rejected']}`；独立试点条目：`{summary['pilot_external_count']}`"]
    if catalog.get("reasons"): lines.extend(["", "### 静态核验未通过项", ""] + [f"- {item}" for item in catalog["reasons"]])
    if report.get("pilot_external"):
        lines.extend(["", "## 外部试点（仅登记，未探测）", ""] + [
            f"- `{p['surface']}`：`{p['base_url']}` 状态 `{p['status']}`，probe_performed=`{p['probe_performed']}`" for p in report["pilot_external"]])
    return "\n".join(lines)
def build_parser(secrets: list[str] | None = None) -> argparse.ArgumentParser:
    class _Parser(argparse.ArgumentParser):
        def parse_known_args(self, args: Any = None, namespace: Any = None) -> Any:
            if not self.secrets:
                raw = list(sys.argv[1:] if args is None else args)
                values, urls = _argv_secrets(raw); self.secrets = _collect_env_secrets(values, *urls)
            return super().parse_known_args(args, namespace)
        def error(self, message: str) -> None:
            self.print_usage(sys.stderr); self.exit(2, f"{self.prog}: error: {_scrub(message, self.secrets, None)}\n")
    parser = _Parser(description="DEV03 模型端点与工具摸底（只读、离线合规、可复现）"); parser.secrets = list(secrets or [])
    parser.add_argument("--output", type=Path, default=None, help="将 JSON 回执写入该路径；已存在的普通文件会被原子覆盖，拒绝符号链接/非普通文件")
    parser.add_argument("--model-base-url", default=None, help="模型端点地址；默认读 AGENT_LLM_BASE_URL，再退回内网默认地址")
    parser.add_argument("--model-name", default=None, help="目标模型名；默认读 AGENT_LLM_MODEL，再退回平台默认模型")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help=f"单次请求超时秒数（有限正数，默认 {DEFAULT_TIMEOUT_SECONDS}）")
    parser.add_argument("--platform-base-url", default=None, help="平台内网地址（可选）；提供后请求 GET /api/v1/tools")
    parser.add_argument("--platform-token", default=None, help="平台访问 token（可选）；默认读 PLATFORM_API_TOKEN 环境变量")
    parser.add_argument("--allow-external-pilot", action="store_true", help="把外部端点登记为独立试点条目（仍不发起请求）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true", help="stdout 输出 JSON（默认）")
    group.add_argument("--markdown", action="store_true", help="stdout 输出 Markdown 摘要（--output 仍写 JSON）")
    return parser
def _write_output(path: Path, text: str) -> None:
    """同目录临时文件写入 + fsync 后 os.replace 原子覆盖；拒绝符号链接与非普通文件。"""
    target = Path(path)
    def _check() -> None:
        try: st = target.lstat()
        except FileNotFoundError: return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError("拒绝写入符号链接路径" if stat.S_ISLNK(st.st_mode) else "目标路径不是普通文件")
    _check(); target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with contextlib.suppress(OSError, AttributeError): os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1; handle.write(text); handle.flush(); os.fsync(handle.fileno())
        _check(); os.replace(tmp_name, target); tmp_name = ""
    finally:
        if fd != -1: os.close(fd)
        if tmp_name:
            with contextlib.suppress(OSError): os.unlink(tmp_name)
_SENSITIVE_ARG_FLAGS = ("--platform-token", "--model-base-url", "--platform-base-url")
def _record_option_value(value: str, values: list[str], urls: list[str]) -> None:
    if not value: return
    if "://" in value or _QUERY_SECRET_RE.search(value): urls.append(value); return
    if _CREDENTIAL_VALUE_RE.search(value) or _BEARER_RE.search(value): values.append(value); return
    if "=" in value:
        for pair in value.split("&"):
            key, sep, val = pair.partition("=")
            if sep and val and any(tok in urllib.parse.unquote_plus(key).lower() for tok in _SENSITIVE_KEY_TOKENS): values.append(val)
def _argv_secrets(argv: list[str]) -> tuple[list[str], list[str]]:
    values: list[str] = []; urls: list[str] = []; items, index = list(argv), 0
    while index < len(items):
        token = items[index]; flag, value = (token.split("=", 1) if token.startswith("-") and "=" in token else (token, None))
        if flag in _SENSITIVE_ARG_FLAGS:
            if value is None and index + 1 < len(items): value = items[index + 1]; index += 1
            if value: (urls if "://" in value else values).append(value)
        elif flag == "--timeout":
            candidate = value if value is not None else (items[index + 1] if index + 1 < len(items) else None)
            if value is None and candidate is not None: index += 1
            if candidate is not None:
                try: float(candidate)
                except ValueError: values.append(candidate)
        elif value is not None: _record_option_value(value, values, urls)
        else: _record_option_value(token, values, urls)
        index += 1
    return values, urls
def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    argv_values, urls = _argv_secrets(raw_argv); pre_secrets = _collect_env_secrets(argv_values, *urls)
    parser = build_parser(pre_secrets); args = parser.parse_args(raw_argv)
    try: _validate_timeout(args.timeout)
    except ValueError: parser.error("--timeout 必须是有限正数（拒绝 0/负数/nan/inf）")
    secrets = _collect_env_secrets([args.platform_token or ""], args.model_base_url or "", args.platform_base_url or "")
    secrets = sorted(set(secrets) | set(pre_secrets), key=len, reverse=True)
    try:
        report = build_report(model_base_url=args.model_base_url, model_name=args.model_name, timeout=args.timeout,
                              platform_base_url=args.platform_base_url, platform_token=args.platform_token,
                              allow_external_pilot=args.allow_external_pilot, secrets=secrets)
        report = _scrub_obj(report, secrets, 500)
        json_text = _redact_secrets(json.dumps(report, ensure_ascii=False, indent=2), secrets)
        if args.output is not None:
            try: _write_output(args.output, json_text + "\n")
            except OSError as exc: print(_scrub(f"写入回执失败: {exc}", secrets), file=sys.stderr); return 1
        print(_redact_secrets(render_markdown(report) if args.markdown else json_text, secrets))
        return 0
    except Exception as exc:
        print(_scrub(f"执行失败: {type(exc).__name__}: {exc}", secrets), file=sys.stderr); return 1
if __name__ == "__main__":
    sys.exit(main())
