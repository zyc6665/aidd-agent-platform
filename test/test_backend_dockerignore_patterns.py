"""apps/api/.dockerignore 备份规则的匹配器级回归测试。

`**/*.bak*` 这类宽通配会把 `app/.bakery.py` 之类正常模块一起排除，导致镜像里缺文件。
这里按 docker 的匹配语义（`**` 可跨目录、`*`/`?`/`[..]` 不跨目录、不含 `/` 的规则
按文件名逐级匹配）实现一个最小匹配器，正反两面锁住备份规则的行为。
"""

import fnmatch
from pathlib import Path

DOCKERIGNORE = Path("apps/api/.dockerignore")


def _patterns() -> list[str]:
    lines = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
    return [
        line.strip().rstrip("/")
        for line in lines
        if line.strip() and not line.strip().startswith("#")
    ]


def _match_segments(pattern_parts: list[str], path_parts: list[str]) -> bool:
    if not pattern_parts:
        return not path_parts
    head, rest = pattern_parts[0], pattern_parts[1:]
    if head == "**":
        # `**` 匹配零个或多个目录层级
        return _match_segments(rest, path_parts) or (
            bool(path_parts) and _match_segments(pattern_parts, path_parts[1:])
        )
    if not path_parts:
        return False
    return fnmatch.fnmatchcase(path_parts[0], head) and _match_segments(rest, path_parts[1:])


def _matches(pattern: str, path: str) -> bool:
    if "/" not in pattern:
        # 不含 / 的规则按文件名逐级匹配（与 .gitignore / dockerignore 一致）
        return any(fnmatch.fnmatchcase(pattern, part) for part in path.split("/"))
    return _match_segments(pattern.split("/"), path.split("/"))


def _is_excluded(path: str) -> bool:
    return any(_matches(pattern, path) for pattern in _patterns() if not pattern.startswith("!"))


def test_backup_globs_still_exclude_real_backups() -> None:
    """备份文件无论落在仓库根还是子目录，都必须被排除出构建上下文。"""
    for path in (
        "db_secret.bak",
        "app/db_secret.bak",
        "app/db_secret.bak1",
        "app/settings.bak.sql",
        "scripts/tool.bak-20261201",
        ".env.bak-20261201",
    ):
        assert _is_excluded(path), f"{path} 是备份文件，必须被 .dockerignore 排除"


def test_backup_globs_do_not_swallow_normal_python_modules() -> None:
    """`app/.bakery.py` / `app/baker.py` 这类正常模块不能被备份规则误伤。"""
    for path in (
        "app/.bakery.py",
        "app/baker.py",
        "app/bake.py",
        "app/db_secret.py",
        "app/main.py",
        "app/models/user.py",
    ):
        assert not _is_excluded(path), f"{path} 不是备份文件，不应被排除"


def test_wide_backup_glob_is_gone() -> None:
    """退回到 `**/*.bak*` 会让上面的误伤立刻复现，显式锁死。"""
    patterns = _patterns()
    assert "**/*.bak*" not in patterns
    assert "*.bak*" not in patterns
