"""隔离分析输出校验骨架（Phase C / 设计 §3.1 DD08）。

程序不能自行宣告通过；输出先入隔离暂存区，由独立服务检查：

- 文件类型、大小与路径（禁止越界/符号链接逃逸）；
- 输出 Schema、行键覆盖、数值范围与已知答案；
- 意外额外文件。

异常产物必须隔离（quarantined），不得进入建议或证据集。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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


class OutputChecker:
    """输出检查器端口（占位，实现留待后续 Wave）。"""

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
        raise NotImplementedError("Wave 1 skeleton: OutputChecker.check")


async def check_output(
    *,
    output_refs: Sequence[str],
    output_schema_ref: str,
    expected_row_keys: Sequence[str] = (),
    known_answers: Sequence[Mapping[str, Any]] = (),
) -> CheckResult:
    """模块级输出检查占位入口（实现时委托独立检查服务执行）。"""
    raise NotImplementedError("Wave 1 skeleton: check_output")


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
    "OUTPUT_CHECKS",
    "OutputCheckError",
    "OutputChecker",
    "PROGRAM_SELF_DECLARATION_TRUSTED",
    "QUARANTINE_ON_FAILURE",
    "check_output",
]
