#!/usr/bin/env python3
# packages/contracts/scripts/export_openapi.py
"""导出后端的 OpenAPI 3.1 契约到 ``packages/contracts/openapi.json``。

为什么要入库
============
后端是接口契约的唯一真源，但契约必须有仓库内的、可 diff 的落点：前端联调、外部
接入方、评审都应以同一个快照为准，而不是各自起服务看 ``/openapi.json``。P2 抽仓
后这个落点放在 ``packages/contracts``，与枚举 codegen 同属契约层。

生成规则
========
* 不依赖数据库连接：只 import ``app.main`` 的 FastAPI 实例并调用 ``app.openapi()``，
  不会触发 lifespan / ``init_db()``；
* ``sort_keys=True`` + 固定缩进，保证同一份代码生成同一份字节，方便 CI diff；
* 显式 ``ensure_ascii=False``，中文 summary/description 保持可读。

用法::

    python packages/contracts/scripts/export_openapi.py          # 写入默认位置
    python packages/contracts/scripts/export_openapi.py --check  # 只校验是否过期
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

DEFAULT_OUTPUT = REPO_ROOT / "packages" / "contracts" / "openapi.json"


def render() -> str:
    """返回序列化后的 OpenAPI 文档。"""
    from app.main import app  # noqa: PLC0415  (延后 import，避免 --help 时加载整个应用)

    schema = app.openapi()
    return json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="输出路径")
    parser.add_argument("--check", action="store_true", help="只校验，不写盘")
    args = parser.parse_args(argv)

    text = render()

    if args.check:
        if not args.output.is_file():
            print(f"契约文件不存在: {args.output}", file=sys.stderr)
            return 1
        if args.output.read_text(encoding="utf-8") != text:
            print(
                "OpenAPI 契约已过期：请运行 "
                "`python packages/contracts/scripts/export_openapi.py` 后提交。",
                file=sys.stderr,
            )
            return 1
        print("OpenAPI 契约一致")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    print(f"已写出 {args.output.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
