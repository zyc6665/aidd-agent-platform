"""推理尝试账（DEV12 / 验收「撤权后零外发、未知费用不释放」）。

记账口径（设计 v2.0 推理专篇 §6）：

    可用余额 = 周期上限 − 已结费用 − 活跃预留 − 待确认金额

* 新尝试 ``reserve``：先复核最新策略、授权（grant 未撤销/未过期）、部署仍在
  允许集合且为内部 active；按项目+币种串行化（进程内锁 + 最新策略行
  ``FOR UPDATE``），并在提交前按挂账重新核对余额，并发不足时拒绝且不落半成品；
  按 ``(project_id, request_key, attempt_no)`` 唯一，
  同键同参返回既有尝试（``replayed``，不新增 reserve 流水），同键异参冲突；
  余额不足拒绝且不落半成品。
* 未知费用 ``mark_attempt_unknown``：状态置 ``unknown``，预留保留并归入待确认，
  绝不生成 release 流水、不恢复可用余额。
* 结算 ``settle_attempt``：按回单号幂等结算一次；重复回单不重复扣费，同回单
  不同尝试/金额冲突；实际费用可高于预估，按实记录并告警，余额不足时冻结新增。
* 释放 ``release_unbilled_attempt``：仅在明确未受理/未计费的尝试状态（如
  ``failed_before_send`` / ``known_not_billed``）写 release 流水；``unknown``、
  已结算或未知状态一律拒绝释放。
* ``compute_usage``：四项扣减分类互斥，reserve/settle/release 不重复计数。

本模块只做业务与数据写入，不发起任何外部/供应商调用，也不导入 HTTP 客户端。
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass, fields
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inference_policy import (
    InferenceAttempt,
    InferenceUsageEntry,
    ModelPolicyVersion,
)
from app.services.inference import policy as policy_service
from app.services.inference.policy import (
    ALLOWED_CURRENCIES,
    REASON_DEPLOYMENT_NOT_ALLOWED,
    REASON_DEPLOYMENT_NOT_FOUND,
    REASON_DEPLOYMENT_UNAVAILABLE,
    REASON_EXTERNAL_NOT_ALLOWED,
    REASON_GRANT_INVALID,
    REASON_POLICY_NOT_FOUND,
    REASON_STALE_POLICY_VERSION,
    deployment_internal_violation,
    grant_invalid_reason,
    load_deployment,
    load_latest_policy,
    load_policy_version,
    load_project_grant,
    policy_is_internal_only,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 状态与流水类型
# ---------------------------------------------------------------------------

ATTEMPT_STATUS_RESERVED = "reserved"
ATTEMPT_STATUS_UNKNOWN = "unknown"
ATTEMPT_STATUS_SETTLED = "settled"
ATTEMPT_STATUS_FAILED_BEFORE_SEND = "failed_before_send"
ATTEMPT_STATUS_KNOWN_NOT_BILLED = "known_not_billed"

#: 只有明确未受理/未计费的状态才允许释放预留。
RELEASABLE_ATTEMPT_STATUSES: frozenset[str] = frozenset(
    {ATTEMPT_STATUS_FAILED_BEFORE_SEND, ATTEMPT_STATUS_KNOWN_NOT_BILLED}
)

ENTRY_KIND_RESERVE = "reserve"
ENTRY_KIND_SETTLE = "settle"
ENTRY_KIND_RELEASE = "release"
ENTRY_KIND_ADJUST = "adjust"
ENTRY_KINDS: tuple[str, ...] = (
    ENTRY_KIND_RESERVE,
    ENTRY_KIND_SETTLE,
    ENTRY_KIND_RELEASE,
    ENTRY_KIND_ADJUST,
)

# 机器可读原因码
REASON_INVALID_ARGUMENT = "INVALID_ARGUMENT"
REASON_ATTEMPT_NOT_FOUND = "ATTEMPT_NOT_FOUND"
REASON_KEY_REUSED = "KEY_REUSED"
REASON_INSUFFICIENT_LIMIT = "INSUFFICIENT_LIMIT"
REASON_POLICY_NOT_PUBLISHED = "POLICY_NOT_PUBLISHED"
REASON_CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
REASON_CAMPAIGN_MISMATCH = "CAMPAIGN_MISMATCH"
REASON_ATTEMPT_SETTLED = "ATTEMPT_SETTLED"
REASON_ATTEMPT_RELEASED = "ATTEMPT_RELEASED"
REASON_ATTEMPT_UNKNOWN = "ATTEMPT_UNKNOWN"
REASON_ATTEMPT_NOT_RELEASABLE = "ATTEMPT_NOT_RELEASABLE"
REASON_RECEIPT_CONFLICT = "RECEIPT_CONFLICT"
REASON_GRANT_REVOKED = "GRANT_REVOKED"


# ---------------------------------------------------------------------------
# 异常与结果对象
# ---------------------------------------------------------------------------


class LedgerError(ValueError):
    """推理账本拒绝/冲突（携带机器可读 ``reason``）。"""

    def __init__(
        self,
        reason: str,
        message: str | None = None,
        *,
        fields: tuple[str, ...] | list[str] = (),
        status_code: int = 409,
    ) -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or reason
        self.fields = tuple(fields)
        self.status_code = status_code


class _ResultMixin:
    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:  # pragma: no cover - 防御性
            raise KeyError(key) from exc

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(frozen=True)
class UsageSnapshot(_ResultMixin):
    """项目推理费用口径快照（四项扣减分类互斥）。"""

    project_id: str
    currency: str
    limit_minor: int
    settled_minor: int
    pending_minor: int
    held_minor: int
    available_minor: int
    over_limit: bool

    def to_dict(self) -> dict[str, Any]:
        return {item.name: getattr(self, item.name) for item in fields(self)}


@dataclass(frozen=True)
class ReserveAttemptResult(_ResultMixin):
    attempt: InferenceAttempt
    entry: InferenceUsageEntry | None
    replayed: bool

    @property
    def attempt_id(self) -> str:
        return str(self.attempt.id)


@dataclass(frozen=True)
class AttemptUnknownResult(_ResultMixin):
    attempt: InferenceAttempt
    replayed: bool
    pending_minor: int

    @property
    def attempt_id(self) -> str:
        return str(self.attempt.id)


@dataclass(frozen=True)
class SettleAttemptResult(_ResultMixin):
    attempt: InferenceAttempt
    entry: InferenceUsageEntry | None
    replayed: bool
    over_limit: bool = False
    over_estimated: bool = False
    available_minor: int | None = None

    @property
    def attempt_id(self) -> str:
        return str(self.attempt.id)


@dataclass(frozen=True)
class ReleaseAttemptResult(_ResultMixin):
    attempt: InferenceAttempt
    entry: InferenceUsageEntry | None
    replayed: bool
    released_minor: int

    @property
    def attempt_id(self) -> str:
        return str(self.attempt.id)


# ---------------------------------------------------------------------------
# 基础读取
# ---------------------------------------------------------------------------


async def _load_attempt(db: AsyncSession, attempt_id: Any) -> InferenceAttempt | None:
    result = await db.execute(
        select(InferenceAttempt)
        .where(InferenceAttempt.id == str(attempt_id))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _require_attempt(db: AsyncSession, attempt_id: Any) -> InferenceAttempt:
    attempt = await _load_attempt(db, attempt_id)
    if attempt is None:
        raise LedgerError(
            REASON_ATTEMPT_NOT_FOUND,
            f"推理尝试不存在: {attempt_id}",
            status_code=404,
        )
    return attempt


async def _load_attempt_by_key(
    db: AsyncSession,
    project_id: str,
    request_key: str,
    attempt_no: int,
) -> InferenceAttempt | None:
    result = await db.execute(
        select(InferenceAttempt)
        .where(
            InferenceAttempt.project_id == str(project_id),
            InferenceAttempt.request_key == str(request_key),
            InferenceAttempt.attempt_no == int(attempt_no),
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _entries_by_kind(
    db: AsyncSession, attempt_id: Any
) -> dict[str, InferenceUsageEntry]:
    result = await db.execute(
        select(InferenceUsageEntry)
        .where(InferenceUsageEntry.attempt_id == str(attempt_id))
        .execution_options(populate_existing=True)
    )
    return {str(entry.kind): entry for entry in result.scalars().all()}


def _normalize_optional_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None


# ---------------------------------------------------------------------------
# 余额口径
# ---------------------------------------------------------------------------


async def compute_usage(
    db: AsyncSession,
    project_id: str,
    currency: str | None = None,
) -> UsageSnapshot:
    """计算项目当前推理费用口径（已结/待确认/活跃预留/可用/上限）。"""
    latest = await load_latest_policy(
        db, project_id, currency=currency if currency is not None else None
    )
    if currency is None:
        target_currency = str(latest.currency) if latest is not None else "CNY"
    else:
        target_currency = str(currency)
    limit_minor = (
        int(latest.limit_minor)
        if latest is not None and str(latest.currency) == target_currency
        else 0
    )

    attempt_rows = await db.execute(
        select(InferenceAttempt)
        .where(
            InferenceAttempt.project_id == str(project_id),
            InferenceAttempt.currency == target_currency,
        )
        .execution_options(populate_existing=True)
    )
    attempts = list(attempt_rows.scalars().all())

    entry_rows = await db.execute(
        select(InferenceUsageEntry)
        .where(
            InferenceUsageEntry.project_id == str(project_id),
            InferenceUsageEntry.currency == target_currency,
        )
        .execution_options(populate_existing=True)
    )
    entries_by_attempt: dict[str, dict[str, InferenceUsageEntry]] = {}
    adjust_total = 0
    for entry in entry_rows.scalars().all():
        if entry.kind == ENTRY_KIND_ADJUST:
            adjust_total += int(entry.units_minor or 0)
            continue
        entries_by_attempt.setdefault(str(entry.attempt_id), {})[
            str(entry.kind)
        ] = entry

    settled = 0
    pending = 0
    held = 0
    for attempt in attempts:
        entries = entries_by_attempt.get(str(attempt.id), {})
        settle_entry = entries.get(ENTRY_KIND_SETTLE)
        release_entry = entries.get(ENTRY_KIND_RELEASE)
        reserve_entry = entries.get(ENTRY_KIND_RESERVE)
        reserved_amount = (
            int(reserve_entry.units_minor)
            if reserve_entry is not None
            else int(attempt.estimated_minor or 0)
        )
        if settle_entry is not None:
            settled += int(settle_entry.units_minor or 0)
            continue
        if release_entry is not None:
            # reserve 与 release 对冲，不计入任何扣减分类。
            continue
        if attempt.status == ATTEMPT_STATUS_SETTLED:
            # 防御性兜底：状态已结算但缺 settle 流水时按记录实际费用计。
            settled += int(attempt.actual_minor or 0)
            continue
        if attempt.status == ATTEMPT_STATUS_UNKNOWN:
            pending += reserved_amount
            continue
        if attempt.status == "released":
            continue
        held += reserved_amount

    settled += adjust_total
    available = limit_minor - settled - pending - held
    return UsageSnapshot(
        project_id=str(project_id),
        currency=target_currency,
        limit_minor=limit_minor,
        settled_minor=settled,
        pending_minor=pending,
        held_minor=held,
        available_minor=available,
        over_limit=available < 0,
    )


# ---------------------------------------------------------------------------
# 校验辅助
# ---------------------------------------------------------------------------


def _validate_reserve_arguments(
    *,
    project_id: Any,
    request_key: Any,
    attempt_no: Any,
    policy_version: Any,
    deployment_id: Any,
    role_ref: Any,
    context_ref: Any,
    estimated_minor: Any,
    currency: Any,
    campaign_id: Any,
    model_ref: Any,
    data_manifest_digest: Any,
) -> dict[str, Any]:
    errors: list[str] = []

    def _bad(value: Any) -> bool:
        return not isinstance(value, str) or not value.strip()

    if _bad(project_id):
        errors.append("project_id")
    if _bad(request_key) or (
        isinstance(request_key, str) and len(request_key) > 128
    ):
        errors.append("request_key")
    if isinstance(attempt_no, bool) or not isinstance(attempt_no, int) or attempt_no < 1:
        errors.append("attempt_no")
    if isinstance(policy_version, bool) or not isinstance(policy_version, int) or policy_version < 0:
        errors.append("policy_version")
    if _bad(deployment_id) or (
        isinstance(deployment_id, str) and len(deployment_id) > 128
    ):
        errors.append("deployment_id")
    if _bad(role_ref) or (isinstance(role_ref, str) and len(role_ref) > 64):
        errors.append("role_ref")
    if _bad(context_ref) or (isinstance(context_ref, str) and len(context_ref) > 128):
        errors.append("context_ref")
    if (
        isinstance(estimated_minor, bool)
        or not isinstance(estimated_minor, int)
        or estimated_minor < 0
    ):
        errors.append("estimated_minor")
    if not isinstance(currency, str) or currency not in ALLOWED_CURRENCIES:
        errors.append("currency")
    if campaign_id is not None and not isinstance(campaign_id, str):
        errors.append("campaign_id")
    if model_ref is not None and not isinstance(model_ref, str):
        errors.append("model_ref")
    if data_manifest_digest is not None and not isinstance(
        data_manifest_digest, str
    ):
        errors.append("data_manifest_digest")
    if errors:
        raise LedgerError(
            REASON_INVALID_ARGUMENT,
            "预留参数非法: " + ", ".join(errors),
            fields=errors,
            status_code=422,
        )
    return {
        "project_id": str(project_id),
        "request_key": str(request_key),
        "attempt_no": int(attempt_no),
        "policy_version": int(policy_version),
        "deployment_id": str(deployment_id),
        "role_ref": str(role_ref),
        "context_ref": str(context_ref),
        "estimated_minor": int(estimated_minor),
        "currency": str(currency),
        "campaign_id": _normalize_optional_id(campaign_id),
        "model_ref": _normalize_optional_id(model_ref),
        "data_manifest_digest": _normalize_optional_id(data_manifest_digest),
    }


def _attempt_matches(attempt: InferenceAttempt, params: dict[str, Any]) -> bool:
    return (
        str(attempt.project_id) == params["project_id"]
        and str(attempt.request_key) == params["request_key"]
        and int(attempt.attempt_no) == params["attempt_no"]
        and int(attempt.policy_version) == params["policy_version"]
        and str(attempt.deployment_id) == params["deployment_id"]
        and str(attempt.role_ref) == params["role_ref"]
        and str(attempt.context_ref) == params["context_ref"]
        and int(attempt.estimated_minor) == params["estimated_minor"]
        and str(attempt.currency) == params["currency"]
        and _normalize_optional_id(attempt.campaign_id) == params["campaign_id"]
        and _normalize_optional_id(attempt.model_ref) == params["model_ref"]
        and _normalize_optional_id(attempt.data_manifest_digest)
        == params["data_manifest_digest"]
    )


async def _validate_attempt_against_policy(
    db: AsyncSession,
    *,
    project_id: str,
    policy_version: int,
    deployment_id: str,
    currency: str,
    campaign_id: str | None,
) -> ModelPolicyVersion:
    latest = await load_latest_policy(db, project_id, for_update=True)
    if latest is None:
        raise LedgerError(
            REASON_POLICY_NOT_FOUND,
            "项目尚未发布推理策略",
        )
    policy = await load_policy_version(db, project_id, policy_version)
    if policy is None:
        reason = (
            REASON_STALE_POLICY_VERSION
            if int(latest.version) != int(policy_version)
            else REASON_POLICY_NOT_FOUND
        )
        raise LedgerError(reason, f"策略版本不存在: {policy_version}")
    if int(policy.version) != int(latest.version):
        raise LedgerError(
            REASON_STALE_POLICY_VERSION,
            f"策略版本已过期（当前 {latest.version}）",
        )
    if str(policy.state) != policy_service.POLICY_STATE_PUBLISHED:
        raise LedgerError(REASON_POLICY_NOT_PUBLISHED, "策略未发布")
    if not policy_is_internal_only(policy):
        raise LedgerError(
            REASON_EXTERNAL_NOT_ALLOWED,
            "策略允许外发或越界，拒绝推理尝试",
        )
    allowed = [item for item in (policy.allowed or []) if isinstance(item, str)]
    if deployment_id not in allowed:
        raise LedgerError(
            REASON_DEPLOYMENT_NOT_ALLOWED,
            f"部署不在策略允许集合内: {deployment_id}",
        )
    if currency != str(policy.currency):
        raise LedgerError(
            REASON_CURRENCY_MISMATCH,
            f"币种与策略不一致: {currency} != {policy.currency}",
        )
    grant = await load_project_grant(db, project_id, str(policy.grant_ref))
    grant_reason = grant_invalid_reason(grant, expired_reason=REASON_GRANT_INVALID)
    if grant_reason is not None:
        raise LedgerError(grant_reason, f"授权引用无效: {policy.grant_ref}")
    if campaign_id is not None and str(campaign_id) != str(grant.campaign_id):
        raise LedgerError(REASON_CAMPAIGN_MISMATCH, "campaign_id 与授权引用不一致")
    deployment = await load_deployment(db, deployment_id)
    if deployment is None:
        raise LedgerError(
            REASON_DEPLOYMENT_NOT_FOUND,
            f"部署未登记: {deployment_id}",
        )
    if (
        deployment.project_id is not None
        and str(deployment.project_id) != str(project_id)
    ):
        raise LedgerError(
            REASON_DEPLOYMENT_NOT_ALLOWED,
            f"部署不属于本项目: {deployment_id}",
        )
    if str(deployment.status) != "active":
        raise LedgerError(
            REASON_DEPLOYMENT_UNAVAILABLE,
            f"部署当前不可用: {deployment_id}",
        )
    violation = deployment_internal_violation(deployment)
    if violation is not None:
        raise LedgerError(violation, f"部署越过内网边界: {deployment_id}")
    return policy


# ---------------------------------------------------------------------------
# 预留串行化
# ---------------------------------------------------------------------------

#: 进程内按 (事件循环, project_id, currency) 串行化预留的锁；跨进程由最新策略
#: 行的 ``FOR UPDATE`` 行锁保证。SQLite 忽略 ``FOR UPDATE``，进程内锁让单进程
#: 并发（含测试）也具备同样的串行语义；WeakValueDictionary 随事件循环回收。
_reserve_locks: "weakref.WeakValueDictionary[tuple[int, str, str], asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _reserve_lock(project_id: str, currency: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), str(project_id), str(currency))
    lock = _reserve_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _reserve_locks[key] = lock
    return lock


# ---------------------------------------------------------------------------
# 预留
# ---------------------------------------------------------------------------


async def reserve_attempt(
    db: AsyncSession,
    *,
    project_id: str,
    request_key: str,
    attempt_no: int = 1,
    policy_version: int,
    deployment_id: str,
    role_ref: str,
    context_ref: str,
    estimated_minor: int,
    currency: str,
    campaign_id: str | None = None,
    model_ref: str | None = None,
    data_manifest_digest: str | None = None,
) -> ReserveAttemptResult:
    """预留一次推理尝试与费用；同键同参幂等重放，异参/余额不足拒绝。"""
    params = _validate_reserve_arguments(
        project_id=project_id,
        request_key=request_key,
        attempt_no=attempt_no,
        policy_version=policy_version,
        deployment_id=deployment_id,
        role_ref=role_ref,
        context_ref=context_ref,
        estimated_minor=estimated_minor,
        currency=currency,
        campaign_id=campaign_id,
        model_ref=model_ref,
        data_manifest_digest=data_manifest_digest,
    )

    # 按项目+币种串行化整个「校验 → 计余额 → 写入」临界区，避免不同 request_key
    # 同时看到同一份余额而超额提交。
    async with _reserve_lock(params["project_id"], params["currency"]):
        return await _reserve_attempt_serialized(db, params)


async def _reserve_attempt_serialized(
    db: AsyncSession,
    params: dict[str, Any],
) -> ReserveAttemptResult:
    try:
        # 锁内再次回读同键尝试：同键同参重放，不再新增任何流水；并发同键请求
        # 会在这里命中首个请求已提交的记录，而不是一起撞到唯一约束。
        existing = await _load_attempt_by_key(
            db, params["project_id"], params["request_key"], params["attempt_no"]
        )
        if existing is not None:
            if not _attempt_matches(existing, params):
                raise LedgerError(
                    REASON_KEY_REUSED,
                    "同键尝试参数不一致",
                    fields=("request_key",),
                )
            entries = await _entries_by_kind(db, existing.id)
            return ReserveAttemptResult(
                attempt=existing,
                entry=entries.get(ENTRY_KIND_RESERVE),
                replayed=True,
            )

        # 校验当前策略并锁住最新策略行（项目级互斥点，跨进程生效）。
        policy = await _validate_attempt_against_policy(
            db,
            project_id=params["project_id"],
            policy_version=params["policy_version"],
            deployment_id=params["deployment_id"],
            currency=params["currency"],
            campaign_id=params["campaign_id"],
        )

        usage = await compute_usage(db, params["project_id"], currency=policy.currency)
        if usage.available_minor < params["estimated_minor"]:
            raise LedgerError(
                REASON_INSUFFICIENT_LIMIT,
                f"可用余额不足（可用 {usage.available_minor}，预估 {params['estimated_minor']}）",
                fields=("estimated_minor",),
            )

        attempt = InferenceAttempt(
            project_id=params["project_id"],
            campaign_id=params["campaign_id"],
            request_key=params["request_key"],
            attempt_no=params["attempt_no"],
            role_ref=params["role_ref"],
            context_ref=params["context_ref"],
            policy_version=params["policy_version"],
            deployment_id=params["deployment_id"],
            model_ref=params["model_ref"],
            data_manifest_digest=params["data_manifest_digest"],
            status=ATTEMPT_STATUS_RESERVED,
            external_request_id=None,
            estimated_minor=params["estimated_minor"],
            actual_minor=None,
            currency=str(policy.currency),
        )
        try:
            db.add(attempt)
            await db.flush()
            entry = InferenceUsageEntry(
                project_id=params["project_id"],
                attempt_id=str(attempt.id),
                currency=str(policy.currency),
                kind=ENTRY_KIND_RESERVE,
                units_minor=params["estimated_minor"],
                receipt_ref=None,
                source_event=params["request_key"][:128],
            )
            db.add(entry)
            await db.flush()
            # 提交前按已落入事务的挂账重新计算余额并复检：余额不得为负，
            # 不足则整个事务回滚，不留半成品尝试或流水。
            recheck = await compute_usage(
                db, params["project_id"], currency=policy.currency
            )
            if recheck.available_minor < 0:
                raise LedgerError(
                    REASON_INSUFFICIENT_LIMIT,
                    f"可用余额不足（可用 {recheck.available_minor + params['estimated_minor']}，"
                    f"预估 {params['estimated_minor']}）",
                    fields=("estimated_minor",),
                )
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            existing = await _load_attempt_by_key(
                db, params["project_id"], params["request_key"], params["attempt_no"]
            )
            if existing is not None and _attempt_matches(existing, params):
                entries = await _entries_by_kind(db, existing.id)
                return ReserveAttemptResult(
                    attempt=existing,
                    entry=entries.get(ENTRY_KIND_RESERVE),
                    replayed=True,
                )
            raise LedgerError(
                REASON_KEY_REUSED,
                "同键尝试参数不一致",
                fields=("request_key",),
            ) from exc
    except LedgerError:
        # 任何拒绝都回滚并释放策略行锁，保证不留半成品、不长期占锁。
        await db.rollback()
        raise

    stored = await _require_attempt(db, attempt.id)
    entries = await _entries_by_kind(db, stored.id)
    return ReserveAttemptResult(
        attempt=stored,
        entry=entries.get(ENTRY_KIND_RESERVE),
        replayed=False,
    )


# ---------------------------------------------------------------------------
# 未知结果（保留预留）
# ---------------------------------------------------------------------------


async def mark_attempt_unknown(
    db: AsyncSession,
    attempt_id: Any,
    *,
    reason: str | None = None,
    external_request_id: str | None = None,
) -> AttemptUnknownResult:
    """标记尝试结果未知：保留预留并计入待确认，不生成 release 流水。"""
    attempt = await _require_attempt(db, attempt_id)
    entries = await _entries_by_kind(db, attempt.id)
    if str(attempt.status) == ATTEMPT_STATUS_UNKNOWN:
        if external_request_id is not None and attempt.external_request_id is None:
            attempt.external_request_id = str(external_request_id)
            await db.commit()
            attempt = await _require_attempt(db, attempt_id)
        reserve_entry = entries.get(ENTRY_KIND_RESERVE)
        pending = (
            int(reserve_entry.units_minor)
            if reserve_entry is not None
            else int(attempt.estimated_minor or 0)
        )
        return AttemptUnknownResult(
            attempt=attempt,
            replayed=True,
            pending_minor=pending,
        )
    if str(attempt.status) == ATTEMPT_STATUS_SETTLED or (
        ENTRY_KIND_SETTLE in entries
    ):
        raise LedgerError(
            REASON_ATTEMPT_SETTLED,
            "已结算尝试不能标记为 unknown",
        )
    if ENTRY_KIND_RELEASE in entries:
        raise LedgerError(
            REASON_ATTEMPT_RELEASED,
            "已释放预留的尝试不能标记为 unknown",
        )
    if reason is not None and not isinstance(reason, str):
        raise LedgerError(
            REASON_INVALID_ARGUMENT,
            "reason 必须为字符串",
            fields=("reason",),
            status_code=422,
        )

    attempt.status = ATTEMPT_STATUS_UNKNOWN
    if external_request_id is not None:
        attempt.external_request_id = str(external_request_id)[:128]
    await db.commit()
    stored = await _require_attempt(db, attempt_id)
    reserve_entry = (await _entries_by_kind(db, stored.id)).get(ENTRY_KIND_RESERVE)
    pending = (
        int(reserve_entry.units_minor)
        if reserve_entry is not None
        else int(stored.estimated_minor or 0)
    )
    logger.info(
        "inference attempt marked unknown (reserve retained): attempt=%s pending=%s reason=%s",
        stored.id,
        pending,
        reason,
    )
    return AttemptUnknownResult(
        attempt=stored,
        replayed=False,
        pending_minor=pending,
    )


# ---------------------------------------------------------------------------
# 结算（按回单幂等）
# ---------------------------------------------------------------------------


def _validate_receipt(receipt_ref: Any, actual_minor: Any) -> tuple[str, int]:
    errors: list[str] = []
    if not isinstance(receipt_ref, str) or not receipt_ref.strip():
        errors.append("receipt_ref")
    elif len(receipt_ref) > 128:
        errors.append("receipt_ref")
    if (
        isinstance(actual_minor, bool)
        or not isinstance(actual_minor, int)
        or actual_minor < 0
    ):
        errors.append("actual_minor")
    if errors:
        raise LedgerError(
            REASON_INVALID_ARGUMENT,
            "结算参数非法: " + ", ".join(errors),
            fields=errors,
            status_code=422,
        )
    return receipt_ref, int(actual_minor)


async def settle_attempt(
    db: AsyncSession,
    *,
    attempt_id: Any,
    receipt_ref: str,
    actual_minor: int,
    currency: str | None = None,
) -> SettleAttemptResult:
    """按供应商回单结算一次；重复回单不重复扣费，超预估按实记录并告警。"""
    receipt_ref, actual_minor = _validate_receipt(receipt_ref, actual_minor)
    attempt = await _require_attempt(db, attempt_id)
    if currency is not None and str(currency) != str(attempt.currency):
        raise LedgerError(
            REASON_CURRENCY_MISMATCH,
            f"回单币种与尝试不一致: {currency} != {attempt.currency}",
            fields=("currency",),
        )

    entries = await _entries_by_kind(db, attempt.id)
    existing_settle = entries.get(ENTRY_KIND_SETTLE)
    if existing_settle is not None:
        if (
            str(existing_settle.receipt_ref) == receipt_ref
            and int(existing_settle.units_minor) == actual_minor
        ):
            usage = await compute_usage(
                db, str(attempt.project_id), currency=str(attempt.currency)
            )
            return SettleAttemptResult(
                attempt=attempt,
                entry=existing_settle,
                replayed=True,
                over_limit=usage.over_limit,
                over_estimated=actual_minor > int(attempt.estimated_minor or 0),
                available_minor=usage.available_minor,
            )
        raise LedgerError(
            REASON_RECEIPT_CONFLICT,
            "尝试已按其它回单或金额结算",
            fields=("receipt_ref",),
        )

    if ENTRY_KIND_RELEASE in entries:
        raise LedgerError(
            REASON_ATTEMPT_RELEASED,
            "已释放预留的尝试不能结算",
            fields=("receipt_ref",),
        )

    # 回单号去重：同项目内同 receipt_ref 的 settle 流水只允许存在一条。
    duplicate = (
        await db.execute(
            select(InferenceUsageEntry)
            .where(
                InferenceUsageEntry.project_id == str(attempt.project_id),
                InferenceUsageEntry.kind == ENTRY_KIND_SETTLE,
                InferenceUsageEntry.receipt_ref == receipt_ref,
            )
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if duplicate is not None:
        raise LedgerError(
            REASON_RECEIPT_CONFLICT,
            f"回单号已用于其它尝试或金额: {receipt_ref}",
            fields=("receipt_ref",),
        )

    project_id = str(attempt.project_id)
    attempt_currency = str(attempt.currency)
    estimated_minor = int(attempt.estimated_minor or 0)

    entry = InferenceUsageEntry(
        project_id=project_id,
        attempt_id=str(attempt.id),
        currency=attempt_currency,
        kind=ENTRY_KIND_SETTLE,
        units_minor=actual_minor,
        receipt_ref=receipt_ref,
        source_event=None,
    )
    attempt.actual_minor = actual_minor
    attempt.status = ATTEMPT_STATUS_SETTLED
    try:
        db.add(entry)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        stored = await _load_attempt(db, attempt_id)
        if stored is not None:
            entries = await _entries_by_kind(db, stored.id)
            settle_entry = entries.get(ENTRY_KIND_SETTLE)
            if (
                settle_entry is not None
                and str(settle_entry.receipt_ref) == receipt_ref
                and int(settle_entry.units_minor) == actual_minor
            ):
                usage = await compute_usage(
                    db, str(stored.project_id), currency=str(stored.currency)
                )
                return SettleAttemptResult(
                    attempt=stored,
                    entry=settle_entry,
                    replayed=True,
                    over_limit=usage.over_limit,
                    over_estimated=actual_minor > int(stored.estimated_minor or 0),
                    available_minor=usage.available_minor,
                )
        raise LedgerError(
            REASON_RECEIPT_CONFLICT,
            f"回单号已用于其它尝试或金额: {receipt_ref}",
            fields=("receipt_ref",),
        ) from exc

    stored = await _require_attempt(db, attempt_id)
    entries = await _entries_by_kind(db, stored.id)
    usage = await compute_usage(db, project_id, currency=attempt_currency)
    over_estimated = actual_minor > estimated_minor
    over_limit = usage.over_limit
    if over_estimated or over_limit:
        logger.warning(
            "inference settle over estimate/limit: attempt=%s estimated=%s actual=%s available=%s over_limit=%s",
            stored.id,
            estimated_minor,
            actual_minor,
            usage.available_minor,
            over_limit,
        )
    return SettleAttemptResult(
        attempt=stored,
        entry=entries.get(ENTRY_KIND_SETTLE),
        replayed=False,
        over_limit=over_limit,
        over_estimated=over_estimated,
        available_minor=usage.available_minor,
    )


# ---------------------------------------------------------------------------
# 释放（仅明确未计费）
# ---------------------------------------------------------------------------


async def release_unbilled_attempt(
    db: AsyncSession,
    *,
    attempt_id: Any,
    reason: str,
) -> ReleaseAttemptResult:
    """仅在明确未受理/未计费时释放预留；unknown/已结算/未知状态拒绝。"""
    if not isinstance(reason, str) or not reason.strip():
        raise LedgerError(
            REASON_INVALID_ARGUMENT,
            "释放原因不能为空",
            fields=("reason",),
            status_code=422,
        )
    attempt = await _require_attempt(db, attempt_id)
    entries = await _entries_by_kind(db, attempt.id)
    existing_release = entries.get(ENTRY_KIND_RELEASE)
    if existing_release is not None:
        return ReleaseAttemptResult(
            attempt=attempt,
            entry=existing_release,
            replayed=True,
            released_minor=int(existing_release.units_minor or 0),
        )
    if str(attempt.status) == ATTEMPT_STATUS_UNKNOWN:
        raise LedgerError(
            REASON_ATTEMPT_UNKNOWN,
            "未知费用的预留不得释放",
        )
    if str(attempt.status) == ATTEMPT_STATUS_SETTLED or (
        ENTRY_KIND_SETTLE in entries
    ):
        raise LedgerError(
            REASON_ATTEMPT_SETTLED,
            "已结算尝试不得释放",
        )
    if str(attempt.status) not in RELEASABLE_ATTEMPT_STATUSES:
        raise LedgerError(
            REASON_ATTEMPT_NOT_RELEASABLE,
            f"尝试状态不允许释放预留: {attempt.status}",
        )

    reserve_entry = entries.get(ENTRY_KIND_RESERVE)
    released_minor = (
        int(reserve_entry.units_minor)
        if reserve_entry is not None
        else int(attempt.estimated_minor or 0)
    )
    entry = InferenceUsageEntry(
        project_id=str(attempt.project_id),
        attempt_id=str(attempt.id),
        currency=str(attempt.currency),
        kind=ENTRY_KIND_RELEASE,
        units_minor=released_minor,
        receipt_ref=None,
        source_event=reason[:128],
    )
    try:
        db.add(entry)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        stored = await _load_attempt(db, attempt_id)
        if stored is not None:
            entries = await _entries_by_kind(db, stored.id)
            existing_release = entries.get(ENTRY_KIND_RELEASE)
            if existing_release is not None:
                return ReleaseAttemptResult(
                    attempt=stored,
                    entry=existing_release,
                    replayed=True,
                    released_minor=int(existing_release.units_minor or 0),
                )
        raise LedgerError(
            REASON_ATTEMPT_RELEASED,
            "预留已释放",
        ) from exc

    stored = await _require_attempt(db, attempt_id)
    entries = await _entries_by_kind(db, stored.id)
    return ReleaseAttemptResult(
        attempt=stored,
        entry=entries.get(ENTRY_KIND_RELEASE),
        replayed=False,
        released_minor=released_minor,
    )


__all__ = [
    "ATTEMPT_STATUS_FAILED_BEFORE_SEND",
    "ATTEMPT_STATUS_KNOWN_NOT_BILLED",
    "ATTEMPT_STATUS_RESERVED",
    "ATTEMPT_STATUS_SETTLED",
    "ATTEMPT_STATUS_UNKNOWN",
    "AttemptUnknownResult",
    "ENTRY_KINDS",
    "ENTRY_KIND_ADJUST",
    "ENTRY_KIND_RELEASE",
    "ENTRY_KIND_RESERVE",
    "ENTRY_KIND_SETTLE",
    "LedgerError",
    "REASON_ATTEMPT_NOT_FOUND",
    "REASON_ATTEMPT_NOT_RELEASABLE",
    "REASON_ATTEMPT_RELEASED",
    "REASON_ATTEMPT_SETTLED",
    "REASON_ATTEMPT_UNKNOWN",
    "REASON_CAMPAIGN_MISMATCH",
    "REASON_CURRENCY_MISMATCH",
    "REASON_GRANT_REVOKED",
    "REASON_INSUFFICIENT_LIMIT",
    "REASON_INVALID_ARGUMENT",
    "REASON_KEY_REUSED",
    "REASON_POLICY_NOT_PUBLISHED",
    "REASON_RECEIPT_CONFLICT",
    "RELEASABLE_ATTEMPT_STATUSES",
    "ReleaseAttemptResult",
    "ReserveAttemptResult",
    "SettleAttemptResult",
    "UsageSnapshot",
    "compute_usage",
    "mark_attempt_unknown",
    "release_unbilled_attempt",
    "reserve_attempt",
    "settle_attempt",
]
