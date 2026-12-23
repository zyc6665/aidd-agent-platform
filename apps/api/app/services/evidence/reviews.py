"""复核与异议处理骨架（Phase B / 设计 v2.0 §5）。

复核第二遍只读待核建议，逐条异议必须可定位到对象、影响范围、来源、建议动作与
解除依据，且必须关联 ``recommendation_version`` 与 ``evidence_snapshot_id``。

- 复核结果不可改写原始值或规则；
- **原始值冲突禁止投票定值**：只能由程序重算/核对来源或补齐证据；
- 无法定位证据的意见保留为未证实质疑，不得自动消解；
- 每次解除争议保留新旧依据、操作人与版本，供其他分支独立交付与回看。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace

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


def _digest(payload: object) -> str:
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def file_issue(draft: ReviewIssueDraft) -> ReviewIssueRecord:
    """登记一条待复核争议。

    校验绑定 ``recommendation_version`` 与 ``evidence_snapshot_id``；无法定位证据的
    意见保留为未证实质疑；不修改原始数据或规则。
    """
    campaign_id = str(draft.campaign_id or "").strip()
    if not campaign_id:
        raise ValueError("campaign_id 不能为空")
    version = draft.recommendation_version
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("recommendation_version 必须为正整数")
    snapshot_id = str(draft.evidence_snapshot_id or "").strip()
    if not snapshot_id:
        raise ValueError("evidence_snapshot_id 不能为空")
    candidate_ref = str(draft.candidate_ref or "").strip()
    if not candidate_ref:
        raise ValueError("candidate_ref 不能为空")
    kind = str(draft.kind or "").strip()
    if kind not in ISSUE_KINDS:
        raise ValueError(f"未知争议类别: {draft.kind!r}")
    refs = tuple(str(ref).strip() for ref in draft.refs if str(ref).strip())
    blocking_scope = str(draft.blocking_scope or "").strip() or BLOCKING_SCOPE_NONE

    status = ISSUE_STATUS_OPEN if refs else ISSUE_STATUS_EVIDENCE_PENDING
    digest = _digest(
        {
            "campaign_id": campaign_id,
            "recommendation_version": version,
            "evidence_snapshot_id": snapshot_id,
            "candidate_ref": candidate_ref,
            "kind": kind,
            "blocking_scope": blocking_scope,
            "refs": refs,
            "reason": str(draft.reason or ""),
            "filed_by": str(draft.filed_by or ""),
        }
    )
    return ReviewIssueRecord(
        issue_id=f"ri-{digest[:16]}",
        campaign_id=campaign_id,
        recommendation_version=version,
        evidence_snapshot_id=snapshot_id,
        candidate_ref=candidate_ref,
        kind=kind,
        blocking_scope=blocking_scope,
        refs=refs,
        resolution_ref=None,
        status=status,
        resolution=None,
    )


def resolve_issue(
    issue_id: str,
    resolution: ReviewResolution,
    *,
    issue: ReviewIssueRecord | None = None,
) -> ReviewIssueRecord:
    """登记异议处理意见。

    保留新旧依据、操作人与版本；原始值冲突禁止投票定值，必须重算/补证或延后；
    阻断性争议清零前不得将建议标记为完整可交付。传入 ``issue`` 时在其上更新状态。
    """
    issue_key = str(issue_id or "").strip()
    if not issue_key:
        raise ValueError("issue_id 不能为空")
    if str(resolution.issue_id or "").strip() != issue_key:
        raise ValueError("resolution.issue_id 与 issue_id 不一致")
    action = str(resolution.action or "").strip()
    if action not in RESOLUTION_ACTIONS:
        raise ValueError(f"未知处理动作: {resolution.action!r}")
    if issue is not None and issue.issue_id != issue_key:
        raise ValueError("传入 issue 与 issue_id 不一致")
    refs = tuple(
        str(ref).strip() for ref in resolution.evidence_refs if str(ref).strip()
    )
    if action in {RESOLUTION_CONFIRM, RESOLUTION_RECALCULATE} and not refs:
        raise ValueError(f"{action} 必须携带证据引用")
    if (
        issue is not None
        and issue.kind == ISSUE_KIND_VALUE_CONFLICT
        and action == RESOLUTION_CONFIRM
    ):
        raise ValueError(
            "原始值冲突禁止确认/投票定值：请改用 recalculate / request_evidence / defer"
        )

    clean_resolution = ReviewResolution(
        issue_id=issue_key,
        action=action,
        evidence_refs=refs,
        reason=str(resolution.reason or "").strip(),
        resolved_by=str(resolution.resolved_by or "").strip(),
    )
    digest = _digest(
        {
            "issue_id": issue_key,
            "action": action,
            "evidence_refs": refs,
            "reason": clean_resolution.reason,
            "resolved_by": clean_resolution.resolved_by,
        }
    )
    resolution_ref = f"resolution-{digest[:16]}"
    status = (
        ISSUE_STATUS_RESOLVED
        if action in {RESOLUTION_CONFIRM, RESOLUTION_WITHDRAW, RESOLUTION_RECALCULATE}
        else ISSUE_STATUS_EVIDENCE_PENDING
    )
    if issue is not None:
        return replace(
            issue,
            resolution_ref=resolution_ref,
            status=status,
            resolution=clean_resolution,
        )
    return ReviewIssueRecord(
        issue_id=issue_key,
        campaign_id="",
        recommendation_version=0,
        evidence_snapshot_id="",
        candidate_ref="",
        kind="",
        blocking_scope=BLOCKING_SCOPE_NONE,
        status=status,
        resolution_ref=resolution_ref,
        resolution=clean_resolution,
    )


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
