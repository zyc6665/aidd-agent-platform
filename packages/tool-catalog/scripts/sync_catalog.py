#!/usr/bin/env python3
# packages/tool-catalog/scripts/sync_catalog.py
"""把工具目录同步成后端镜像内的副本。

后端镜像的构建上下文是 ``apps/api``，读不到 ``packages/tool-catalog``。所以目录源文件
（本包的 ``catalog.yaml``）需要复制一份到 ``apps/api/app/data/tool_catalog.yaml`` 随镜像
打包。本脚本负责复制与校验，``test/test_tool_catalog_parity.py`` 在 CI 里跑 ``--check``。

用法::

    python packages/tool-catalog/scripts/sync_catalog.py          # 写入副本
    python packages/tool-catalog/scripts/sync_catalog.py --check  # 只校验（CI/测试）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE = REPO_ROOT / "packages" / "tool-catalog" / "catalog.yaml"
TARGET = REPO_ROOT / "apps" / "api" / "app" / "data" / "tool_catalog.yaml"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验副本是否与源文件一致，不写盘",
    )
    args = parser.parse_args(argv)

    if not SOURCE.is_file():
        print(f"源文件不存在: {SOURCE}", file=sys.stderr)
        return 2

    payload = SOURCE.read_bytes()

    if args.check:
        if not TARGET.is_file():
            print(f"镜像副本不存在: {TARGET}（请运行本脚本生成）", file=sys.stderr)
            return 1
        if TARGET.read_bytes() != payload:
            print(
                "镜像副本已过期：请运行 python packages/tool-catalog/scripts/sync_catalog.py",
                file=sys.stderr,
            )
            return 1
        print("工具目录副本一致")
        return 0

    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_bytes(payload)
    print(f"已同步 {SOURCE.relative_to(REPO_ROOT)} -> {TARGET.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
