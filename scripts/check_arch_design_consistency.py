#!/usr/bin/env python3
"""AIDD v2.0 架构设计工程包 —— 一致性校验。

用途：把「设计文档 / 计划 / 契约 / 示例」之间最容易漂移的几处做成机器校验，
避免 openapi 与 API.csv 操作数不一致、示例不符合 schema、阶段包缺失。

默认模式始终校验仓库内契约目录 ``packages/contracts/arch-v2``；若
``docs/新版架构方案/AIDD_三阶段完整工程包_v2.0.zip`` 存在则额外校验，缺少外部
工程包不会跳过仓库契约。

对每个工程包 zip（或已解压目录）检查：
  1. 必需文件齐全：01_design/00_总体架构与实施决策.md、02_plan/Tasks.csv
     与 Capacity.csv、03_contracts/openapi.json 与 API.csv。
     完整包还需 01_design 的 00~06 全部设计与 06_stage_packages 三个阶段包。
  2. openapi.json 合法，其「方法+路径」操作集合与 API.csv 完全一致。
  3. 03_contracts 下每个 *.schema.json 先通过
     ``jsonschema.Draft202012Validator.check_schema`` 元校验（含未被示例引用的
     schema），再校验每个 *.example.json 能通过对应 schema 校验
     （无同名 schema 时，feedback-* 三例统一用 feedback.schema.json）。
  4. 试点包（含 08_pilot）额外校验其内部 openapi.json 与 API.csv 一致。

显式 ``--package`` 路径不存在时直接报错并返回非 0；``--all`` 校验目录下全部 zip，
若无 zip 则以 skip 退出（返回 0）。

用法：
  python scripts/check_arch_design_consistency.py            # 仓库契约 + 可选外部完整包
  python scripts/check_arch_design_consistency.py --all      # 目录内全部 zip
  python scripts/check_arch_design_consistency.py --package <zip|dir>
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import zipfile
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parents[1] / "docs" / "新版架构方案"
DEFAULT_PKG = DEFAULT_DIR / "AIDD_三阶段完整工程包_v2.0.zip"
REPO_CONTRACTS_DIR = Path(__file__).resolve().parents[1] / "packages" / "contracts" / "arch-v2"

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _parse_zip_member(zf: zipfile.ZipFile, name: str) -> bytes:
    return zf.read(name)


def _resolve_member(zf: zipfile.ZipFile, base: str) -> Path | None:
    """在 zip 中定位成员，返回一个可 read 的代理用 name（用 zf.read）。"""
    return base if base in zf.namelist() else None


def _api_rows(raw: bytes) -> list[dict]:
    text = raw.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def _method_path_keys(rows: list[dict]) -> set[tuple[str, str]]:
    keys = set()
    for r in rows:
        # 兼容中英文表头
        method = r.get("方法") or r.get("method") or r.get("Method")
        path = r.get("路径") or r.get("path") or r.get("Path")
        if method and path:
            keys.add((method.strip().upper(), path.strip()))
    return keys


def _openapi_keys(raw: bytes) -> tuple[set[tuple[str, str]], int]:
    spec = json.loads(raw.decode("utf-8"))
    paths = spec.get("paths", {})
    keys = set()
    for p, item in paths.items():
        if not isinstance(item, dict):
            continue
        for m in item.keys():
            if m.lower() in HTTP_METHODS:
                keys.add((m.upper(), p))
    return keys, len(paths)


def _validate_examples(zf: zipfile.ZipFile, contract_dir: str, errors: list[str]) -> int:
    try:
        import jsonschema
    except Exception as exc:  # pragma: no cover
        errors.append(f"无法导入 jsonschema，跳过示例校验：{exc}")
        return 0

    names = zf.namelist()
    # 先对契约目录下全部 schema 文件做元校验（包含未被示例引用的 schema）。
    schema_names = sorted(
        n for n in names if n.startswith(contract_dir) and n.endswith(".schema.json")
    )
    parsed_schemas: dict[str, dict] = {}
    for schema_name in schema_names:
        try:
            schema = json.loads(zf.read(schema_name).decode("utf-8-sig"))
        except Exception as exc:
            errors.append(f"schema 解析失败：{schema_name} ({exc})")
            continue
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.SchemaError as exc:  # type: ignore[attr-defined]
            errors.append(f"schema 不合法：{schema_name}: {exc.message}")
            continue
        parsed_schemas[schema_name] = schema

    examples = [n for n in names if n.startswith(contract_dir) and n.endswith(".example.json")]
    validated = 0
    for ex in examples:
        stem = ex[: -len(".example.json")]
        schema_name = stem + ".schema.json"
        if schema_name not in names:
            # feedback 系列共用 feedback.schema.json
            base = os.path.basename(stem)
            if base.startswith("feedback"):
                cand = os.path.join(contract_dir, "feedback.schema.json")
                schema_name = cand if cand in names else ""
            else:
                schema_name = ""
        if not schema_name:
            errors.append(f"示例缺少 schema：{ex}")
            continue
        schema = parsed_schemas.get(schema_name)
        if schema is None:
            # schema 不合法或解析失败，错误已在前一步记录，不重复报错。
            continue
        try:
            instance = json.loads(zf.read(ex).decode("utf-8-sig"))
            jsonschema.Draft202012Validator(schema).validate(instance)
            validated += 1
        except jsonschema.ValidationError as exc:  # type: ignore[attr-defined]
            errors.append(f"示例不符合 schema：{ex} -> {schema_name}: {exc.message}")
        except Exception as exc:
            errors.append(f"示例/schema 解析失败：{ex} ({exc})")
    return validated


def check_zip(zip_path: Path) -> tuple[bool, list[str], list[str]]:
    notes: list[str] = []
    errors: list[str] = []
    if not zip_path.exists():
        return False, notes, [f"包不存在：{zip_path}"]

    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        is_complete = "AIDD_三阶段完整" in zip_path.name
        is_pilot = any(n.startswith("08_pilot/") for n in names)

        # 1. 必需文件
        design = sorted(n for n in names if n.startswith("01_design/") and n.endswith(".md"))
        if "01_design/00_总体架构与实施决策.md" not in names:
            errors.append("缺少 01_design/00_总体架构与实施决策.md")
        if is_complete and len(design) < 7:
            errors.append(f"完整包设计分册不足（找到 {len(design)} 篇，应含 00~06 共 7 篇）")
        for req in ("02_plan/Tasks.csv", "02_plan/Capacity.csv",
                    "03_contracts/openapi.json", "03_contracts/API.csv"):
            if req not in names:
                errors.append(f"缺少 {req}")
        if is_complete:
            stage_zips = [n for n in names if n.startswith("06_stage_packages/") and n.endswith(".zip")]
            if len(stage_zips) != 3:
                errors.append(f"完整包 06_stage_packages 阶段包数量异常：{len(stage_zips)}（应 3）")
            else:
                notes.append(f"06_stage_packages 含 {len(stage_zips)} 个阶段包")

        # 2. openapi 与 API.csv 一致
        if "03_contracts/openapi.json" in names and "03_contracts/API.csv" in names:
            try:
                oa_keys, n_paths = _openapi_keys(zf.read("03_contracts/openapi.json"))
                csv_keys = _method_path_keys(_api_rows(zf.read("03_contracts/API.csv")))
                notes.append(f"openapi: {n_paths} 路径 / {len(oa_keys)} 操作；API.csv: {len(csv_keys)} 行")
                if oa_keys != csv_keys:
                    only_oa = oa_keys - csv_keys
                    only_csv = csv_keys - oa_keys
                    errors.append(
                        f"openapi 与 API.csv 操作不一致：openapi独有{len(only_oa)} / csv独有{len(only_csv)}；"
                        f"样例 {list(only_oa)[:3]} | {list(only_csv)[:3]}"
                    )
            except Exception as exc:
                errors.append(f"openapi/API.csv 解析失败：{exc}")

        # 3. 示例校验
        n_val = _validate_examples(zf, "03_contracts/", errors)
        notes.append(f"03_contracts 示例通过 schema 校验：{n_val} 个")

        # 4. 试点包单独契约
        if is_pilot:
            if "08_pilot/openapi.json" in names and "08_pilot/API.csv" in names:
                try:
                    oa_keys, n_paths = _openapi_keys(zf.read("08_pilot/openapi.json"))
                    csv_keys = _method_path_keys(_api_rows(zf.read("08_pilot/API.csv")))
                    notes.append(f"08_pilot openapi: {n_paths} 路径 / {len(oa_keys)} 操作；API.csv: {len(csv_keys)} 行")
                    if oa_keys != csv_keys:
                        errors.append(f"08_pilot openapi 与 API.csv 操作不一致：openapi独有{len(oa_keys-csv_keys)} / csv独有{len(csv_keys-oa_keys)}")
                except Exception as exc:
                    errors.append(f"08_pilot openapi/API.csv 解析失败：{exc}")
            n_pv = _validate_examples(zf, "08_pilot/", errors)
            notes.append(f"08_pilot 示例通过 schema 校验：{n_pv} 个")

    return (len(errors) == 0), notes, errors


def check_dir_as_pkg(path: Path) -> tuple[bool, list[str], list[str]]:
    """把已解压目录（或 packages/contracts/arch-v2）校验：操作一致 + 示例校验 + manifest。"""
    notes: list[str] = []
    errors: list[str] = []
    cdir = path if (path / "openapi.json").exists() else path / "03_contracts"
    oa_path, csv_path = cdir / "openapi.json", cdir / "API.csv"
    if not oa_path.exists():
        return False, notes, [f"目录缺少 openapi.json：{cdir}"]
    if not csv_path.exists():
        return False, notes, [f"目录缺少 API.csv：{cdir}"]

    oa_keys: set[tuple[str, str]] = set()
    try:
        oa_keys, n_paths = _openapi_keys(oa_path.read_bytes())
        csv_keys = _method_path_keys(_api_rows(csv_path.read_bytes()))
        notes.append(f"openapi: {n_paths} 路径 / {len(oa_keys)} 操作；API.csv: {len(csv_keys)} 行")
        if oa_keys != csv_keys:
            errors.append(
                f"openapi 与 API.csv 操作不一致：openapi独有{len(oa_keys-csv_keys)} / csv独有{len(csv_keys-oa_keys)}"
            )
    except Exception as exc:
        errors.append(f"openapi/API.csv 解析失败：{exc}")

    # 示例 ↔ schema
    try:
        import jsonschema
    except Exception as exc:  # pragma: no cover
        errors.append(f"无法导入 jsonschema：{exc}")
    else:
        schema_files = {p.name: p for p in cdir.glob("*.schema.json")}
        # 先对全部 schema 文件做元校验（包含未被示例引用的 schema）。
        parsed_schemas: dict[str, dict] = {}
        for schema_name, sp in sorted(schema_files.items()):
            try:
                schema = json.loads(sp.read_bytes().decode("utf-8-sig"))
            except Exception as exc:
                errors.append(f"schema 解析失败：{schema_name} ({exc})")
                continue
            try:
                jsonschema.Draft202012Validator.check_schema(schema)
            except jsonschema.SchemaError as exc:  # type: ignore[attr-defined]
                errors.append(f"schema 不合法：{schema_name}: {exc.message}")
                continue
            parsed_schemas[schema_name] = schema

        validated = 0
        for ex in sorted(cdir.glob("*.example.json")):
            stem = ex.name[: -len(".example.json")]
            schema_name = stem + ".schema.json"
            if schema_name not in schema_files and stem.startswith("feedback"):
                schema_name = "feedback.schema.json"
            if schema_name not in schema_files:
                errors.append(f"示例缺少 schema：{ex.name}")
                continue
            schema = parsed_schemas.get(schema_name)
            if schema is None:
                # schema 不合法或解析失败，错误已在前一步记录，不重复报错。
                continue
            try:
                jsonschema.Draft202012Validator(schema).validate(
                    json.loads(ex.read_bytes().decode("utf-8-sig"))
                )
                validated += 1
            except Exception as exc:
                msg = getattr(exc, "message", str(exc))
                errors.append(f"示例不符合 schema：{ex.name} -> {schema_name}: {msg}")
        notes.append(f"示例通过 schema 校验：{validated} 个")

    # manifest 与 openapi 计数一致
    mf = cdir / "manifest.json"
    if mf.exists():
        try:
            manifest = json.loads(mf.read_text(encoding="utf-8"))
            exp_ops = manifest.get("expected_operation_count")
            exp_paths = manifest.get("expected_path_count")
            if exp_ops is not None and len(oa_keys) != exp_ops:
                errors.append(f"manifest expected_operation_count={exp_ops} 与实际 {len(oa_keys)} 不一致")
            if exp_paths is not None:
                spec_paths = len(json.loads(oa_path.read_bytes().decode("utf-8")).get("paths", {}))
                if spec_paths != exp_paths:
                    errors.append(f"manifest expected_path_count={exp_paths} 与实际 {spec_paths} 不一致")
            notes.append("manifest 校验完成")
        except Exception as exc:
            errors.append(f"manifest 解析失败：{exc}")

    return (len(errors) == 0), notes, errors


def _iter_targets(args) -> list[Path]:
    if args.package:
        return [Path(args.package)]
    if args.all:
        return sorted(DEFAULT_DIR.glob("*.zip"))
    # 默认模式：仓库内契约目录必检；外部工程包存在时才附带校验。
    targets = [REPO_CONTRACTS_DIR]
    if DEFAULT_PKG.exists():
        targets.append(DEFAULT_PKG)
    return targets


def main() -> int:
    ap = argparse.ArgumentParser(description="AIDD v2.0 架构设计工程包一致性校验")
    ap.add_argument("--package", help="指定一个 zip 或解压目录")
    ap.add_argument("--all", action="store_true", help="校验 docs/新版架构方案 下全部 zip")
    args = ap.parse_args()

    targets = _iter_targets(args)
    if args.package and not targets[0].exists():
        print(f"[ERROR] 指定的工程包不存在：{targets[0]}")
        return 1
    if not targets:
        print(f"[SKIP] 未找到可校验的工程包（{DEFAULT_DIR} 下无 zip）；跳过一致性校验。")
        return 0

    print("=" * 60)
    print("AIDD v2.0 架构设计工程包一致性校验")
    print("=" * 60)
    total_fail = 0
    for t in targets:
        print(f"\n--- {t.name} ---")
        if not t.exists():
            print("  ✗ 不存在")
            total_fail += 1
            continue
        if t.is_dir():
            ok, notes, errors = check_dir_as_pkg(t)
        else:
            ok, notes, errors = check_zip(t)
        for n in notes:
            print(f"  · {n}")
        for e in errors:
            print(f"  ✗ {e}")
        print(f"  结果: {'PASS' if ok else 'FAIL'}")
        if not ok:
            total_fail += 1

    print("\n" + "=" * 60)
    print(f"总结果: {'PASSED' if total_fail == 0 else f'FAILED（{total_fail} 个包）'}")
    return 0 if total_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
