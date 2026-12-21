"""项目记忆检索服务骨架（Phase C / 设计 §4.1、§7 DD07）。

四类知识各有来源，不能互相替代：
- 执行事实（execution_fact）：平台事件产生，无源记录不得当事实；
- 人工决定（human_decision）：DecisionRecord 或确认的项目规则；
- 分析主张（analysis_claim）：绑定证据、程序版本与适用范围，缺少确认标为推断；
- 团队方法（team_method）：来自发布目录，按项目许可检索。

检索必须先限定租户、项目、用户、授权对象与截至时间；按来源去重，版本冲突并列展示；
撤权后摘要、标题、引用和导出均不可泄露。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from app.services.campaigns.commands import CommandContext

#: 记忆类别常量（四类知识）。
MEMORY_KIND_EXECUTION_FACT = "execution_fact"
MEMORY_KIND_HUMAN_DECISION = "human_decision"
MEMORY_KIND_ANALYSIS_CLAIM = "analysis_claim"
MEMORY_KIND_TEAM_METHOD = "team_method"
MEMORY_KINDS: tuple[str, ...] = (
    MEMORY_KIND_EXECUTION_FACT,
    MEMORY_KIND_HUMAN_DECISION,
    MEMORY_KIND_ANALYSIS_CLAIM,
    MEMORY_KIND_TEAM_METHOD,
)

#: 记忆状态。
MEMORY_STATUS_PROPOSED = "proposed"
MEMORY_STATUS_ACTIVE = "active"
MEMORY_STATUS_SUPERSEDED = "superseded"
MEMORY_STATUS_REVOKED = "revoked"
MEMORY_STATUSES: tuple[str, ...] = (
    MEMORY_STATUS_PROPOSED,
    MEMORY_STATUS_ACTIVE,
    MEMORY_STATUS_SUPERSEDED,
    MEMORY_STATUS_REVOKED,
)

#: 可见范围常量。
MEMORY_VISIBILITY_PRIVATE = "private"
MEMORY_VISIBILITY_PROJECT = "project"
MEMORY_VISIBILITY_TEAM = "team"
MEMORY_VISIBILITIES: tuple[str, ...] = (
    MEMORY_VISIBILITY_PRIVATE,
    MEMORY_VISIBILITY_PROJECT,
    MEMORY_VISIBILITY_TEAM,
)

#: 检索占位约束：过滤维度、去重口径与版本冲突展示方式。
MEMORY_RETRIEVAL_SCOPE_FILTERS: tuple[str, ...] = (
    "tenant_id",
    "project_id",
    "user_id",
    "authorized_refs",
    "as_of",
)
MEMORY_DEDUPE_FIELDS: tuple[str, ...] = ("source_ref", "source_version")
MEMORY_VERSION_CONFLICT_DISPLAY = "side_by_side"
#: 撤权后任何摘要/标题/引用均不可泄露。
REVOKED_MEMORY_LEAKS_SUMMARY = False
REVOKED_MEMORY_LEAKS_TITLE = False
REVOKED_MEMORY_LEAKS_REFERENCES = False
CURRENT_VALIDITY_OVERLAY_AT_READ = True


@dataclass(frozen=True, slots=True)
class MemoryQuery:
    """一次项目记忆检索的权限与过滤条件。"""

    tenant_id: str
    project_id: str
    user_id: str
    authorized_refs: tuple[str, ...] = ()
    subject: str | None = None
    as_of: datetime | None = None
    kind: str | None = None
    cursor: str | None = None
    limit: int = 100


@dataclass(frozen=True, slots=True)
class MemoryRecord:
    """项目记忆对象（版本追加、历史值与当时引用保持）。"""

    memory_id: str
    project_id: str
    kind: str
    subject_ref: str
    claim: str
    source_ref: str
    source_version: str
    visibility: str = MEMORY_VISIBILITY_PROJECT
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    recorded_at: datetime | None = None
    supersedes: str | None = None
    status: str = MEMORY_STATUS_ACTIVE
    confirmed_by: str | None = None


@dataclass(frozen=True, slots=True)
class MemoryRevisionReceipt:
    """更正/撤回回执：返回受影响引用，不直接改写机器事实。"""

    memory_id: str
    impacts: tuple[str, ...] = ()
    status: str = MEMORY_STATUS_ACTIVE
    replayed: bool = False


def filter_memory_records(
    query: MemoryQuery,
    records: Sequence[MemoryRecord],
) -> tuple[MemoryRecord, ...]:
    """检索过滤占位：租户/项目/用户/授权对象/截至时间过滤、来源去重与冲突并列。"""
    raise NotImplementedError("Wave 1 skeleton: filter_memory_records")


class MemoryService:
    """项目记忆服务端口（占位，实现留待后续 Wave）。"""

    async def retrieve(self, query: MemoryQuery) -> tuple[MemoryRecord, ...]:
        """按权限与截至时间检索仍有效的项目记忆（读时叠加当前有效性）。"""
        raise NotImplementedError("Wave 1 skeleton: MemoryService.retrieve")

    async def revise(
        self,
        context: CommandContext,
        *,
        supersedes: str,
        source_ref: str,
        reason: str,
    ) -> MemoryRevisionReceipt:
        """追加更正/撤回原因与来源（supersedes 链），返回受影响引用。"""
        raise NotImplementedError("Wave 1 skeleton: MemoryService.revise")

    async def revoke(
        self,
        context: CommandContext,
        *,
        memory_id: str,
        reason: str,
    ) -> MemoryRevisionReceipt:
        """撤权/撤回记忆：读路径立即拒绝，摘要与标题亦不可泄露。"""
        raise NotImplementedError("Wave 1 skeleton: MemoryService.revoke")

__all__ = [
    "CURRENT_VALIDITY_OVERLAY_AT_READ",
    "MEMORY_DEDUPE_FIELDS",
    "MEMORY_KINDS",
    "MEMORY_KIND_ANALYSIS_CLAIM",
    "MEMORY_KIND_EXECUTION_FACT",
    "MEMORY_KIND_HUMAN_DECISION",
    "MEMORY_KIND_TEAM_METHOD",
    "MEMORY_RETRIEVAL_SCOPE_FILTERS",
    "MEMORY_STATUSES",
    "MEMORY_STATUS_ACTIVE",
    "MEMORY_STATUS_PROPOSED",
    "MEMORY_STATUS_REVOKED",
    "MEMORY_STATUS_SUPERSEDED",
    "MEMORY_VERSION_CONFLICT_DISPLAY",
    "MEMORY_VISIBILITIES",
    "MEMORY_VISIBILITY_PRIVATE",
    "MEMORY_VISIBILITY_PROJECT",
    "MEMORY_VISIBILITY_TEAM",
    "REVOKED_MEMORY_LEAKS_REFERENCES",
    "REVOKED_MEMORY_LEAKS_SUMMARY",
    "REVOKED_MEMORY_LEAKS_TITLE",
    "MemoryQuery",
    "MemoryRecord",
    "MemoryRevisionReceipt",
    "MemoryService",
    "filter_memory_records",
]
