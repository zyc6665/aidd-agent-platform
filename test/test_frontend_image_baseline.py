"""Frontend nginx image security baseline tests."""

import re
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT_DIR / "frontend"

_NGINX_RUNTIME_RE = re.compile(
    r"^FROM\s+nginx:(?P<version>\d+\.\d+\.\d+)-alpine"
    r"(?:@sha256:[0-9a-f]{64})?\s+AS\s+runtime\s*$",
    re.MULTILINE,
)


def _version_tuple(version: str) -> tuple[int, int, int]:
    major, minor, patch = (int(part) for part in version.split("."))
    return major, minor, patch


def test_frontend_runtime_nginx_meets_security_baseline() -> None:
    """前端运行时 nginx 必须满足集团 2026-11-19 预警的修复基线。"""
    dockerfile = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    match = _NGINX_RUNTIME_RE.search(dockerfile)
    assert match, "frontend/Dockerfile 必须定义带版本号的 nginx alpine 运行阶段"

    version = _version_tuple(match.group("version"))
    assert version >= (1, 30, 7), (
        f"nginx {match.group('version')} 低于 1.30.7 修复基线"
    )
    if version[:2] == (1, 31):
        assert version >= (1, 31, 9), "nginx 1.31.x 必须 >= 1.31.9"


def test_frontend_runtime_nginx_pins_digest() -> None:
    """运行时基础镜像必须带 digest 锁定，防止 tag 漂移引入未审计内容。"""
    dockerfile = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    match = _NGINX_RUNTIME_RE.search(dockerfile)
    assert match, "frontend/Dockerfile 必须定义 nginx 运行阶段"

    assert "@sha256:" in match.group(0), "nginx 运行时镜像必须以 digest 锁定"


def test_frontend_builder_uses_node_22() -> None:
    """构建镜像的 Node 版本必须与 package.json engines、锁文件与 CI 对齐。"""
    dockerfile = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    package_json = (FRONTEND_DIR / "package.json").read_text(encoding="utf-8")
    lockfile = (FRONTEND_DIR / "package-lock.json").read_text(encoding="utf-8")
    workflow = (ROOT_DIR / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert re.search(r"^FROM node:22-alpine AS builder\s*$", dockerfile, re.MULTILINE)
    assert ">=22.13 <23" in package_json
    # 锁文件根包 engines 必须与 package.json 同步（jsdom@29.1.1 要求 Node ^22.13.0）
    assert '"node": ">=22.13 <23"' in lockfile
    # 三个前端 job（构建 / 单元测试 / E2E）必须统一使用 Node 22
    assert workflow.count("node-version: '22'") == 3


def test_frontend_nginx_disables_http2() -> None:
    """HTTP/2 必须在 nginx 配置中显式关闭（漏洞升级前的临时缓解）。"""
    config = (FRONTEND_DIR / "nginx.conf").read_text(encoding="utf-8")

    assert re.search(r"^\s*http2\s+off\s*;\s*$", config, re.MULTILINE)


def test_frontend_nginx_backend_upstream_is_templated() -> None:
    """后端 Service 名不可硬编码：通过官方模板机制按环境注入 upstream。"""
    dockerfile = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    config = (FRONTEND_DIR / "nginx.conf").read_text(encoding="utf-8")

    assert "COPY nginx.conf /etc/nginx/templates/default.conf.template" in dockerfile
    assert "ENV BACKEND_UPSTREAM=backend:8000" in dockerfile
    assert "ENV NGINX_ENVSUBST_FILTER=^BACKEND_UPSTREAM$" in dockerfile

    assert "proxy_pass http://$BACKEND_UPSTREAM/api/;" in config
    assert "proxy_pass http://backend:8000/api/;" not in config


def test_frontend_nginx_keeps_security_headers_and_healthcheck() -> None:
    """安全响应头与健康检查是既有基线，模板化不得把它们弄丢。"""
    config = (FRONTEND_DIR / "nginx.conf").read_text(encoding="utf-8")
    dockerfile = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")

    for header in (
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
        "Permissions-Policy",
        "Content-Security-Policy",
    ):
        assert header in config, f"nginx 配置缺少安全响应头 {header}"

    assert "location = /health" in config
    assert r"return 200 'ok\n';" in config
    assert "HEALTHCHECK" in dockerfile
    assert "http://localhost/health" in dockerfile


def test_frontend_dockerignore_excludes_non_build_inputs() -> None:
    """构建上下文必须排除依赖缓存、测试产物与本地配置，避免污染镜像。"""
    lines = (FRONTEND_DIR / ".dockerignore").read_text(encoding="utf-8").splitlines()
    patterns = {
        line.strip().rstrip("/")
        for line in lines
        if line.strip() and not line.startswith("#")
    }

    for pattern in (
        "node_modules",
        "dist",
        ".git",
        "*.log",
        "test",
        "e2e",
        "playwright-report",
        "test-results",
        "coverage",
        "**/*.spec.ts",
        "**/*.test.ts",
        ".env*",
        "*.png",
        "演示截图",
    ):
        assert pattern in patterns, f"frontend/.dockerignore 缺少 {pattern}"
