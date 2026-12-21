"""DEV03 摸底脚本测试：本地 loopback HTTP 服务 + monkeypatch，不触公网与数据库。"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import json
import os
import socket
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "dev03_model_tool_recon.py"
SPEC = importlib.util.spec_from_file_location("dev03_model_tool_recon", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
recon = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recon)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENT_LLM_BASE_URL",
        "AGENT_LLM_MODEL",
        "AGENT_LLM_API_KEY",
        "PLATFORM_API_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


HandlerFn = Callable[[str, dict[str, str]], tuple[int, bytes | Any]]


@contextlib.contextmanager
def local_http_server(handler_fn: HandlerFn):
    """在 127.0.0.1 临时端口启动本地 HTTP 服务并记录所有请求。"""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            headers = {key: value for key, value in self.headers.items()}
            self.server.requests.append(  # type: ignore[attr-defined]
                {"path": self.path, "headers": headers}
            )
            status, payload = handler_fn(self.path, headers)
            if isinstance(payload, bytes):
                body = payload
            elif isinstance(payload, str):
                body = payload.encode("utf-8")
            else:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        yield server, f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _strip_volatile(report: dict[str, Any]) -> dict[str, Any]:
    cleaned = copy.deepcopy(report)
    cleaned.pop("generated_at", None)
    for key in ("model_receipt", "tool_catalog_receipt", "tool_runtime_receipt"):
        item = cleaned.get(key)
        if isinstance(item, dict):
            item.pop("checked_at", None)
            item.pop("latency_ms", None)
    return cleaned


def test_model_verified_on_intranet_models_endpoint() -> None:
    payload = {"data": [{"id": "model-a"}, {"id": "model-b"}]}
    with local_http_server(lambda path, headers: (200, payload)) as (srv, base):
        report = recon.build_report(
            model_base_url=f"{base}/v1",
            model_name="model-a",
            timeout=2,
            repo_root=REPO_ROOT,
        )
        receipt = report["model_receipt"]
        assert receipt["status"] == "verified"
        assert receipt["endpoint_class"] == "loopback"
        assert receipt["model_listed"] is True
        assert receipt["models_available"] == 2
        assert receipt["http_status"] == 200
        assert receipt["probe_performed"] is True
        assert receipt["api_key_present"] is False
        assert receipt["latency_ms"] is not None
        assert receipt["base_url"] == f"{base}/v1"
        assert srv.requests[0]["path"] == "/v1/models"
        assert "Authorization" not in srv.requests[0]["headers"]

        report_miss = recon.build_report(
            model_base_url=f"{base}/v1",
            model_name="not-there",
            timeout=2,
            repo_root=REPO_ROOT,
        )
        miss = report_miss["model_receipt"]
        assert miss["status"] == "verified"
        assert miss["model_listed"] is False
        assert report["summary"]["model_verified"] is True
        assert report["summary"]["model_status"] == "verified"


def test_model_blocked_on_non_2xx_and_bad_json() -> None:
    with local_http_server(lambda path, headers: (503, {"error": "down"})) as (
        _srv,
        base,
    ):
        report = recon.build_report(
            model_base_url=base, model_name="m", timeout=2, repo_root=REPO_ROOT
        )
        receipt = report["model_receipt"]
        assert receipt["status"] == "blocked"
        assert receipt["reason_code"] == "http_error"
        assert receipt["http_status"] == 503
        assert receipt["probe_performed"] is True
        assert receipt["model_listed"] is None
        assert report["summary"]["model_verified"] is False

    with local_http_server(lambda path, headers: (200, b"not-json")) as (
        _srv,
        base,
    ):
        report = recon.build_report(
            model_base_url=base, model_name="m", timeout=2, repo_root=REPO_ROOT
        )
        receipt = report["model_receipt"]
        assert receipt["status"] == "blocked"
        assert receipt["reason_code"] == "invalid_response"
        assert receipt["http_status"] == 200
        assert receipt["probe_performed"] is True


def test_model_blocked_on_connection_failure_and_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(recon, "_http_get", _boom)
    report = recon.build_report(
        model_base_url="http://127.0.0.1:9/v1",
        model_name="m",
        timeout=0.2,
        repo_root=REPO_ROOT,
    )
    receipt = report["model_receipt"]
    assert receipt["status"] == "blocked"
    assert receipt["reason_code"] == "connection_error"
    assert receipt["probe_performed"] is True
    assert receipt["http_status"] is None

    not_configured = recon.build_report(
        model_base_url="", model_name="m", timeout=0.2, repo_root=REPO_ROOT
    )["model_receipt"]
    assert not_configured["status"] == "blocked"
    assert not_configured["reason_code"] == "not_configured"
    assert not_configured["probe_performed"] is False

    invalid = recon.build_report(
        model_base_url="ftp://127.0.0.1/v1",
        model_name="m",
        timeout=0.2,
        repo_root=REPO_ROOT,
    )["model_receipt"]
    assert invalid["status"] == "blocked"
    assert invalid["reason_code"] == "invalid_endpoint"
    assert invalid["probe_performed"] is False


def test_external_endpoint_rejected_without_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []

    def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        raise AssertionError("外部端点不得发起请求")

    monkeypatch.setattr(recon, "_http_get", _fail_if_called)
    report = recon.build_report(
        model_base_url="https://models.example.invalid/v1",
        model_name="m",
        timeout=1,
        platform_base_url="https://platform.example.invalid",
        platform_token="tok-should-not-leak",
        repo_root=REPO_ROOT,
    )
    model = report["model_receipt"]
    runtime = report["tool_runtime_receipt"]
    assert model["status"] == "rejected_external"
    assert model["endpoint_class"] == "external"
    assert model["probe_performed"] is False
    assert model["reason_code"] == "external_endpoint_rejected"
    assert runtime["status"] == "rejected_external"
    assert runtime["probe_performed"] is False
    assert runtime["reason_code"] == "external_endpoint_rejected"
    assert runtime["platform_token_present"] is True
    assert "pilot_external" not in report
    assert report["summary"]["external_rejected"] is True
    assert report["summary"]["pilot_external_count"] == 0
    assert calls == []
    serialized = json.dumps(report, ensure_ascii=False)
    assert "tok-should-not-leak" not in serialized


def test_allow_external_pilot_is_isolated_and_never_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        recon,
        "_http_get",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("试点条目不得发起请求")
        ),
    )
    report = recon.build_report(
        model_base_url="https://models.example.invalid/v1",
        model_name="m",
        timeout=1,
        platform_base_url="https://platform.example.invalid",
        allow_external_pilot=True,
        repo_root=REPO_ROOT,
    )
    # 外部请求不进入内网回执，仍保持 rejected_external
    assert report["model_receipt"]["status"] == "rejected_external"
    assert report["model_receipt"]["probe_performed"] is False
    assert report["tool_runtime_receipt"]["status"] == "rejected_external"
    pilots = report["pilot_external"]
    assert len(pilots) == 2
    assert {item["surface"] for item in pilots} == {"model", "platform"}
    for item in pilots:
        assert item["pilot"] is True
        assert item["status"] == "pilot_only"
        assert item["probe_performed"] is False
        assert item["endpoint_class"] == "external"
    assert report["summary"]["pilot_external_count"] == 2
    assert report["summary"]["model_verified"] is False
    assert report["summary"]["tool_runtime_verified"] is False


def test_classify_endpoint_variants() -> None:
    assert recon.classify_endpoint("http://127.0.0.1:8000") == "loopback"
    assert recon.classify_endpoint("http://localhost:8000") == "loopback"
    assert recon.classify_endpoint("http://10.202.2.228:30900") == "private"
    assert recon.classify_endpoint("http://172.20.1.5:8000") == "private"
    assert recon.classify_endpoint("http://192.168.1.10:8000") == "private"
    assert recon.classify_endpoint("http://model-gw.svc.cluster.local") == "intranet"
    assert recon.classify_endpoint("http://gw.internal/v1") == "intranet"
    assert recon.classify_endpoint("https://models.example.invalid/v1") == "external"
    assert recon.classify_endpoint("not-a-url") == "invalid"


def test_api_key_used_in_header_but_never_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    secret = "sk-dev03-TEST-SECRET-9f3a"
    monkeypatch.setenv("AGENT_LLM_API_KEY", secret)

    def _handler(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        if headers.get("Authorization") == f"Bearer {secret}":
            return 200, {"data": [{"id": "env-model"}]}
        return 401, {"error": "unauthorized"}

    with local_http_server(_handler) as (srv, base):
        monkeypatch.setenv("AGENT_LLM_BASE_URL", f"{base}/v1")
        monkeypatch.setenv("AGENT_LLM_MODEL", "env-model")
        output = tmp_path / "receipt.json"
        rc = recon.main(["--output", str(output), "--timeout", "2"])
        assert rc == 0
        stdout = capsys.readouterr().out
        file_text = output.read_text(encoding="utf-8")
        assert secret not in stdout
        assert secret not in file_text
        parsed = json.loads(stdout)
        assert parsed["model_receipt"]["status"] == "verified"
        assert parsed["model_receipt"]["api_key_present"] is True
        assert parsed["model_receipt"]["model_listed"] is True
        assert parsed["model_receipt"]["base_url"] == f"{base}/v1"
        assert srv.requests[0]["headers"].get("Authorization") == f"Bearer {secret}"

        # URL 中的 userinfo / 查询参数也必须被脱敏且不发送
        report = recon.build_report(
            model_base_url=(
                f"http://user:{secret}@127.0.0.1:{srv.server_address[1]}"
                f"/v1?api_key={secret}"
            ),
            model_name="env-model",
            timeout=2,
            repo_root=REPO_ROOT,
        )
        serialized = json.dumps(report, ensure_ascii=False)
        assert secret not in serialized
        assert report["model_receipt"]["status"] == "verified"
        assert report["model_receipt"]["base_url"] == (
            f"http://127.0.0.1:{srv.server_address[1]}/v1"
        )
        assert srv.requests[-1]["path"] == "/v1/models"


def test_tool_catalog_static_verified() -> None:
    receipt = recon.build_tool_catalog_receipt(repo_root=REPO_ROOT)
    source_path = REPO_ROOT / "packages" / "tool-catalog" / "catalog.yaml"
    bundled_path = REPO_ROOT / "apps" / "api" / "app" / "data" / "tool_catalog.yaml"
    expected_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()

    assert receipt["status"] == "verified_static"
    assert receipt["parity"] is True
    assert receipt["bytes_equal"] is True
    assert receipt["semantic_equal"] is True
    assert receipt["source_sha256"] == expected_sha
    assert receipt["bundled_sha256"] == expected_sha
    assert len(receipt["source_sha256"]) == 64
    assert receipt["tool_count"] == len(receipt["tools"]) > 0
    assert receipt["reasons"] == []
    for tool in receipt["tools"]:
        assert set(tool) == {
            "slug",
            "name",
            "category",
            "gpu_required",
            "timeout_minutes",
        }
        assert tool["slug"] and tool["name"]
        assert isinstance(tool["gpu_required"], bool)
        assert isinstance(tool["timeout_minutes"], int)
    seeding = receipt["seeding"]
    assert seeding["available"] is True
    assert seeding["slugs_match"] is True
    assert seeding["timeouts_match"] is True
    assert seeding["missing_in_catalog"] == []
    assert seeding["extra_in_catalog"] == []
    assert seeding["timeout_mismatches"] == []
    assert bundled_path.is_file()
    assert receipt["receipt_id"].startswith("catalog-")


def test_tool_catalog_static_detects_parity_and_seeding_mismatch(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "packages" / "tool-catalog"
    bundled_dir = tmp_path / "apps" / "api" / "app" / "data"
    source_dir.mkdir(parents=True)
    bundled_dir.mkdir(parents=True)
    source_text = (
        "version: 1\n"
        "tools:\n"
        "- slug: a\n"
        "  name: Tool A\n"
        "  category: model\n"
        "  gpu_required: true\n"
        "  timeout_minutes: 10\n"
        "- slug: b\n"
        "  name: Tool B\n"
        "  category: model\n"
        "  gpu_required: false\n"
        "  timeout_minutes: 20\n"
    )
    source_dir.joinpath("catalog.yaml").write_text(source_text, encoding="utf-8")
    bundled_dir.joinpath("tool_catalog.yaml").write_text(
        source_text.replace("timeout_minutes: 20", "timeout_minutes: 25"),
        encoding="utf-8",
    )
    seeding = {
        "available": True,
        "source": "test",
        "required_slugs": ["a", "c"],
        "timeout_minutes": {"a": 99, "c": 20},
    }
    receipt = recon.build_tool_catalog_receipt(
        repo_root=tmp_path, seeding=seeding
    )
    assert receipt["status"] == "blocked"
    assert receipt["parity"] is False
    assert receipt["bytes_equal"] is False
    assert receipt["semantic_equal"] is False
    assert receipt["source_sha256"] != receipt["bundled_sha256"]
    assert receipt["seeding"]["slugs_match"] is False
    assert receipt["seeding"]["timeouts_match"] is False
    assert receipt["seeding"]["missing_in_catalog"] == ["c"]
    assert receipt["seeding"]["extra_in_catalog"] == ["b"]
    mismatch_slugs = {item["slug"] for item in receipt["seeding"]["timeout_mismatches"]}
    assert {"a", "b", "c"} <= mismatch_slugs
    assert receipt["reasons"]

    # 两处一致且与 seeding 一致时通过
    bundled_dir.joinpath("tool_catalog.yaml").write_text(source_text, encoding="utf-8")
    good_seeding = {
        "available": True,
        "source": "test",
        "required_slugs": ["a", "b"],
        "timeout_minutes": {"a": 10, "b": 20},
    }
    good = recon.build_tool_catalog_receipt(repo_root=tmp_path, seeding=good_seeding)
    assert good["status"] == "verified_static"
    assert good["parity"] is True
    assert good["reasons"] == []


def _catalog_tools() -> list[dict[str, Any]]:
    return recon.build_tool_catalog_receipt(repo_root=REPO_ROOT)["tools"]


def test_tool_runtime_verified_from_local_platform() -> None:
    tools = _catalog_tools()
    items = [
        {
            "slug": tool["slug"],
            "name": tool["name"],
            "status": "published",
            "current_version": {
                "id": f"version-{index}",
                "version": f"1.0.{index}",
                "is_active": True,
                "deprecated": False,
            },
        }
        for index, tool in enumerate(tools)
    ]
    token = "platform-token-SECRET-77"

    def _handler(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        assert path.startswith("/api/v1/tools")
        if headers.get("Authorization") != f"Bearer {token}":
            return 401, {"error": "unauthorized"}
        return 200, {
            "code": 200,
            "data": {
                "items": items,
                "total": len(items),
                "page": 1,
                "page_size": 100,
                "total_pages": 1,
            },
        }

    with local_http_server(_handler) as (srv, base):
        report = recon.build_report(
            model_base_url="",
            timeout=2,
            platform_base_url=base,
            platform_token=token,
            repo_root=REPO_ROOT,
        )
        runtime = report["tool_runtime_receipt"]
        assert runtime["status"] == "verified_runtime"
        assert runtime["probe_performed"] is True
        assert runtime["http_status"] == 200
        assert runtime["tool_count"] == len(tools)
        assert runtime["runtime_matches_catalog_slugs"] is True
        assert runtime["missing_runtime_slugs"] == []
        assert runtime["extra_runtime_slugs"] == []
        assert runtime["platform_token_present"] is True
        assert runtime["platform_base_url"] == base
        assert runtime["tools"][0]["slug"]
        sample = {entry["slug"]: entry for entry in runtime["tools"]}
        assert sample[tools[0]["slug"]]["version"] == "1.0.0"
        assert sample[tools[0]["slug"]]["status"] == "published"
        assert srv.requests[0]["path"].startswith("/api/v1/tools")
        serialized = json.dumps(report, ensure_ascii=False)
        assert token not in serialized
        # 静态回执独立保留
        assert report["tool_catalog_receipt"]["status"] == "verified_static"
        assert report["summary"]["tool_runtime_verified"] is True


def test_tool_runtime_blocked_when_not_provided_or_non_2xx() -> None:
    report = recon.build_report(
        model_base_url="", timeout=1, repo_root=REPO_ROOT
    )
    runtime = report["tool_runtime_receipt"]
    assert runtime["status"] == "blocked"
    assert runtime["reason_code"] == "platform_not_provided"
    assert runtime["probe_performed"] is False
    assert runtime["tools"] == []
    assert runtime["tool_count"] is None
    assert report["tool_catalog_receipt"]["status"] == "verified_static"
    assert report["summary"]["tool_runtime_verified"] is False

    with local_http_server(lambda path, headers: (500, {"error": "down"})) as (
        _srv,
        base,
    ):
        bad = recon.build_report(
            model_base_url="",
            timeout=2,
            platform_base_url=base,
            repo_root=REPO_ROOT,
        )["tool_runtime_receipt"]
        assert bad["status"] == "blocked"
        assert bad["reason_code"] == "http_error"
        assert bad["http_status"] == 500
        assert bad["probe_performed"] is True


def test_cli_json_markdown_output_return_codes_and_determinism(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    payload = {"data": [{"id": "model-a"}]}
    with local_http_server(lambda path, headers: (200, payload)) as (_srv, base):
        first = recon.build_report(
            model_base_url=base,
            model_name="model-a",
            timeout=2,
            repo_root=REPO_ROOT,
        )
        second = recon.build_report(
            model_base_url=base,
            model_name="model-a",
            timeout=2,
            repo_root=REPO_ROOT,
        )
        assert _strip_volatile(first) == _strip_volatile(second)
        assert first["model_receipt"]["receipt_id"] == second["model_receipt"]["receipt_id"]
        assert (
            first["tool_catalog_receipt"]["receipt_id"]
            == second["tool_catalog_receipt"]["receipt_id"]
        )

        output = tmp_path / "out.json"
        rc = recon.main(
            [
                "--model-base-url",
                base,
                "--model-name",
                "model-a",
                "--timeout",
                "2",
                "--output",
                str(output),
                "--json",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 0
        stdout_report = json.loads(captured.out)
        file_report = json.loads(output.read_text(encoding="utf-8"))
        assert stdout_report == file_report
        assert {
            "generated_at",
            "workspace",
            "model_receipt",
            "tool_catalog_receipt",
            "tool_runtime_receipt",
            "summary",
        } <= set(stdout_report)
        assert stdout_report["model_receipt"]["status"] == "verified"

        rc_md = recon.main(
            [
                "--model-base-url",
                base,
                "--model-name",
                "model-a",
                "--timeout",
                "2",
                "--markdown",
            ]
        )
        md_out = capsys.readouterr().out
        assert rc_md == 0
        assert "# DEV03 模型端点与工具摸底回执摘要" in md_out
        assert "verified_static" in md_out

    # blocked 也返回 0（脚本正常产出回执）
    blocked_out = tmp_path / "blocked.json"
    rc_blocked = recon.main(
        [
            "--model-base-url",
            "",
            "--timeout",
            "1",
            "--output",
            str(blocked_out),
        ]
    )
    capsys.readouterr()
    assert rc_blocked == 0
    blocked = json.loads(blocked_out.read_text(encoding="utf-8"))
    assert blocked["model_receipt"]["status"] == "blocked"
    assert blocked["model_receipt"]["reason_code"] == "not_configured"
    assert blocked["summary"]["model_verified"] is False

    # 参数错误必须非 0
    with pytest.raises(SystemExit) as exc:
        recon.main(["--timeout", "0"])
    assert exc.value.code == 2


def test_sanitize_and_pilot_helpers() -> None:
    assert recon.sanitize_base_url("http://user:pass@127.0.0.1:8080/v1?x=1") == (
        "http://127.0.0.1:8080/v1"
    )
    assert recon.sanitize_base_url("") == ""
    # 确认判定不触发任何网络调用
    assert recon.is_probe_allowed("intranet") is True
    assert recon.is_probe_allowed("private") is True
    assert recon.is_probe_allowed("external") is False
    assert recon.is_probe_allowed("loopback") is True


def test_dns_resolution_to_public_is_rejected_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
        if host == "gateway.internal":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.7", port))]
        raise AssertionError(f"unexpected host {host}")

    calls: list[Any] = []

    def _fail_open(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        raise AssertionError("解析到公网地址后不得建立连接")

    monkeypatch.setattr(recon.socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(recon, "_open_connection", _fail_open)
    report = recon.build_report(
        model_base_url="http://gateway.internal:8080/v1",
        model_name="m",
        timeout=1,
        repo_root=REPO_ROOT,
    )
    receipt = report["model_receipt"]
    assert receipt["status"] == "blocked"
    assert receipt["reason_code"] == "endpoint_rejected"
    assert receipt["probe_performed"] is True
    assert receipt["http_status"] is None
    assert calls == []


def test_wildcard_and_link_local_addresses_are_rejected() -> None:
    calls: list[Any] = []

    def _fail_http(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        raise AssertionError("非法地址不得发起请求")

    # 直接替换传输函数验证 build_report 不走到请求
    original = recon._http_get
    recon._http_get = _fail_http
    try:
        for url in (
            "http://0.0.0.0:8000/v1",
            "http://169.254.169.254/latest",
            "http://[fe80::1]/v1",
            "http://[fd00::1]/v1",
        ):
            assert recon.is_probe_allowed(recon.classify_endpoint(url)) is False
            receipt = recon.build_report(
                model_base_url=url, model_name="m", timeout=1, repo_root=REPO_ROOT
            )["model_receipt"]
            assert receipt["status"] == "blocked"
            assert receipt["reason_code"] == "invalid_endpoint"
            assert receipt["probe_performed"] is False
    finally:
        recon._http_get = original
    assert calls == []


def test_pinned_connection_uses_validated_ip_and_preserves_host_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
        if host in {"gateway.internal", "127.0.0.1"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        raise AssertionError(f"unexpected host {host}")

    monkeypatch.setattr(recon.socket, "getaddrinfo", _fake_getaddrinfo)
    payload = {"data": [{"id": "model-a"}]}
    with local_http_server(lambda path, headers: (200, payload)) as (srv, _base):
        port = srv.server_address[1]
        report = recon.build_report(
            model_base_url=f"http://gateway.internal:{port}/v1",
            model_name="model-a",
            timeout=2,
            repo_root=REPO_ROOT,
        )
        receipt = report["model_receipt"]
        assert receipt["status"] == "verified"
        assert receipt["endpoint_class"] == "intranet"
        assert srv.requests[0]["path"] == "/v1/models"
        assert srv.requests[0]["headers"].get("Host", "").startswith(
            f"gateway.internal:{port}"
        )


def test_strict_http_200_and_model_list_validation() -> None:
    with local_http_server(lambda path, headers: (201, {"data": [{"id": "m"}]})) as (
        _srv,
        base,
    ):
        receipt = recon.build_report(
            model_base_url=base, model_name="m", timeout=2, repo_root=REPO_ROOT
        )["model_receipt"]
        assert receipt["status"] == "blocked"
        assert receipt["reason_code"] == "http_error"
        assert receipt["http_status"] == 201
        assert receipt["probe_performed"] is True

    cases = [
        ({"data": []}, "empty_model_list"),
        ({"data": [{}]}, "invalid_response"),
        ({"data": [{"id": 123}]}, "invalid_response"),
        ({"data": [{"id": "   "}]}, "invalid_response"),
    ]
    for payload, expected_code in cases:
        with local_http_server(lambda path, headers, p=payload: (200, p)) as (
            _srv,
            base,
        ):
            receipt = recon.build_report(
                model_base_url=base, model_name="m", timeout=2, repo_root=REPO_ROOT
            )["model_receipt"]
            assert receipt["status"] == "blocked"
            assert receipt["reason_code"] == expected_code
            assert receipt["probe_performed"] is True
            assert receipt["models_available"] is None


def test_credentials_scrubbed_from_model_runtime_and_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "sk-test-SECRET1234567890"
    token = "tok-test-SECRET9876543210"

    model_payload = {"data": [{"id": f"m-{secret}"}]}
    with local_http_server(
        lambda path, headers: (200, model_payload)
    ) as (srv, base):
        report = recon.build_report(
            model_base_url=f"{base}/v1/{secret}",
            model_name=f"model-{secret}",
            timeout=2,
            repo_root=REPO_ROOT,
        )
        model = report["model_receipt"]
        assert model["status"] == "verified"
        assert secret not in json.dumps(report, ensure_ascii=False)
        assert secret not in model["base_url"]
        assert secret not in model["model"]
        assert "***" in model["base_url"]
        assert model["model"] == "model-***"
        assert srv.requests[0]["path"] == f"/v1/{secret}/models"

    items = [
        {
            "slug": "tool-a",
            "name": f"name-{token}-\x00\n",
            "status": "published",
            "current_version": {
                "id": f"id-{token}",
                "version": f"ver-{token}",
                "is_active": True,
                "deprecated": False,
            },
        }
    ]

    def _runtime_handler(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        assert headers.get("Authorization") == f"Bearer {token}"
        return 200, {
            "code": 200,
            "data": {
                "items": items,
                "total": len(items),
                "page": 1,
                "page_size": 100,
                "total_pages": 1,
            },
        }

    with local_http_server(_runtime_handler) as (_srv, base):
        report = recon.build_report(
            model_base_url="",
            timeout=2,
            platform_base_url=base,
            platform_token=token,
            repo_root=REPO_ROOT,
        )
        runtime = report["tool_runtime_receipt"]
        assert runtime["status"] == "verified_runtime"
        serialized = json.dumps(report, ensure_ascii=False)
        assert token not in serialized
        assert token not in runtime["receipt_id"]
        tool = runtime["tools"][0]
        assert token not in tool["name"]
        assert token not in tool["version"]
        assert token not in tool["current_version_id"]
        assert "\x00" not in tool["name"] and "\n" not in tool["name"]
        assert "***" in tool["name"] and tool["version"] == "ver-***"
        assert token not in recon.render_markdown(report)

    # 错误路径同样脱敏
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError(f"failed with {secret} and {token}")

    monkeypatch.setattr(recon, "_http_get", _boom)
    error_report = recon.build_report(
        model_base_url="http://127.0.0.1:9/v1",
        model_name="m",
        timeout=1,
        platform_base_url="http://127.0.0.1:9",
        platform_token=token,
        repo_root=REPO_ROOT,
    )
    error_json = json.dumps(error_report, ensure_ascii=False)
    assert secret not in error_json and token not in error_json

    # CLI 未预期异常也不能把环境凭据打到 stderr
    monkeypatch.setenv("AGENT_LLM_API_KEY", secret)

    def _explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"boom {secret}")

    monkeypatch.setattr(recon, "build_report", _explode)
    assert recon.main(["--timeout", "1"]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.err


def _paged_items(items: list[Any], *, total: int | None = None, page: int = 1, page_size: int = 100) -> dict[str, Any]:
    total = len(items) if total is None else total
    return {"code": 200, "data": {"items": items, "total": total, "page": page, "page_size": page_size,
                                  "total_pages": (total + page_size - 1) // page_size if total else 0}}


def test_runtime_rejects_empty_and_malformed_tool_lists() -> None:
    cases = [
        (_paged_items([]), "empty_tool_list"),
        (_paged_items([{}], total=1), "invalid_response"),
        (_paged_items(["not-object"], total=1), "invalid_response"),
        (
            _paged_items(
                [
                    {
                        "slug": "draft-tool",
                        "status": "draft",
                        "current_version": {"id": "v1", "version": "1.0.0"},
                    }
                ],
                total=1,
            ),
            "no_published_tool",
        ),
        (
            _paged_items(
                [
                    {
                        "slug": "published-without-version",
                        "status": "published",
                        "current_version": None,
                    }
                ],
                total=1,
            ),
            "no_published_tool",
        ),
    ]
    for payload, expected_code in cases:
        with local_http_server(lambda path, headers, p=payload: (200, p)) as (
            _srv,
            base,
        ):
            runtime = recon.build_report(
                model_base_url="",
                timeout=2,
                platform_base_url=base,
                repo_root=REPO_ROOT,
            )["tool_runtime_receipt"]
            assert runtime["status"] == "blocked"
            assert runtime["reason_code"] == expected_code
            assert runtime["probe_performed"] is True
            assert runtime["missing_runtime_slugs"] is None

    with local_http_server(lambda path, headers: (201, _paged_items([]))) as (
        _srv,
        base,
    ):
        runtime = recon.build_report(
            model_base_url="", timeout=2, platform_base_url=base, repo_root=REPO_ROOT
        )["tool_runtime_receipt"]
        assert runtime["status"] == "blocked"
        assert runtime["reason_code"] == "http_error"
        assert runtime["http_status"] == 201


def test_runtime_paginates_all_pages_and_detects_incomplete_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = _catalog_tools()
    items = [
        {
            "slug": tool["slug"],
            "name": tool["name"],
            "status": "published",
            "current_version": {
                "id": f"v-{i}",
                "version": f"1.0.{i}",
                "is_active": True,
                "deprecated": False,
            },
        }
        for i, tool in enumerate(tools)
    ]
    page_size = 4
    monkeypatch.setattr(recon, "_RUNTIME_PAGE_SIZE", page_size)
    total_pages = (len(items) + page_size - 1) // page_size

    def _paged_handler(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        page = int(query.get("page", ["1"])[0])
        start = (page - 1) * page_size
        return 200, {
            "code": 200,
            "data": {
                "items": items[start : start + page_size],
                "total": len(items),
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
            },
        }

    with local_http_server(_paged_handler) as (srv, base):
        report = recon.build_report(
            model_base_url="",
            timeout=2,
            platform_base_url=base,
            repo_root=REPO_ROOT,
        )
        runtime = report["tool_runtime_receipt"]
        assert runtime["status"] == "verified_runtime"
        assert runtime["tool_count"] == len(tools)
        assert runtime["unique_tool_count"] == len(tools)
        assert runtime["pages_fetched"] == 3
        assert runtime["total_reported"] == len(tools)
        assert runtime["pagination_complete"] is True
        assert runtime["duplicate_slugs"] == []
        assert runtime["missing_runtime_slugs"] == []
        assert runtime["extra_runtime_slugs"] == []
        assert runtime["runtime_matches_catalog_slugs"] is True
        assert len(srv.requests) == 3
        assert "page=2" in srv.requests[1]["path"]
        assert "page=3" in srv.requests[2]["path"]

    # 第 2 页不可达：不得宣称完整对照
    def _broken_second_page(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        if int(query.get("page", ["1"])[0]) == 1:
            return 200, {
                "code": 200,
                "data": {"items": items[:page_size], "total": len(items), "page": 1, "page_size": page_size, "total_pages": total_pages},
            }
        return 500, {"error": "down"}

    with local_http_server(_broken_second_page) as (_srv, base):
        runtime = recon.build_report(
            model_base_url="",
            timeout=2,
            platform_base_url=base,
            repo_root=REPO_ROOT,
        )["tool_runtime_receipt"]
        assert runtime["status"] == "blocked"
        assert runtime["reason_code"] == "incomplete_pagination"
        assert runtime["pagination_complete"] is False
        assert runtime["missing_runtime_slugs"] is None
        assert runtime["runtime_matches_catalog_slugs"] is None

    # 响应忽略分页参数：重复页识别为不完整
    def _repeated_page(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        page = int(query.get("page", ["1"])[0])
        return 200, {
            "code": 200,
            "data": {
                "items": items[:page_size],
                "total": len(items),
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
            },
        }

    with local_http_server(_repeated_page) as (_srv, base):
        runtime = recon.build_report(
            model_base_url="",
            timeout=2,
            platform_base_url=base,
            repo_root=REPO_ROOT,
        )["tool_runtime_receipt"]
        assert runtime["status"] == "blocked"
        assert runtime["reason_code"] == "incomplete_pagination"
        assert runtime["pagination_complete"] is False
        assert runtime["runtime_matches_catalog_slugs"] is None


def test_static_seeding_fallback_without_backend_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_sqlalchemy(repo_root: Path) -> tuple[list[str], dict[str, int]]:
        raise ModuleNotFoundError("No module named 'sqlalchemy'")

    monkeypatch.setattr(recon, "_try_import_seeding", _no_sqlalchemy)
    receipt = recon.build_tool_catalog_receipt(repo_root=REPO_ROOT)
    assert receipt["status"] == "verified_static"
    assert receipt["seeding"]["available"] is True
    assert receipt["seeding"]["source"] == "catalog_static"
    assert receipt["seeding"]["slugs_match"] is True
    assert receipt["seeding"]["timeouts_match"] is True
    assert receipt["reasons"] == []


def test_external_url_only_in_pilot_and_auth_mode_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as mp:
        mp.setattr(
            recon,
            "_http_get",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("不得请求外部端点")),
        )
        report = recon.build_report(
            model_base_url="https://models.example.invalid/v1",
            model_name="ext-model",
            timeout=1,
            platform_base_url="https://platform.example.invalid",
            allow_external_pilot=True,
            repo_root=REPO_ROOT,
        )
    model = report["model_receipt"]
    runtime = report["tool_runtime_receipt"]
    assert model["status"] == "rejected_external"
    assert model["base_url"] is None and model["model"] is None
    assert runtime["status"] == "rejected_external"
    assert runtime["platform_base_url"] is None
    assert "example.invalid" not in json.dumps(
        {"model": model, "runtime": runtime}, ensure_ascii=False
    )
    assert {p["surface"] for p in report["pilot_external"]} == {"model", "platform"}
    assert all("example.invalid" in p["base_url"] for p in report["pilot_external"])

    payload = {"data": [{"id": "m"}]}
    with local_http_server(lambda path, headers: (200, payload)) as (_srv, base):
        no_key = recon.build_report(
            model_base_url=base, model_name="m", timeout=2, repo_root=REPO_ROOT
        )
        assert no_key["model_receipt"]["auth_mode"] == "unauthenticated"
        assert "未认证探活" in no_key["model_receipt"]["reason"]
        assert no_key["summary"]["model_auth_mode"] == "unauthenticated"


def test_url_port_and_timeout_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        recon,
        "_http_get",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("非法参数不得请求")),
    )
    for url in (
        "http://127.0.0.1:70000/v1",
        "http://127.0.0.1:0/v1",
        "http://127.0.0.1:abc/v1",
        "http://127.0.0.1/v1\n",
    ):
        receipt = recon.build_report(
            model_base_url=url, model_name="m", timeout=1, repo_root=REPO_ROOT
        )["model_receipt"]
        assert receipt["status"] == "blocked"
        assert receipt["reason_code"] == "invalid_endpoint"
        assert receipt["base_url"] is None
    for bad_timeout in (float("nan"), float("inf"), float("-inf"), 0, -1):
        with pytest.raises(ValueError):
            recon.build_report(
                model_base_url="http://127.0.0.1:9/v1",
                timeout=bad_timeout,
                repo_root=REPO_ROOT,
            )
    with pytest.raises(SystemExit) as exc:
        recon.main(["--timeout", "nan"])
    assert exc.value.code == 2


def test_output_write_overwrites_regular_file_and_rejects_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "receipt.json"
    recon._write_output(target, '{"v":1}\n')
    recon._write_output(target, '{"v":2}\n')
    assert target.read_text(encoding="utf-8") == '{"v":2}\n'
    with pytest.raises(OSError):
        recon._write_output(tmp_path, "x")

    fake_link = tmp_path / "link.json"
    original_lstat = Path.lstat

    def _fake_lstat(self: Path) -> os.stat_result:
        if self == fake_link:
            return os.stat_result((stat.S_IFLNK, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        return original_lstat(self)

    monkeypatch.setattr(Path, "lstat", _fake_lstat)
    with pytest.raises(OSError, match="符号链接"):
        recon._write_output(fake_link, "overwritten")
    assert not fake_link.exists()


def test_redirect_is_not_followed() -> None:
    with local_http_server(lambda path, headers: (302, b"")) as (srv, base):
        receipt = recon.build_report(
            model_base_url=base, model_name="m", timeout=2, repo_root=REPO_ROOT
        )["model_receipt"]
        assert receipt["status"] == "blocked"
        assert receipt["reason_code"] == "http_error"
        assert receipt["http_status"] == 302
        assert len(srv.requests) == 1


def test_cli_stdout_never_prints_runtime_token(
    capsys: pytest.CaptureFixture[str],
) -> None:
    token = "{{SECRET_c1irq3yj}}"
    items = [
        {
            "slug": "tool-a",
            "name": "Tool A",
            "status": "published",
            "current_version": {
                "id": "v1",
                "version": "1.0.0",
                "is_active": True,
                "deprecated": False,
            },
        }
    ]

    def _handler(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        assert headers.get("Authorization") == f"Bearer {token}"
        return 200, {
            "code": 200,
            "data": {
                "items": items,
                "total": 1,
                "page": 1,
                "page_size": 100,
                "total_pages": 1,
            },
        }

    with local_http_server(_handler) as (_srv, base):
        rc = recon.main(
            [
                "--model-base-url",
                "",
                "--platform-base-url",
                base,
                "--platform-token",
                token,
                "--timeout",
                "2",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 0
        assert token not in captured.out
        assert token not in captured.err
        report = json.loads(captured.out)
        assert report["tool_runtime_receipt"]["status"] == "verified_runtime"
        assert report["tool_runtime_receipt"]["runtime_matches_catalog_slugs"] is False


def _runtime_payload(items: list[dict[str, Any]], *, page: int = 1, total: int | None = None, page_size: int = 100) -> dict[str, Any]:
    total = len(items) if total is None else total
    total_pages = (total + page_size - 1) // page_size if total else 0
    return {
        "code": 200,
        "data": {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        },
    }


def _published_item(slug: str, index: int = 0) -> dict[str, Any]:
    return {
        "slug": slug,
        "name": f"Tool {slug}",
        "status": "published",
        "current_version": {
            "id": f"v-{index}",
            "version": f"1.0.{index}",
            "is_active": True,
            "deprecated": False,
        },
    }


def test_short_and_encoded_secret_variants_scrubbed_with_boundaries(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    short = "xy"
    collected = recon._collect_secrets([short])
    assert short in collected
    assert recon._scrub("abc xy /xy/ xyz x-y", collected) == "abc *** /***/ xyz x-y"

    raw = "p@ss/w ord"
    variants = recon._collect_secrets([raw])
    encoded = urllib.parse.quote(raw, safe="")
    partial = "p%40ss/w%20ord"
    assert encoded in variants
    assert raw in variants
    sample = f"a {raw} b {encoded} c {partial} d"
    scrubbed = recon._scrub(sample, variants)
    assert raw not in scrubbed and "%40" not in scrubbed.lower() and "%20" not in scrubbed.lower()
    assert scrubbed.count("***") == 3

    # URL userinfo / 敏感查询参数进入统一上下文
    url_secret = "url-secret-value-123"
    from_url = recon._collect_secrets(["user-pw-xyz"], f"http://u:{url_secret}@127.0.0.1/v1?api_key={url_secret}&x=1")
    assert url_secret in from_url and "user-pw-xyz" in from_url
    assert url_secret not in recon._scrub(f"err {url_secret} user-pw-xyz", from_url)

    # 短凭据不误伤更长单词，CLI 输出仍是合法 JSON
    monkeypatch.setenv("AGENT_LLM_API_KEY", short)
    with local_http_server(lambda path, headers: (200, {"data": [{"id": "xyz"}]})) as (_srv, base):
        rc = recon.main(["--model-base-url", base, "--model-name", "xyz", "--timeout", "2"])
        assert rc == 0
        captured = capsys.readouterr()
        parsed = json.loads(captured.out)
        assert parsed["model_receipt"]["model"] == "xyz"
        assert parsed["model_receipt"]["model_listed"] is True
        assert " xy " not in captured.out and '"xy"' not in captured.out


def test_cross_receipt_secrets_are_scrubbed_by_unified_context(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    model_key = "mk-cross-model-key-987654"
    token = "pt_cross_platform_token_987654"
    monkeypatch.setenv("AGENT_LLM_API_KEY", model_key)
    model_payload = {"data": [{"id": "env-model"}]}
    items = [
        {
            "slug": "tool-a",
            "name": f"name-{model_key}",
            "status": "published",
            "current_version": {"id": "v1", "version": "1.0.0", "is_active": True, "deprecated": False},
        }
    ]
    with local_http_server(lambda path, headers: (200, model_payload)) as (_msrv, mbase):
        with local_http_server(lambda path, headers: (200, _runtime_payload(items, total=1))) as (_tsrv, tbase):
            report = recon.build_report(
                model_base_url=mbase,
                model_name=f"model-{token}",
                timeout=2,
                platform_base_url=tbase,
                platform_token=token,
                repo_root=REPO_ROOT,
            )
            serialized = json.dumps(report, ensure_ascii=False)
            assert model_key not in serialized and token not in serialized
            assert report["model_receipt"]["model"] == "model-***"
            assert report["tool_runtime_receipt"]["tools"][0]["name"] == "name-***"
            rc = recon.main(
                [
                    "--model-base-url",
                    mbase,
                    "--model-name",
                    f"model-{token}",
                    "--platform-base-url",
                    tbase,
                    "--platform-token",
                    token,
                    "--timeout",
                    "2",
                    "--markdown",
                ]
            )
            assert rc == 0
            captured = capsys.readouterr()
            assert model_key not in captured.out and token not in captured.out

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError(f"failed {model_key} {token}")

    monkeypatch.setattr(recon, "_http_get", _boom)
    error_report = recon.build_report(
        model_base_url="http://127.0.0.1:9/v1",
        model_name="m",
        timeout=1,
        platform_base_url="http://127.0.0.1:9",
        platform_token=token,
        repo_root=REPO_ROOT,
    )
    error_json = json.dumps(error_report, ensure_ascii=False)
    assert model_key not in error_json and token not in error_json


def test_argparse_errors_never_print_raw_secret(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "argparse-env-secret-123456"
    monkeypatch.setenv("AGENT_LLM_API_KEY", secret)
    with pytest.raises(SystemExit) as exc:
        recon.main(["--timeout", secret])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert secret not in err and "***" in err

    raw_value = "definitely-not-a-float-secret"
    with pytest.raises(SystemExit) as exc2:
        recon.main(["--timeout", raw_value])
    assert exc2.value.code == 2
    err2 = capsys.readouterr().err
    assert raw_value not in err2 and "***" in err2

    token = "cli-token-secret-246810"
    with pytest.raises(SystemExit) as exc3:
        recon.main(["--platform-token", token, "--timeout", token])
    assert exc3.value.code == 2
    err3 = capsys.readouterr().err
    assert token not in err3

    # 等号形式 --timeout=value 与任意 --flag=value 命中凭据/URL 敏感参数同样预脱敏
    for secret_value in (secret, raw_value):
        with pytest.raises(SystemExit) as exc_eq:
            recon.main([f"--timeout={secret_value}"])
        assert exc_eq.value.code == 2
        err_eq = capsys.readouterr().err
        assert secret_value not in err_eq and "***" in err_eq
    with pytest.raises(SystemExit) as exc_eq2:
        recon.main([f"--platform-token={token}", f"--timeout={token}"])
    assert exc_eq2.value.code == 2
    err_eq2 = capsys.readouterr().err
    assert token not in err_eq2 and "***" in err_eq2

    url_secret = "url-secret-eq9q2xz1"
    password = "pw-eq9q2xz1"
    values, urls = recon._argv_secrets(
        [
            f"--timeout={raw_value}",
            "--model-name=sk-abcdefgh12345",
            f"--custom=http://user:{password}@127.0.0.1/v1?api_key={url_secret}",
            "--plain=api_key=bare-secret-123456",
        ]
    )
    assert raw_value in values
    assert "sk-abcdefgh12345" in values and "bare-secret-123456" in values
    assert any("api_key=" in item for item in urls)
    collected = recon._collect_secrets(values, *urls)
    assert url_secret in collected and password in collected
    with pytest.raises(SystemExit) as exc_eq3:
        recon.main([f"--unknown-option=http://user:{password}@127.0.0.1/v1?api_key={url_secret}"])
    assert exc_eq3.value.code == 2
    err_eq3 = capsys.readouterr().err
    assert url_secret not in err_eq3 and password not in err_eq3


def test_model_object_requires_string_id_and_long_id_is_matched() -> None:
    for payload in (
        {"data": [{"name": "model-a"}]},
        {"data": [{"model": "model-a"}]},
        {"data": [{"id": 0}]},
        {"data": [{"id": True}]},
    ):
        with local_http_server(lambda path, headers, p=payload: (200, p)) as (_srv, base):
            receipt = recon.build_report(
                model_base_url=base, model_name="model-a", timeout=2, repo_root=REPO_ROOT
            )["model_receipt"]
            assert receipt["status"] == "blocked"
            assert receipt["reason_code"] == "invalid_response"

    long_id = "m" * 333
    with local_http_server(lambda path, headers: (200, {"data": [{"id": long_id}]})) as (_srv, base):
        receipt = recon.build_report(
            model_base_url=base, model_name=long_id, timeout=2, repo_root=REPO_ROOT
        )["model_receipt"]
        assert receipt["status"] == "verified"
        assert receipt["model_listed"] is True
        assert len(receipt["model"]) == 200

    with local_http_server(lambda path, headers: (200, {"data": ["plain-id"]})) as (_srv, base):
        receipt = recon.build_report(
            model_base_url=base, model_name="plain-id", timeout=2, repo_root=REPO_ROOT
        )["model_receipt"]
        assert receipt["status"] == "verified" and receipt["model_listed"] is True


def test_runtime_tool_version_contract_validation() -> None:
    base_item = {"slug": "tool-a", "name": "Tool A", "status": "published"}
    good_cv = {"id": "v1", "version": "1.0.0", "is_active": True, "deprecated": False}
    invalid_cases: list[tuple[dict[str, Any], str]] = [
        ({**base_item, "current_version": {**good_cv, "id": 0}}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "id": None}}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "version": 0}}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "version": True}}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "version": "   "}}, "no_published_tool"),
        ({**base_item, "current_version": {"id": "v1", "is_active": True, "deprecated": False}}, "no_published_tool"),
        ({**base_item, "current_version": "1.0.0"}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "is_active": False}}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "is_active": 1}}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "deprecated": True}}, "no_published_tool"),
        ({**base_item, "current_version": {**good_cv, "deprecated": 0}}, "no_published_tool"),
        ({**base_item, "current_version": {"id": "v1", "version": "1.0.0"}}, "no_published_tool"),
        ({**base_item, "current_version": good_cv, "current_version_id": "other"}, "no_published_tool"),
        ({**base_item, "current_version": good_cv, "current_version_id": 0}, "no_published_tool"),
        ({**base_item, "current_version": good_cv, "current_version_id": ""}, "no_published_tool"),
        ({**base_item, "status": "draft", "current_version": good_cv}, "no_published_tool"),
    ]
    for item, expected_code in invalid_cases:
        with local_http_server(lambda path, headers, i=item: (200, _runtime_payload([i], total=1))) as (_srv, base):
            runtime = recon.build_report(
                model_base_url="", timeout=2, platform_base_url=base, repo_root=REPO_ROOT
            )["tool_runtime_receipt"]
            assert runtime["status"] == "blocked", item
            assert runtime["reason_code"] == expected_code, item

    valid_item = {**base_item, "current_version": good_cv, "current_version_id": "v1"}
    with local_http_server(lambda path, headers: (200, _runtime_payload([valid_item], total=1))) as (_srv, base):
        runtime = recon.build_report(
            model_base_url="", timeout=2, platform_base_url=base, repo_root=REPO_ROOT
        )["tool_runtime_receipt"]
        assert runtime["status"] == "verified_runtime"
        assert runtime["published_tool_count"] == 1
        tool = runtime["tools"][0]
        assert tool["published_verified"] is True
        assert tool["is_active"] is True and tool["deprecated"] is False
        assert tool["current_version_id"] == "v1" and tool["version"] == "1.0.0"


def test_runtime_detects_overlap_duplicates_and_pagination_anomalies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recon, "_RUNTIME_PAGE_SIZE", 2)

    def _run(handler: Callable[[str, dict[str, str]], tuple[int, Any]]) -> dict[str, Any]:
        with local_http_server(handler) as (_srv, base):
            return recon.build_report(
                model_base_url="", timeout=2, platform_base_url=base, repo_root=REPO_ROOT
            )["tool_runtime_receipt"]

    # 重叠页：total=4 但只有 3 个唯一 slug
    overlap = [_published_item("a", 0), _published_item("b", 1), _published_item("c", 2)]
    pages = {
        1: overlap[:2],
        2: [overlap[1], overlap[2]],
    }

    def _overlap_handler(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["page"][0])
        return 200, _runtime_payload(pages[page], page=page, total=4, page_size=2)

    runtime = _run(_overlap_handler)
    assert runtime["status"] == "blocked"
    assert runtime["reason_code"] == "duplicate_tool_slug"
    assert runtime["duplicate_slugs"] == ["b"]
    assert runtime["unique_tool_count"] == 3
    assert runtime["pagination_complete"] is True

    # 同页重复 slug
    def _dup_same_page(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        return 200, _runtime_payload([_published_item("a"), _published_item("a", 1)], total=2, page_size=2)

    runtime = _run(_dup_same_page)
    assert runtime["status"] == "blocked"
    assert runtime["reason_code"] == "duplicate_tool_slug"
    assert runtime["duplicate_slugs"] == ["a"]
    assert runtime["unique_tool_count"] == 1

    # total 跨页不稳定
    def _unstable_total(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["page"][0])
        if page == 1:
            return 200, _runtime_payload([_published_item("a"), _published_item("b", 1)], page=1, total=4, page_size=2)
        return 200, _runtime_payload([_published_item("c", 2)], page=2, total=3, page_size=2)

    runtime = _run(_unstable_total)
    assert runtime["status"] == "blocked"
    assert runtime["reason_code"] == "pagination_unstable"
    assert runtime["pagination_complete"] is False

    # 返回页码不一致
    def _wrong_page(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        return 200, _runtime_payload([_published_item("a"), _published_item("b", 1)], page=2, total=2, page_size=2)

    runtime = _run(_wrong_page)
    assert runtime["status"] == "blocked" and runtime["reason_code"] == "pagination_mismatch"

    # page_size 与请求不一致
    def _wrong_size(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        return 200, _runtime_payload([_published_item("a")], page=1, total=1, page_size=5)

    runtime = _run(_wrong_size)
    assert runtime["status"] == "blocked" and runtime["reason_code"] == "pagination_mismatch"

    # total_pages 与 total/page_size 不一致
    def _wrong_total_pages(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        payload = _runtime_payload([_published_item("a"), _published_item("b", 1)], page=1, total=2, page_size=2)
        payload["data"]["total_pages"] = 3
        return 200, payload

    runtime = _run(_wrong_total_pages)
    assert runtime["status"] == "blocked" and runtime["reason_code"] == "pagination_mismatch"

    # 正常多页（page_size=2，共 5 条）仍可 verified_runtime
    items_all = [_published_item(str(i), i) for i in range(5)]

    def _ok_pages(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["page"][0])
        start = (page - 1) * 2
        return 200, _runtime_payload(items_all[start : start + 2], page=page, total=5, page_size=2)

    runtime = _run(_ok_pages)
    assert runtime["status"] == "verified_runtime"
    assert runtime["pages_fetched"] == 3
    assert runtime["tool_count"] == 5 and runtime["unique_tool_count"] == 5
    assert runtime["duplicate_slugs"] == [] and runtime["pagination_complete"] is True


def test_runtime_requires_complete_pagination_metadata_and_rejects_bare_arrays() -> None:
    item = _published_item("tool-a")
    base_data = {"items": [item], "total": 1, "page": 1, "page_size": 100, "total_pages": 1}
    cases: list[tuple[Any, str]] = [
        ([item], "pagination_metadata_missing"),
        ({"code": 200, "data": [item]}, "pagination_metadata_missing"),
        ({"code": 200, "data": {}}, "pagination_metadata_missing"),
        ({"code": 200, "data": {"items": [item], "total": 1, "page": 1, "page_size": 100}}, "pagination_metadata_missing"),
        ({"code": 200, "data": {"items": [item], "total": 1, "page": 1, "total_pages": 1}}, "pagination_metadata_missing"),
        ({"code": 200, "data": {"items": [item], "total": 1, "page_size": 100, "total_pages": 1}}, "pagination_metadata_missing"),
        ({"code": 200, "data": {"items": [item], "page": 1, "page_size": 100, "total_pages": 1}}, "pagination_metadata_missing"),
        ({"code": 200, "data": {**base_data, "total": "1"}}, "invalid_response"),
        ({"code": 200, "data": {**base_data, "page": 0}}, "invalid_response"),
        ({"code": 200, "data": {**base_data, "page_size": 0}}, "invalid_response"),
        ({"code": 200, "data": {**base_data, "total_pages": True}}, "invalid_response"),
        ({"code": 200, "data": {**base_data, "items": "not-list"}}, "invalid_response"),
        ({"code": 200, "data": ["not-object"]}, "pagination_metadata_missing"),
        ({"code": 200, "data": {**base_data, "total_pages": 2}}, "pagination_mismatch"),
        (_paged_items([], total=0), "empty_tool_list"),
        ({"code": 200, "data": {"items": [item], "total": 0, "page": 1, "page_size": 100, "total_pages": 0}}, "pagination_mismatch"),
    ]
    for payload, expected_code in cases:
        with local_http_server(lambda path, headers, p=payload: (200, p)) as (_srv, base):
            report = recon.build_report(
                model_base_url="", timeout=2, platform_base_url=base, repo_root=REPO_ROOT
            )
            runtime = report["tool_runtime_receipt"]
            assert runtime["status"] == "blocked", payload
            assert runtime["reason_code"] == expected_code, payload
            assert runtime["tools"] == []
            assert report["summary"]["tool_runtime_verified"] is False
    # 裸列表即便短于 page_size 也不得推断完整或标记 verified_runtime
    with local_http_server(lambda path, headers: (200, [item])) as (srv, base):
        runtime = recon.build_report(
            model_base_url="", timeout=2, platform_base_url=base, repo_root=REPO_ROOT
        )["tool_runtime_receipt"]
        assert runtime["status"] == "blocked"
        assert runtime["reason_code"] == "pagination_metadata_missing"
        assert runtime["pagination_complete"] is not True
        assert len(srv.requests) == 1


def _copy_catalog_fixture(dest: Path) -> None:
    for rel in (
        recon.SOURCE_CATALOG_REL,
        recon.BUNDLED_CATALOG_REL,
        recon.SEEDING_MODULE_REL,
        recon.CATALOG_MODULE_REL,
    ):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / rel).read_bytes())


def test_static_seeding_really_checks_projection_without_sqlalchemy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _copy_catalog_fixture(tmp_path)

    def _no_sqlalchemy(repo_root: Path) -> tuple[list[str], dict[str, int]]:
        raise ModuleNotFoundError("No module named 'sqlalchemy'")

    monkeypatch.setattr(recon, "_try_import_seeding", _no_sqlalchemy)
    receipt = recon.build_tool_catalog_receipt(repo_root=tmp_path)
    assert receipt["status"] == "verified_static"
    assert receipt["seeding"]["source"] == "catalog_static"
    assert receipt["seeding"]["slugs_match"] is True
    assert receipt["seeding"]["timeouts_match"] is True
    assert "_dev03_tool_catalog" not in sys.modules
    assert "_dev03_seeding_static_probe" not in sys.modules

    # 篡改 seeding 投影（时限 +1）必须被发现
    seeding_path = tmp_path / recon.SEEDING_MODULE_REL
    original = seeding_path.read_text(encoding="utf-8")
    tampered = original.replace(
        "entry.slug: entry.timeout_minutes for entry in _CATALOG",
        "entry.slug: entry.timeout_minutes + 1 for entry in _CATALOG",
    )
    assert tampered != original
    seeding_path.write_text(tampered, encoding="utf-8")
    bad = recon.build_tool_catalog_receipt(repo_root=tmp_path)
    assert bad["status"] == "blocked"
    assert bad["seeding"]["available"] is True
    assert bad["seeding"]["timeouts_match"] is False
    assert bad["seeding"]["timeout_mismatches"]
    seeding_path.write_text(original, encoding="utf-8")

    # 篡改 seeding 投影来源（写死列表、不再从 _CATALOG 投影）必须被发现
    hardcoded = original.replace(
        "REQUIRED_TOOL_SLUGS = tuple(entry.slug for entry in _CATALOG)",
        'REQUIRED_TOOL_SLUGS = ("hardcoded",)',
    )
    assert hardcoded != original
    seeding_path.write_text(hardcoded, encoding="utf-8")
    bad2 = recon.build_tool_catalog_receipt(repo_root=tmp_path)
    assert bad2["status"] == "blocked"
    assert bad2["seeding"]["available"] is False
    seeding_path.write_text(original, encoding="utf-8")

    # 篡改源目录（仅源目录变）必须被发现
    source_path = tmp_path / recon.SOURCE_CATALOG_REL
    source_text = source_path.read_text(encoding="utf-8")
    source_path.write_text(source_text.replace("- slug: lvpocket", "- slug: lvpocket-tampered"), encoding="utf-8")
    bad3 = recon.build_tool_catalog_receipt(repo_root=tmp_path)
    assert bad3["status"] == "blocked"
    assert bad3["parity"] is False
    assert any("lvpocket-tampered" in reason for reason in bad3["reasons"])


def test_timeout_covers_slow_dns_and_slow_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = threading.Event()

    def _slow_dns(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
        gate.wait(1.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(recon.socket, "getaddrinfo", _slow_dns)
    started = time.monotonic()
    receipt = recon.build_report(
        model_base_url="http://slow-dns.internal:8080/v1",
        model_name="m",
        timeout=0.15,
        repo_root=REPO_ROOT,
    )["model_receipt"]
    elapsed = time.monotonic() - started
    assert elapsed < 0.9
    assert receipt["status"] == "blocked"
    assert receipt["reason_code"] == "timeout"
    assert receipt["probe_performed"] is True
    gate.set()

    def _slow_handler(path: str, headers: dict[str, str]) -> tuple[int, Any]:
        time.sleep(0.6)
        return 200, {"data": [{"id": "m"}]}

    with local_http_server(_slow_handler) as (_srv, base):
        started = time.monotonic()
        slow = recon.build_report(
            model_base_url=base, model_name="m", timeout=0.15, repo_root=REPO_ROOT
        )["model_receipt"]
        elapsed = time.monotonic() - started
    assert elapsed < 0.55
    assert slow["status"] == "blocked"
    assert slow["reason_code"] == "timeout"


def test_write_output_atomic_replace_cleanup_and_symlink_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "receipt.json"
    recon._write_output(target, '{"v":1}\n')
    recon._write_output(target, '{"v":2}\n')
    assert target.read_text(encoding="utf-8") == '{"v":2}\n'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["receipt.json"]

    original_replace = recon.os.replace

    def _fail_replace(src: str, dst: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(recon.os, "replace", _fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        recon._write_output(target, '{"v":3}\n')
    monkeypatch.setattr(recon.os, "replace", original_replace)
    assert target.read_text(encoding="utf-8") == '{"v":2}\n'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["receipt.json"]

    fake_link = tmp_path / "link.json"
    original_lstat = Path.lstat

    def _fake_lstat(self: Path) -> os.stat_result:
        if self == fake_link:
            return os.stat_result((stat.S_IFLNK, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        return original_lstat(self)

    monkeypatch.setattr(Path, "lstat", _fake_lstat)
    with pytest.raises(OSError, match="符号链接"):
        recon._write_output(fake_link, "overwritten")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["receipt.json"]
