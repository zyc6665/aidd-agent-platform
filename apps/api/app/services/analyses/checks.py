"""隔离分析输出校验（Phase C / 设计 §3.1 DD08）。

程序不能自行宣告通过；输出先入隔离暂存区，由独立服务检查：

- 文件类型、大小与路径（禁止越界/符号链接逃逸）；
- 输出 Schema、行键覆盖、数值范围与已知答案；
- 意外额外文件。

异常产物必须隔离（quarantined），不得进入建议或证据集。
"""

from __future__ import annotations

import csv
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: 输出校验项机器码。
CHECK_FILE_TYPE = "file_type"
CHECK_FILE_SIZE = "file_size"
CHECK_PATH = "path"
CHECK_OUTPUT_SCHEMA = "output_schema"
CHECK_ROW_KEY_COVERAGE = "row_key_coverage"
CHECK_NUMERIC_RANGE = "numeric_range"
CHECK_KNOWN_ANSWER = "known_answer"
CHECK_UNEXPECTED_FILES = "unexpected_files"
OUTPUT_CHECKS: tuple[str, ...] = (
    CHECK_FILE_TYPE,
    CHECK_FILE_SIZE,
    CHECK_PATH,
    CHECK_OUTPUT_SCHEMA,
    CHECK_ROW_KEY_COVERAGE,
    CHECK_NUMERIC_RANGE,
    CHECK_KNOWN_ANSWER,
    CHECK_UNEXPECTED_FILES,
)

#: 异常产物处理策略常量。
ABNORMAL_OUTPUT_ALLOWED_IN_RECOMMENDATION = False
PROGRAM_SELF_DECLARATION_TRUSTED = False
QUARANTINE_ON_FAILURE = True

DEFAULT_ALLOWED_EXTENSIONS: tuple[str, ...] = (
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".txt",
    ".yaml",
    ".yml",
)
DEFAULT_MAX_PARSE_BYTES = 5_000_000
DEFAULT_ROW_KEY_FIELD = "row_key"
DEFAULT_NUMERIC_TOLERANCE = 1e-6
MAX_DETAIL_ITEMS = 20


class OutputCheckError(RuntimeError):
    """输出校验失败；异常产物必须隔离，不得进入建议。"""

    def __init__(self, failures: Sequence[str] = ()) -> None:
        super().__init__("output check failed")
        self.failures = tuple(failures)


@dataclass(frozen=True, slots=True)
class CheckResult:
    """一次输出检查的结论与失败项列表。"""

    passed: bool
    checks: tuple[str, ...] = OUTPUT_CHECKS
    failures: tuple[str, ...] = ()
    quarantine: bool = False
    detail: Mapping[str, Any] | None = None

    @property
    def usable(self) -> bool:
        """仅当所有检查通过且未隔离时才可作为合格产物。"""
        return self.passed and not self.failures and not self.quarantine


def _result(failures: Sequence[str], detail: Mapping[str, Any] | None = None) -> CheckResult:
    unique = set(failures)
    ordered = tuple(code for code in OUTPUT_CHECKS if code in unique)
    quarantine = bool(ordered) and QUARANTINE_ON_FAILURE
    return CheckResult(
        passed=not ordered,
        checks=OUTPUT_CHECKS,
        failures=ordered,
        quarantine=quarantine,
        detail=dict(detail) if detail else None,
    )


def _parse_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _parse_rows(path: Path, suffix: str, max_parse_bytes: int) -> tuple[list[dict[str, Any]] | None, str | None]:
    """解析可读的表格/JSON 输出为行记录；不可解析时返回原因。"""
    try:
        if path.stat().st_size > max_parse_bytes:
            return None, "parse_too_large"
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"parse_error:{exc.__class__.__name__}"

    if suffix in {".json", ".jsonl"}:
        records: list[dict[str, Any]] = []
        if suffix == ".json":
            try:
                payload = json.loads(text)
            except ValueError:
                return None, "json_parse_error"
            if isinstance(payload, list):
                items = payload
            elif isinstance(payload, Mapping):
                items = [payload]
            else:
                return None, "json_not_record_list"
        else:
            items = []
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    items.append(json.loads(line))
                except ValueError:
                    return None, "jsonl_parse_error"
        for item in items:
            if not isinstance(item, Mapping):
                return None, "json_not_record_list"
            records.append(dict(item))
        return records, None

    if suffix in {".csv", ".tsv"}:
        delimiter = "\t" if suffix == ".tsv" else ","
        try:
            reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
            if reader.fieldnames is None:
                return None, "csv_missing_header"
            return [dict(row) for row in reader], None
        except csv.Error:
            return None, "csv_parse_error"

    return None, "unparseable_type"


def _values_equal(observed: Any, expected: Any, tolerance: float) -> bool:
    left = _parse_number(observed)
    right = _parse_number(expected)
    if left is not None and right is not None:
        return abs(left - right) <= tolerance
    return str(observed).strip() == str(expected).strip()


class OutputChecker:
    """输出检查器：逐项检查路径/类型/大小/Schema/覆盖/范围/已知答案。"""

    async def check(
        self,
        *,
        output_refs: Sequence[str],
        output_schema_ref: str,
        expected_row_keys: Sequence[str] = (),
        known_answers: Sequence[Mapping[str, Any]] = (),
        policy: Mapping[str, Any] | None = None,
    ) -> CheckResult:
        """检查隔离输出并返回 CheckResult；失败时输出必须隔离。"""
        policy_map: dict[str, Any] = dict(policy or {})
        failures: list[str] = []
        detail: dict[str, Any] = {}

        refs = [str(ref).strip() for ref in output_refs if str(ref).strip()]
        if not refs:
            return _result([CHECK_OUTPUT_SCHEMA], {"error": "no_output_refs"})

        raw_exts = policy_map.get("allowed_extensions", DEFAULT_ALLOWED_EXTENSIONS)
        allowed_exts = {
            str(ext).lower() if str(ext).startswith(".") else f".{str(ext).lower()}"
            for ext in raw_exts
        }
        root_raw = (
            policy_map.get("workspace_root")
            or policy_map.get("sandbox_root")
            or policy_map.get("root")
        )
        root = Path(str(root_raw)).resolve() if root_raw else None
        max_bytes = policy_map.get("max_bytes")
        max_bytes_int = int(max_bytes) if isinstance(max_bytes, (int, float)) and max_bytes >= 0 else None
        parse_limit = policy_map.get("parse_max_bytes", DEFAULT_MAX_PARSE_BYTES)
        max_parse_bytes = int(parse_limit) if isinstance(parse_limit, (int, float)) and parse_limit > 0 else DEFAULT_MAX_PARSE_BYTES
        row_key_field = str(policy_map.get("row_key_field") or DEFAULT_ROW_KEY_FIELD)
        tolerance_raw = policy_map.get("numeric_tolerance", DEFAULT_NUMERIC_TOLERANCE)
        tolerance = float(tolerance_raw) if isinstance(tolerance_raw, (int, float)) else DEFAULT_NUMERIC_TOLERANCE

        parsed_rows: list[dict[str, Any]] = []
        parse_errors: dict[str, str] = {}
        path_issues: list[str] = []

        for ref in refs:
            path = Path(ref)
            if ".." in path.parts:
                path_issues.append(f"parent_traversal:{ref}")
                failures.append(CHECK_PATH)
                continue
            if path.is_symlink():
                path_issues.append(f"symlink:{ref}")
                failures.append(CHECK_PATH)
                continue
            resolved = path.resolve(strict=False)
            if root is not None and resolved != root and root not in resolved.parents:
                path_issues.append(f"outside_root:{ref}")
                failures.append(CHECK_PATH)
                continue
            suffix = path.suffix.lower()
            if suffix not in allowed_exts:
                failures.append(CHECK_FILE_TYPE)
                detail.setdefault("bad_file_types", []).append(f"{ref}({suffix or 'none'})")
            if not resolved.is_file():
                path_issues.append(f"missing_or_not_file:{ref}")
                failures.append(CHECK_PATH)
                continue
            if max_bytes_int is not None:
                size = path.stat().st_size
                if size > max_bytes_int:
                    failures.append(CHECK_FILE_SIZE)
                    detail.setdefault("oversized_files", []).append(f"{ref}({size}>{max_bytes_int})")
            rows, parse_error = _parse_rows(path, suffix, max_parse_bytes)
            if rows is None:
                parse_errors[ref] = parse_error or "parse_error"
            else:
                parsed_rows.extend(rows)

        detail["path_issues"] = path_issues[:MAX_DETAIL_ITEMS]
        if parse_errors:
            detail["unparsed_files"] = dict(list(parse_errors.items())[:MAX_DETAIL_ITEMS])

        expected_files = policy_map.get("expected_files")
        if expected_files is not None:
            expected_names = {str(item).strip() for item in expected_files if str(item).strip()}
            expected_basenames = {Path(item).name for item in expected_names}
            extras = [
                ref for ref in refs
                if ref not in expected_names and Path(ref).name not in expected_basenames
            ]
            if extras:
                failures.append(CHECK_UNEXPECTED_FILES)
                detail["unexpected_files"] = extras[:MAX_DETAIL_ITEMS]

        schema_ref = str(output_schema_ref or "").strip()
        schemas = policy_map.get("schemas")
        if not schema_ref:
            failures.append(CHECK_OUTPUT_SCHEMA)
        elif isinstance(schemas, Mapping) and schema_ref in schemas:
            schema_def = schemas[schema_ref]
            required_columns: tuple[str, ...] = ()
            if isinstance(schema_def, Mapping):
                raw_columns = schema_def.get("required_columns") or schema_def.get("columns") or ()
                required_columns = tuple(str(col) for col in raw_columns if str(col).strip())
            if required_columns:
                if not parsed_rows:
                    failures.append(CHECK_OUTPUT_SCHEMA)
                    detail["schema_missing_rows"] = True
                else:
                    missing_cols: set[str] = set()
                    for row in parsed_rows:
                        for col in required_columns:
                            if col not in row:
                                missing_cols.add(col)
                    if missing_cols:
                        failures.append(CHECK_OUTPUT_SCHEMA)
                        detail["missing_columns"] = sorted(missing_cols)[:MAX_DETAIL_ITEMS]

        expected_keys = {str(key).strip() for key in expected_row_keys if str(key).strip()}
        if expected_keys:
            observed_keys = {
                str(row.get(row_key_field)).strip()
                for row in parsed_rows
                if row.get(row_key_field) is not None and str(row.get(row_key_field)).strip()
            }
            missing_keys = sorted(expected_keys - observed_keys)
            if missing_keys or parse_errors:
                failures.append(CHECK_ROW_KEY_COVERAGE)
                detail["missing_row_keys"] = missing_keys[:MAX_DETAIL_ITEMS]
                if parse_errors:
                    detail["row_key_coverage_unverified_files"] = list(parse_errors)[:MAX_DETAIL_ITEMS]

        numeric_ranges = policy_map.get("numeric_ranges")
        if isinstance(numeric_ranges, Mapping) and parsed_rows:
            violations: list[str] = []
            for col, bounds in numeric_ranges.items():
                if not isinstance(bounds, Mapping):
                    continue
                low = _parse_number(bounds.get("min")) if "min" in bounds else None
                high = _parse_number(bounds.get("max")) if "max" in bounds else None
                for index, row in enumerate(parsed_rows):
                    if col not in row or str(row.get(col) or "").strip() == "":
                        continue
                    number = _parse_number(row.get(col))
                    if number is None:
                        violations.append(f"row{index}:{col}=non_numeric")
                        continue
                    if low is not None and number < low:
                        violations.append(f"row{index}:{col}={number}<{low}")
                    elif high is not None and number > high:
                        violations.append(f"row{index}:{col}={number}>{high}")
                    if len(violations) >= MAX_DETAIL_ITEMS:
                        break
            if violations:
                failures.append(CHECK_NUMERIC_RANGE)
                detail["numeric_range_violations"] = violations[:MAX_DETAIL_ITEMS]

        if known_answers:
            row_index: dict[str, list[dict[str, Any]]] = {}
            for row in parsed_rows:
                key_val = row.get(row_key_field)
                if key_val is None:
                    continue
                row_index.setdefault(str(key_val).strip(), []).append(row)
            mismatches: list[str] = []
            for answer_index, answer in enumerate(known_answers):
                if not isinstance(answer, Mapping):
                    mismatches.append(f"answer{answer_index}:malformed")
                    continue
                key = str(answer.get("row_key") or "").strip()
                field = str(answer.get("field") or answer.get("metric") or answer.get("column") or "").strip()
                if "expected" in answer:
                    expected_value = answer.get("expected")
                elif "value" in answer:
                    expected_value = answer.get("value")
                else:
                    expected_value = None
                if not key or not field or expected_value is None:
                    mismatches.append(f"answer{answer_index}:malformed")
                    continue
                candidates = row_index.get(key, [])
                if not candidates:
                    mismatches.append(f"answer{answer_index}:row_key_not_found:{key}")
                    continue
                if not any(
                    field in row and _values_equal(row.get(field), expected_value, tolerance)
                    for row in candidates
                ):
                    observed_values = [row.get(field) for row in candidates]
                    mismatches.append(
                        f"answer{answer_index}:mismatch:{key}.{field}:{observed_values}!={expected_value}"
                    )
            if mismatches:
                failures.append(CHECK_KNOWN_ANSWER)
                detail["known_answer_mismatches"] = mismatches[:MAX_DETAIL_ITEMS]

        detail["checked_files"] = len(refs)
        detail["parsed_rows"] = len(parsed_rows)
        return _result(failures, detail)


async def check_output(
    *,
    output_refs: Sequence[str],
    output_schema_ref: str,
    expected_row_keys: Sequence[str] = (),
    known_answers: Sequence[Mapping[str, Any]] = (),
) -> CheckResult:
    """模块级输出检查入口：委托 :class:`OutputChecker` 执行。"""
    return await OutputChecker().check(
        output_refs=output_refs,
        output_schema_ref=output_schema_ref,
        expected_row_keys=expected_row_keys,
        known_answers=known_answers,
    )


__all__ = [
    "ABNORMAL_OUTPUT_ALLOWED_IN_RECOMMENDATION",
    "CHECK_FILE_SIZE",
    "CHECK_FILE_TYPE",
    "CHECK_KNOWN_ANSWER",
    "CHECK_NUMERIC_RANGE",
    "CHECK_OUTPUT_SCHEMA",
    "CHECK_PATH",
    "CHECK_ROW_KEY_COVERAGE",
    "CHECK_UNEXPECTED_FILES",
    "CheckResult",
    "DEFAULT_ALLOWED_EXTENSIONS",
    "DEFAULT_MAX_PARSE_BYTES",
    "DEFAULT_NUMERIC_TOLERANCE",
    "DEFAULT_ROW_KEY_FIELD",
    "OUTPUT_CHECKS",
    "OutputCheckError",
    "OutputChecker",
    "PROGRAM_SELF_DECLARATION_TRUSTED",
    "QUARANTINE_ON_FAILURE",
    "check_output",
]
