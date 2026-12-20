"""复核与异议处理骨架（Phase B / 设计 v2.0 §5）。

复核第二遍只读待核建议，逐条异议必须可定位到对象、影响范围、来源、建议动作与
解除依据，且必须关联 ``recommendation_version`` 与 ``evidence_snapshot_id``。

- 复核结果不可改写原始值或规则；
- **原始值冲突禁止投票定值**：只能由程序重算/核对来源或补齐证据；
- 无法定位证据的意见保留为未证实质疑，不得自动消解；
- 每次解除争议保留新旧依据、操作人与版本，供其他分支独立交付与回看。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 争议状态。
ISSUE_STATUS_OPEN = "open"
ISSUE_STATUS_RESOLVED = "resolved"
ISSUE_STATUS_EVIDENCE_PENDING = "evidence_pending"
ISSUE_STATUSES: tuple[str, ...] = (
    ISSUE_STATUS_OPEN,
    ISSUE_STATUS_RESOLVED,
    ISSUE_STATUS_EVIDENCE_PENDING,
)

#: 争议类别（示例）。
ISSUE_KIND_EVIDENCE_CONFLICT = "evidence_conflict"
ISSUE_KIND_VALUE_CONFLICT = "value_conflict"
ISSUE_KIND_COMPARABILITY = "comparability"
ISSUE_KIND_MISSING_EVIDENCE = "missing_evidence"
ISSUE_KINDS: tuple[str, ...] = (
    ISSUE_KIND_EVIDENCE_CONFLICT,
    ISSUE_KIND_VALUE_CONFLICT,
    ISSUE_KIND_COMPARABILITY,
    ISSUE_KIND_MISSING_EVIDENCE,
)

#: 处理动作；原始值冲突只能用补证/重算/延后，禁止 vote 定值。
RESOLUTION_CONFIRM = "confirm"
RESOLUTION_WITHDRAW = "withdraw"
RESOLUTION_REQUEST_EVIDENCE = "request_evidence"
RESOLUTION_RECALCULATE = "recalculate"
RESOLUTION_DEFER = "defer"
RESOLUTION_ACTIONS: tuple[str, ...] = (
    RESOLUTION_CONFIRM,
    RESOLUTION_WITHDRAW,
    RESOLUTION_REQUEST_EVIDENCE,
    RESOLUTION_RECALCULATE,
    RESOLUTION_DEFER,
)
VOTE_RESOLUTION_ALLOWED = False

#: 阻断范围常量。
BLOCKING_SCOPE_NONE = "none"


@dataclass(frozen=True, slots=True)
class ReviewIssueDraft:
    """登记争议的输入；必须绑定建议版本与证据快照。"""

    campaign_id: str
    recommendation_version: int
    evidence_snapshot_id: str
    candidate_ref: str
    kind: str
    blocking_scope: str
    refs: tuple[str, ...] = ()
    reason: str = ""
    filed_by: str = ""


@dataclass(frozen=True, slots=True)
class ReviewResolution:
    """处理意见：给出动作与证据引用，不得绕开硬条件或投票改原始值。"""

    issue_id: str
    action: str
    evidence_refs: tuple[str, ...] = ()
    reason: str = ""
    resolved_by: str = ""


@dataclass(frozen=True, slots=True)
class ReviewIssueRecord:
    """持久化争议记录（骨架视图）。"""

    issue_id: str
    campaign_id: str
    recommendation_version: int
    evidence_snapshot_id: str
    candidate_ref: str
    kind: str
    blocking_scope: str
    refs: tuple[str, ...] = ()
    resolution_ref: str | None = None
    status: str = ISSUE_STATUS_OPEN
    resolution: ReviewResolution | None = None


def file_issue(draft: ReviewIssueDraft) -> ReviewIssueRecord:
    """登记一条待复核争议（Wave 1 骨架未实现）。

    校验绑定 ``recommendation_version`` 与 ``evidence_snapshot_id``；无法定位证据的
    意见保留为未证实质疑；不修改原始数据或规则。
    """
    raise NotImplementedError("Wave 1 skeleton: file_issue")


def resolve_issue(issue_id: str, resolution: ReviewResolution) -> ReviewIssueRecord:
    """登记异议处理意见（Wave 1 骨架未实现）。

    保留新旧依据、操作人与版本；原始值冲突禁止投票定值，必须重算/补证或延后；
    阻断性争议清零前不得将建议标记为完整可交付。
    """
    raise NotImplementedError("Wave 1 skeleton: resolve_issue")


__all__ = [
    "BLOCKING_SCOPE_NONE",
    "ISSUE_KINDS",
    "ISSUE_KIND_COMPARABILITY",
    "ISSUE_KIND_EVIDENCE_CONFLICT",
    "ISSUE_KIND_MISSING_EVIDENCE",
    "ISSUE_KIND_VALUE_CONFLICT",
    "ISSUE_STATUSES",
    "ISSUE_STATUS_EVIDENCE_PENDING",
    "ISSUE_STATUS_OPEN",
    "ISSUE_STATUS_RESOLVED",
    "RESOLUTION_ACTIONS",
    "RESOLUTION_CONFIRM",
    "RESOLUTION_DEFER",
    "RESOLUTION_RECALCULATE",
    "RESOLUTION_REQUEST_EVIDENCE",
    "RESOLUTION_WITHDRAW",
    "ReviewIssueDraft",
    "ReviewIssueRecord",
    "ReviewResolution",
    "VOTE_RESOLUTION_ALLOWED",
    "file_issue",
    "resolve_issue",
]
