import ast
import re
import subprocess
import sys
from pathlib import Path

from packaging.requirements import Requirement


def _requirement_entries(path: str) -> dict[str, Requirement]:
    """解析 requirements 文件里的真实依赖项（跳过注释、空行与 -r 引用）。"""
    entries: dict[str, Requirement] = {}
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        requirement = Requirement(line)
        entries[requirement.name.lower()] = requirement
    return entries


def _dockerfile_stage_bodies(dockerfile: str) -> dict[str, str]:
    """把 Dockerfile 按 `FROM ... AS <stage>` 切成阶段，返回每个阶段自身的指令文本。"""
    stages: dict[str, list[str]] = {}
    current: str | None = None
    for line in dockerfile.splitlines():
        match = re.match(r"^FROM\s+\S+\s+AS\s+(\S+)\s*$", line, re.IGNORECASE)
        if match:
            current = match.group(1)
            stages[current] = []
            continue
        if current is not None:
            stages[current].append(line)
    return {name: "\n".join(body) for name, body in stages.items()}


def test_production_requirements_exclude_development_tools():
    requirements = Path("apps/api/requirements.txt").read_text(encoding="utf-8")

    for package in ("watchfiles", "flower", "pytest", "pytest-asyncio"):
        assert package not in requirements


def test_production_requirements_exclude_unused_libraries():
    requirements = Path("apps/api/requirements.txt").read_text(encoding="utf-8")

    # langgraph 的断言由 test/test_langgraph_dependency_surface.py 专职负责，这里不重复。
    # docker SDK 未被使用（执行器走 subprocess CLI）；passlib 未被使用（直接调用 bcrypt）；
    # websockets 由 uvicorn[standard] 自带。
    assert "docker==" not in requirements
    assert "passlib" not in requirements
    assert "websockets==" not in requirements


def test_production_requirements_pin_bcrypt_directly():
    requirements = Path("apps/api/requirements.txt").read_text(encoding="utf-8")

    assert re.search(r"^bcrypt==\d+\.\d+\.\d+$", requirements, re.MULTILINE)


def test_production_requirements_include_postgres_driver_used_by_compose():
    requirements = Path("apps/api/requirements.txt").read_text(encoding="utf-8")
    compose = Path("deploy/compose/docker-compose.prod.yml").read_text(encoding="utf-8")

    assert "postgresql+asyncpg://" in compose
    assert "asyncpg==" in requirements


def test_dockerfile_installs_profile_specific_requirements():
    dockerfile = Path("apps/api/Dockerfile").read_text(encoding="utf-8")

    assert "-r requirements-dev.txt" in dockerfile
    assert "--find-links=/wheels -r requirements.txt" in dockerfile


def test_dockerfile_separates_production_and_development_wheels():
    """生产镜像只能拿到 builder-prod 的 wheels，开发依赖不得混入。

    按阶段核对而不是全文搜字符串——否则把两个 --wheel-dir 命令互换阶段也能通过。
    """
    dockerfile = Path("apps/api/Dockerfile").read_text(encoding="utf-8")
    stages = _dockerfile_stage_bodies(dockerfile)

    assert "builder-prod" in stages and "builder-dev" in stages
    prod_wheel_cmd = "--wheel-dir /wheels -r requirements.txt"
    dev_wheel_cmd = "--wheel-dir /wheels -r requirements-dev.txt"

    assert prod_wheel_cmd in stages["builder-prod"], "builder-prod 必须只编译生产依赖"
    assert "requirements-dev.txt" not in stages["builder-prod"], (
        "builder-prod 阶段不得出现 requirements-dev.txt"
    )
    assert dev_wheel_cmd in stages["builder-dev"], "builder-dev 必须编译开发依赖"
    assert "COPY --from=builder-prod /wheels /wheels" in dockerfile
    assert "COPY --from=builder-dev /wheels /wheels" in dockerfile


def test_dockerfile_does_not_upgrade_pip_at_build_time():
    """离线/私有源环境下构建期 `pip install --upgrade pip` 极易触网失败。"""
    dockerfile = Path("apps/api/Dockerfile").read_text(encoding="utf-8")

    assert "pip install --upgrade pip" not in dockerfile


def test_production_dockerfile_drops_unused_ssh_packages():
    dockerfile = Path("apps/api/Dockerfile").read_text(encoding="utf-8")
    production_stage = dockerfile.split("FROM python:3.11-slim AS production", 1)[1]

    assert "openssh-client" not in production_stage
    assert "sshpass" not in production_stage
    assert "curl" in production_stage
    assert "openbabel" in production_stage


def test_backend_dockerignore_excludes_backups_and_debug_scripts():
    lines = Path("apps/api/.dockerignore").read_text(encoding="utf-8").splitlines()
    patterns = {
        line.strip().rstrip("/")
        for line in lines
        if line.strip() and not line.startswith("#")
    }

    # 备份规则按后缀逐类列举（行为见 test_backend_dockerignore_patterns.py），
    # 不再使用会误伤 app/.bakery.py 的 **/*.bak* 宽通配。
    assert "**/*.bak" in patterns
    assert "**/*.bak[0-9]*" in patterns
    assert "**/*.bak-*" in patterns
    assert ".tmp_mw.env" in patterns
    assert "_*.py" in patterns
    assert "tests" in patterns


def test_development_requirements_include_requests_for_e2e_script():
    """scripts/e2e_model_task.py 直接 import requests，开发依赖必须显式且可解析地声明。"""
    entries = _requirement_entries("apps/api/requirements-dev.txt")
    assert "requests" in entries, "requirements-dev.txt 必须显式声明 requests"
    # 必须是固定版本，避免漂移（当前受 CVE 影响的版本见 #303，升级需内网源先出包）
    request_entry = entries["requests"]
    assert request_entry.specifier and all(
        spec.operator == "==" for spec in request_entry.specifier
    ), f"requests 必须固定版本，实际为 {request_entry.specifier or '<未固定>'}"

    # 脚本确实 import 了 requests（改成只读注释不会让本断言变绿）
    tree = ast.parse(Path("scripts/e2e_model_task.py").read_text(encoding="utf-8"))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "requests" in imported, "scripts/e2e_model_task.py 应直接 import requests"


def test_e2e_script_help_runs_with_development_requirements():
    """实际执行脚本 --help：依赖装不全（如缺 requests）时会直接失败，而不是靠字面量蒙混。"""
    result = subprocess.run(
        [sys.executable, "scripts/e2e_model_task.py", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "--tool" in result.stdout


def test_development_requirements_do_not_pin_watchfiles_separately():
    """watchfiles 由生产侧 uvicorn[standard] 带入，开发侧不得再单独锁一个版本（#303）。"""
    production = _requirement_entries("apps/api/requirements.txt")
    development = _requirement_entries("apps/api/requirements-dev.txt")

    assert "watchfiles" not in development, (
        "requirements-dev.txt 不应单独锁定 watchfiles，否则会与生产侧解析版本分叉"
    )
    assert "watchfiles" not in production
    assert any(
        "uvicorn" == name and "standard" in str(entry.extras)
        for name, entry in production.items()
    ), "watchfiles 的唯一来源应是生产侧的 uvicorn[standard]"
