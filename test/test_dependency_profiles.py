import re
from pathlib import Path


def test_production_requirements_exclude_development_tools():
    requirements = Path("backend/requirements.txt").read_text(encoding="utf-8")

    for package in ("watchfiles", "flower", "pytest", "pytest-asyncio"):
        assert package not in requirements


def test_production_requirements_exclude_unused_libraries():
    requirements = Path("backend/requirements.txt").read_text(encoding="utf-8")

    # langgraph 全仓无 import；docker SDK 未被使用（执行器走 subprocess CLI）；
    # passlib 未被使用（password.py 直接调用 bcrypt）；websockets 由 uvicorn[standard] 自带。
    assert "langgraph" not in requirements
    assert "docker==" not in requirements
    assert "passlib" not in requirements
    assert "websockets==" not in requirements


def test_production_requirements_pin_bcrypt_directly():
    requirements = Path("backend/requirements.txt").read_text(encoding="utf-8")

    assert re.search(r"^bcrypt==\d+\.\d+\.\d+$", requirements, re.MULTILINE)


def test_production_requirements_include_postgres_driver_used_by_compose():
    requirements = Path("backend/requirements.txt").read_text(encoding="utf-8")
    compose = Path("deploy/compose/docker-compose.prod.yml").read_text(encoding="utf-8")

    assert "postgresql+asyncpg://" in compose
    assert "asyncpg==" in requirements


def test_dockerfile_installs_profile_specific_requirements():
    dockerfile = Path("backend/Dockerfile").read_text(encoding="utf-8")

    assert "-r requirements-dev.txt" in dockerfile
    assert "--find-links=/wheels -r requirements.txt" in dockerfile


def test_dockerfile_separates_production_and_development_wheels():
    """生产镜像只能拿到 builder-prod 的 wheels，开发依赖不得混入。"""
    dockerfile = Path("backend/Dockerfile").read_text(encoding="utf-8")

    assert "AS builder-prod" in dockerfile
    assert "AS builder-dev" in dockerfile
    assert "--wheel-dir /wheels -r requirements.txt" in dockerfile
    assert "--wheel-dir /wheels -r requirements-dev.txt" in dockerfile
    assert "COPY --from=builder-prod /wheels /wheels" in dockerfile
    assert "COPY --from=builder-dev /wheels /wheels" in dockerfile


def test_dockerfile_does_not_upgrade_pip_at_build_time():
    """离线/私有源环境下构建期 `pip install --upgrade pip` 极易触网失败。"""
    dockerfile = Path("backend/Dockerfile").read_text(encoding="utf-8")

    assert "pip install --upgrade pip" not in dockerfile


def test_production_dockerfile_drops_unused_ssh_packages():
    dockerfile = Path("backend/Dockerfile").read_text(encoding="utf-8")
    production_stage = dockerfile.split("FROM python:3.11-slim AS production", 1)[1]

    assert "openssh-client" not in production_stage
    assert "sshpass" not in production_stage
    assert "curl" in production_stage
    assert "openbabel" in production_stage


def test_backend_dockerignore_excludes_backups_and_debug_scripts():
    lines = Path("backend/.dockerignore").read_text(encoding="utf-8").splitlines()
    patterns = {
        line.strip().rstrip("/")
        for line in lines
        if line.strip() and not line.startswith("#")
    }

    assert "**/*.bak*" in patterns
    assert ".tmp_mw.env" in patterns
    assert "_*.py" in patterns
    assert "tests" in patterns


def test_development_requirements_include_requests_for_e2e_script():
    """scripts/e2e_model_task.py 直接 import requests，开发依赖必须显式声明。"""
    requirements = Path("backend/requirements-dev.txt").read_text(encoding="utf-8")

    assert "requests==2.32.3" in requirements
