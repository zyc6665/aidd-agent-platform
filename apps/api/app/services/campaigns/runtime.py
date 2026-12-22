"""研究运行时持久化服务（DEV05 / 设计 v2.0 §6.2/§6.3/§6.4/§7.1/§7.2）。

职责边界：

* 一致性快照：``get_campaign_state`` 汇总状态、版本、事件序号与预算账户；
* 一次授权：``authorize_campaign`` 同事务写入 grant / 预算账户 / 初始意图 /
  ``campaign.grant_accepted`` 事件并推进事件序号；
* 可恢复执行意图：``reserve_intent`` 按唯一业务键幂等预留预算，事务中断后
  无半成品，同键重试只成功预留一次；不导入 Celery、不派发任何任务；
* 事件续读：``load_campaign_events`` / ``format_sse_event`` 输出有序 SSE；
* 撤销授权：``revoke_campaign_grant`` 标记 ``revoked_at``、列出未结作业并
  追加 ``grant.revoked`` 事件，保留在途预留但不派发新动作；
* 恢复辅助：``lookup_intent_by_business_key`` / ``reconcile_budget_account``。

本模块只做业务与数据写入，不负责 HTTP 权限校验（由路由层调用
``require_project_role``）；路由层负责提交（幂等快照与业务写入同事务）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.time import isoformat_utc, utcnow
from app.database.errors import is_unique_violation_error
from app.models.campaigns import Campaign, CampaignGrant, CampaignRevision
from app.models.research_runtime import (
    BudgetAccount,
    BudgetEntry,
    CampaignEvent,
    ExecutionIntent,
)
from app.services.campaigns.compiler import compute_plan_digest
from app.services.campaigns.policy import canonical_json

#: 默认预算资源口径。
RESOURCE_COMPUTE_UNITS = "compute_units"

#: 执行意图初始/未结状态。
INTENT_STATE_RESERVED = "reserved"
#: 授权时写入的初始意图步骤键（不是实际作业）。
INITIAL_AUTHORIZE_STEP_KEY = "authorize"
UNSETTLED_INTENT_STATES: tuple[str, ...] = (
    "reserved",
    "bound",
    "submitted",
    "reconciling",
)

#: 事件类型（设计 §7.2 / 工程包示例）。
EVENT_GRANT_ACCEPTED = "campaign.grant_accepted"
EVENT_GRANT_REVOKED = "grant.revoked"
EVENT_INTENT_RESERVED = "intent.reserved"

#: 预算流水类型。
ENTRY_KIND_RESERVE = "reserve"
ENTRY_KIND_RELEASE = "release"
ENTRY_KIND_SETTLE = "settle"
ENTRY_KIND_ADJUST = "adjust"
ENTRY_KINDS: tuple[str, ...] = (
    ENTRY_KIND_RESERVE,
    ENTRY_KIND_RELEASE,
    ENTRY_KIND_SETTLE,
    ENTRY_KIND_ADJUST,
)

#: 机器可读的冲突原因（契约错误约定）。
REASON_STALE_REVISION = "STALE_REVISION"
REASON_PLAN_DRIFT = "PLAN_DRIFT"
REASON_KEY_REUSED = "KEY_REUSED"
REASON_BUDGET_CONFLICT = "BUDGET_CONFLICT"
REASON_GRANT_REVOKED = "GRANT_REVOKED"
REASON_GRANT_NOT_FOUND = "GRANT_NOT_FOUND"
REASON_CAMPAIGN_NOT_FOUND = "CAMPAIGN_NOT_FOUND"
REASON_BUDGET_ACCOUNT_NOT_FOUND = "BUDGET_ACCOUNT_NOT_FOUND"

#: 授权后 Campaign 状态。
AUTHORIZED_CAMPAIGN_STATUS = "active"
#: 授权成功回执状态。
AUTHORIZE_STATE_ACCEPTED = "accepted"
#: 撤销回执状态。
REVOKE_STATUS_REVOKED = "revoked"


class CampaignRuntimeConflict(ValueError):
    """运行时持久化冲突/拒绝（服务层机器码，路由层映射为 409 等响应）。"""

    def __init__(self, reason: str, fields: Iterable[str] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fields = tuple(fields or ())


@dataclass(frozen=True)
class AuthorizedCampaign:
    """一次授权回执（与契约 ``authorize`` 的 202 data 对齐）。"""

    grant_id: str
    intent_id: str
    state: str = AUTHORIZE_STATE_ACCEPTED


@dataclass(frozen=True)
class RevokedGrant:
    """撤销回执（与契约 ``revoke`` 的 202 data 对齐）。"""

    status: str
    unsettled_jobs: tuple[str, ...]


@dataclass(frozen=True)
class ReserveIntentResult:
    """``reserve_intent`` 结果：``replayed=True`` 表示同业务键重放既有意图。"""

    intent: ExecutionIntent
    replayed: bool
    account: BudgetAccount | None = None
    entry: BudgetEntry | None = None

    @property
    def intent_id(self) -> str:
        return str(self.intent.id)


@dataclass(frozen=True)
class BudgetReconciliation:
    """预算账户对账结果（流水重算值 vs 账户记录值）。"""

    account_id: str
    grant_id: str
    resource: str
    limit: int
    recorded_reserved: int
    recorded_spent: int
    computed_reserved: int
    computed_spent: int
    consistent: bool


# ---------------------------------------------------------------------------
# 计划摘要与事件辅助（纯函数 / 轻量 ORM 操作）
# ---------------------------------------------------------------------------


def build_plan_payload(campaign: Campaign, revision: CampaignRevision) -> dict[str, Any]:
    """按 DEV05/DEV06 约定组装计划摘要的稳定字段。"""
    return {
        "campaign_id": str(campaign.id),
        "revision": int(campaign.current_revision),
        "cycle": 1,
        "branch_id": "lead",
        "goal": revision.goal,
        "input_refs": [revision.snapshot_ref] if revision.snapshot_ref else [],
        "hard": dict(revision.hard or {}),
        "preference": dict(revision.preferences or {}),
        "steps": [],
        "stop_if": [],
    }


def campaign_plan_digest(campaign: Campaign, revision: CampaignRevision) -> str:
    """计算当前 Campaign 版本的 ``plan_digest``（复用 compiler 稳定序列化）。"""
    return compute_plan_digest(build_plan_payload(campaign, revision))


def campaign_plan_ref(campaign_id: str, revision: int, plan_digest: str) -> str:
    """计划引用：``plan:{campaign_id}:{revision}:{plan_digest[:16]}``。"""
    return f"plan:{campaign_id}:{int(revision)}:{plan_digest[:16]}"


def campaign_scope_ref(campaign_id: str, revision: int) -> str:
    """授权范围引用：``scope:{campaign_id}:{revision}``。"""
    return f"scope:{campaign_id}:{int(revision)}"


def build_scope(
    *,
    scope_ref: str,
    project_id: str,
    campaign_id: str,
    revision: int,
    input_refs: Iterable[str],
) -> dict[str, Any]:
    """构造授权 scope 字典（顺序无关，摘要用 canonical_json 规范化）。"""
    return {
        "scope_ref": scope_ref,
        "project_id": str(project_id),
        "campaign_id": str(campaign_id),
        "revision": int(revision),
        "input_refs": list(input_refs),
    }


def scope_sha256(scope: Mapping[str, Any]) -> str:
    """对 scope 做稳定序列化后的 sha256 摘要。"""
    return hashlib.sha256(canonical_json(dict(scope)).encode("utf-8")).hexdigest()


async def append_campaign_event(
    db: AsyncSession,
    campaign: Campaign,
    *,
    event_type: str,
    data: Mapping[str, Any] | None = None,
    revision: int | None = None,
    correlation_id: str | None = None,
    at=None,
) -> CampaignEvent:
    """在同一事务内锁定 Campaign 行后追加持久事件并推进 ``event_seq``。

    先用 ``SELECT campaigns.event_seq ... FOR UPDATE`` 锁定 Campaign 行并读取
    最新 ``event_seq``，再递增并插入事件。PostgreSQL 上同一 Campaign 的并发事件
    写入会被行锁串行化，不会生成相同序号；SQLite 方言忽略 ``FOR UPDATE``，但
    单事务内顺序写入同样成立，并由 ``uq_campaign_events_campaign_seq`` 唯一约束
    兜底。``campaign.event_seq`` 可能落后于数据库已提交值，因此取两者较大者。
    """
    locked_seq = (
        await db.execute(
            select(Campaign.event_seq)
            .where(Campaign.id == str(campaign.id))
            .with_for_update()
        )
    ).scalar_one_or_none()
    base_seq = max(int(locked_seq or 0), int(campaign.event_seq or 0))
    seq = base_seq + 1
    campaign.event_seq = seq
    event = CampaignEvent(
        campaign_id=str(campaign.id),
        seq=seq,
        revision=int(campaign.current_revision if revision is None else revision),
        type=event_type,
        at=at or utcnow(),
        correlation_id=str(correlation_id or "")[:64],
        data=dict(data or {}),
    )
    db.add(event)
    return event


def build_event_envelope(event: CampaignEvent) -> dict[str, Any]:
    """把持久事件序列化为 SSE ``data`` 信封（UTC ISO 带 ``Z``）。"""
    return {
        "campaign_id": str(event.campaign_id),
        "seq": int(event.seq),
        "revision": int(event.revision),
        "type": str(event.type),
        "at": isoformat_utc(event.at) or "",
        "correlation_id": str(event.correlation_id or ""),
        "data": dict(event.data or {}),
    }


def format_sse_event(envelope: Mapping[str, Any]) -> str:
    """格式化为 SSE 帧：``id`` / ``event`` / ``data`` 三行 + 空行。"""
    return (
        f"id: {envelope['seq']}\n"
        f"event: {envelope['type']}\n"
        f"data: {canonical_json(dict(envelope))}\n\n"
    )


def budget_totals_from_entries(entries: Iterable[BudgetEntry]) -> tuple[int, int]:
    """按预算流水重算 ``(reserved, spent)``（纯函数）。

    * ``reserve``：reserved += units；
    * ``release``：reserved -= units；
    * ``settle``：reserved -= units，spent += units（预留转为实际支出）；
    * ``adjust``：spent += units（独立差错冲正事件）。
    """
    reserved = 0
    spent = 0
    for entry in entries:
        units = int(entry.units or 0)
        kind = entry.kind
        if kind == ENTRY_KIND_RESERVE:
            reserved += units
        elif kind == ENTRY_KIND_RELEASE:
            reserved -= units
        elif kind == ENTRY_KIND_SETTLE:
            reserved -= units
            spent += units
        elif kind == ENTRY_KIND_ADJUST:
            spent += units
    return reserved, spent


# ---------------------------------------------------------------------------
# 读取与授权
# ---------------------------------------------------------------------------


async def load_campaign(db: AsyncSession, campaign_id: str) -> Campaign:
    """按主键读取 Campaign（强制刷新），不存在抛 404。"""
    campaign = (
        await db.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    return campaign


async def _lock_campaign_for_update(
    db: AsyncSession, campaign_id: str
) -> Campaign | None:
    """按主键锁定 Campaign 行并刷新（含 ``event_seq``），不存在返回 ``None``。

    统一锁顺序：先 Campaign，再 CampaignGrant，最后 BudgetAccount /
    ExecutionIntent，所有事件写入路径都先取得 Campaign 行锁，避免并发写入生成
    相同 ``event_seq``，也避免与撤销/预留路径交叉加锁造成死锁。SQLite 方言会
    忽略 ``FOR UPDATE``，单事务串行路径由事务与唯一约束兜底；PostgreSQL 生效。
    """
    return (
        await db.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _is_unsettled_job_intent(intent: ExecutionIntent) -> bool:
    """判断执行意图是否属于需要返回的未结作业。

    明确口径：仅返回处于非终态（``UNSETTLED_INTENT_STATES``）且实际预留了预算
    （``reserved_units > 0``）、已绑定工作流运行（``workflow_run_id``）或已派发
    到后端（``backend_ref``）的意图。授权时写入的 ``step_key="authorize"`` 初始
    意图 ``reserved_units=0`` 且无作业引用，不属于在途作业。
    """
    if str(intent.state) not in UNSETTLED_INTENT_STATES:
        return False
    if (
        str(intent.step_key or "") == INITIAL_AUTHORIZE_STEP_KEY
        and int(intent.reserved_units or 0) <= 0
        and not intent.workflow_run_id
        and not intent.backend_ref
    ):
        return False
    return (
        int(intent.reserved_units or 0) > 0
        or bool(intent.workflow_run_id)
        or bool(intent.backend_ref)
    )


def _validate_reserve_units(units: Any) -> int:
    """校验资源预留数量必须是正整数；否则抛 ``BUDGET_CONFLICT(units)``。"""
    if isinstance(units, bool) or not isinstance(units, int) or units <= 0:
        raise CampaignRuntimeConflict(REASON_BUDGET_CONFLICT, ("units",))
    return int(units)


async def get_campaign_state(db: AsyncSession, campaign: Campaign) -> dict[str, Any]:
    """读取一致性快照：状态、版本、事件序号、预算聚合与建议版本。"""
    rows = (
        await db.execute(
            select(
                BudgetAccount.limit,
                BudgetAccount.reserved,
                BudgetAccount.spent,
            )
            .join(CampaignGrant, CampaignGrant.id == BudgetAccount.grant_id)
            .where(CampaignGrant.campaign_id == str(campaign.id))
        )
    ).all()
    if rows:
        budget: dict[str, int] | None = {
            "limit": sum(int(row[0] or 0) for row in rows),
            "reserved": sum(int(row[1] or 0) for row in rows),
            "spent": sum(int(row[2] or 0) for row in rows),
        }
    else:
        budget = None
    return {
        "status": str(campaign.status),
        "revision": int(campaign.current_revision),
        "last_seq": int(campaign.event_seq or 0),
        "budget": budget,
        "recommendation_version": None,
    }


async def _load_current_revision(
    db: AsyncSession, campaign: Campaign
) -> CampaignRevision:
    revision = (
        await db.execute(
            select(CampaignRevision)
            .where(
                CampaignRevision.campaign_id == str(campaign.id),
                CampaignRevision.revision == int(campaign.current_revision),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if revision is None:
        raise HTTPException(
            status_code=409,
            detail={
                "reason": REASON_STALE_REVISION,
                "fields": ["expected_revision"],
            },
        )
    return revision


async def authorize_campaign(
    db: AsyncSession,
    *,
    campaign_id: str,
    actor_id: str,
    expected_revision: int,
    plan_digest: str,
    scope_ref: str,
    budget_limit: int,
    correlation_id: str | None = None,
) -> AuthorizedCampaign:
    """一次授权：校验版本与计划摘要后同事务写入授权、预算账户、意图与事件。

    只 flush 不 commit：与路由层幂等快照（或 ``get_db`` 收尾提交）同事务落库。
    校验失败不产生任何写入。
    """
    campaign = await _lock_campaign_for_update(db, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    if int(expected_revision) != int(campaign.current_revision):
        raise HTTPException(
            status_code=409,
            detail={
                "reason": REASON_STALE_REVISION,
                "fields": ["expected_revision"],
            },
        )
    revision_row = await _load_current_revision(db, campaign)
    expected_digest = campaign_plan_digest(campaign, revision_row)
    if plan_digest != expected_digest:
        raise HTTPException(
            status_code=409,
            detail={"reason": REASON_PLAN_DRIFT, "fields": ["plan_digest"]},
        )

    input_refs = [revision_row.snapshot_ref] if revision_row.snapshot_ref else []
    scope = build_scope(
        scope_ref=scope_ref,
        project_id=str(campaign.project_id),
        campaign_id=str(campaign.id),
        revision=int(campaign.current_revision),
        input_refs=input_refs,
    )
    try:
        grant = CampaignGrant(
            campaign_id=str(campaign.id),
            base_revision=int(campaign.current_revision),
            actor_id=str(actor_id),
            scope=scope,
            digest=scope_sha256(scope),
            expires_at=None,
        )
        db.add(grant)
        await db.flush()

        account = BudgetAccount(
            grant_id=str(grant.id),
            resource=RESOURCE_COMPUTE_UNITS,
            unit=None,
            limit=int(budget_limit),
            reserved=0,
            spent=0,
        )
        db.add(account)

        business_key = (
            f"authorize:{campaign.id}:{grant.id}:{plan_digest}"
        )
        intent = ExecutionIntent(
            campaign_id=str(campaign.id),
            grant_id=str(grant.id),
            branch_id=None,
            plan_digest=plan_digest,
            step_key=INITIAL_AUTHORIZE_STEP_KEY,
            attempt=1,
            business_key=business_key,
            state=INTENT_STATE_RESERVED,
            cancel_state=None,
            workflow_run_id=None,
            backend_ref=None,
            resource=RESOURCE_COMPUTE_UNITS,
            reserved_units=0,
        )
        db.add(intent)
        await db.flush()

        campaign.status = AUTHORIZED_CAMPAIGN_STATUS
        await append_campaign_event(
            db,
            campaign,
            event_type=EVENT_GRANT_ACCEPTED,
            revision=int(campaign.current_revision),
            data={
                "grant_id": str(grant.id),
                "intent_id": str(intent.id),
                "plan_digest": plan_digest,
                "budget_limit": int(budget_limit),
            },
            correlation_id=correlation_id,
        )
        await db.flush()
        grant_id = str(grant.id)
        intent_id = str(intent.id)
    except BaseException:
        await db.rollback()
        raise

    return AuthorizedCampaign(grant_id=grant_id, intent_id=intent_id)


async def revoke_campaign_grant(
    db: AsyncSession,
    *,
    campaign_id: str,
    grant_id: str,
    expected_revision: int,
    reason: str,
    actor_id: str | None = None,
    correlation_id: str | None = None,
) -> RevokedGrant:
    """撤销授权：阻止新派发，保留在途预留，未结作业按确定顺序返回。

    已撤销的重放保持幂等：不改 ``revoked_at``、不重复追加事件。
    """
    campaign = await _lock_campaign_for_update(db, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    grant = (
        await db.execute(
            select(CampaignGrant)
            .where(
                CampaignGrant.id == grant_id,
                CampaignGrant.campaign_id == str(campaign.id),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if grant is None:
        raise HTTPException(status_code=404, detail="授权不存在")
    if int(expected_revision) != int(campaign.current_revision):
        raise HTTPException(
            status_code=409,
            detail={
                "reason": REASON_STALE_REVISION,
                "fields": ["expected_revision"],
            },
        )

    intents = (
        await db.execute(
            select(ExecutionIntent)
            .where(
                ExecutionIntent.campaign_id == str(campaign.id),
                ExecutionIntent.grant_id == str(grant.id),
                ExecutionIntent.state.in_(UNSETTLED_INTENT_STATES),
            )
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    unsettled_jobs = sorted(
        str(intent.workflow_run_id or intent.backend_ref or intent.id)
        for intent in intents
        if _is_unsettled_job_intent(intent)
    )

    if grant.revoked_at is None:
        try:
            grant.revoked_at = utcnow()
            await append_campaign_event(
                db,
                campaign,
                event_type=EVENT_GRANT_REVOKED,
                revision=int(campaign.current_revision),
                data={
                    "grant_id": str(grant.id),
                    "reason": reason,
                    "unsettled_jobs": list(unsettled_jobs),
                    "actor_id": str(actor_id) if actor_id is not None else None,
                },
                correlation_id=correlation_id,
            )
            await db.flush()
        except BaseException:
            await db.rollback()
            raise

    return RevokedGrant(
        status=REVOKE_STATUS_REVOKED,
        unsettled_jobs=tuple(unsettled_jobs),
    )


# ---------------------------------------------------------------------------
# 可恢复/幂等预留
# ---------------------------------------------------------------------------


async def lookup_intent_by_business_key(
    db: AsyncSession, business_key: str
) -> ExecutionIntent | None:
    """按业务恢复键找回唯一执行意图（启动恢复/重试路径）。"""
    return (
        await db.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.business_key == business_key)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _intent_matches_reservation(
    intent: ExecutionIntent,
    *,
    campaign_id: str,
    grant_id: str,
    plan_digest: str,
    step_key: str,
    resource: str,
    units: int,
    attempt: int = 1,
) -> bool:
    return (
        str(intent.campaign_id) == str(campaign_id)
        and str(intent.grant_id) == str(grant_id)
        and str(intent.plan_digest) == str(plan_digest)
        and str(intent.step_key) == str(step_key)
        and str(intent.resource) == str(resource)
        and int(intent.reserved_units or 0) == int(units)
        and int(intent.attempt or 1) == int(attempt)
    )


async def _find_budget_account(
    db: AsyncSession, *, grant_id: str, resource: str, lock: bool = False
) -> BudgetAccount | None:
    statement = (
        select(BudgetAccount)
        .where(
            BudgetAccount.grant_id == str(grant_id),
            BudgetAccount.resource == str(resource),
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        statement = statement.with_for_update()
    return (await db.execute(statement)).scalar_one_or_none()


async def reserve_intent(
    db: AsyncSession,
    *,
    campaign_id: str,
    grant_id: str,
    business_key: str,
    plan_digest: str,
    step_key: str,
    units: int,
    resource: str = RESOURCE_COMPUTE_UNITS,
    correlation_id: str | None = None,
    branch_id: str | None = None,
    attempt: int = 1,
) -> ReserveIntentResult:
    """按业务键幂等预留预算并写入执行意图（同事务提交）。

    同业务键重放：不可变字段一致则返回既有意图（``replayed=True``），不新增
    预算/预留/事件；字段不一致抛 ``KEY_REUSED``。新预留：校验授权未撤销且
    ``limit - reserved - spent >= units``，不足抛 ``BUDGET_CONFLICT`` 且不落
    任何半成品；写入意图、``reserve`` 流水、账户 ``reserved`` 与
    ``intent.reserved`` 事件后一并提交。异常路径回滚，保证无半成品。
    """
    units = _validate_reserve_units(units)

    existing = await lookup_intent_by_business_key(db, business_key)
    if existing is not None:
        if _intent_matches_reservation(
            existing,
            campaign_id=campaign_id,
            grant_id=grant_id,
            plan_digest=plan_digest,
            step_key=step_key,
            resource=resource,
            units=units,
            attempt=attempt,
        ):
            account = await _find_budget_account(
                db, grant_id=str(existing.grant_id), resource=str(existing.resource)
            )
            return ReserveIntentResult(
                intent=existing, replayed=True, account=account
            )
        raise CampaignRuntimeConflict(REASON_KEY_REUSED, ("business_key",))

    # 固定锁顺序：Campaign -> CampaignGrant -> BudgetAccount。
    campaign = await _lock_campaign_for_update(db, campaign_id)
    if campaign is None:
        raise CampaignRuntimeConflict(REASON_CAMPAIGN_NOT_FOUND, ("campaign_id",))

    grant = (
        await db.execute(
            select(CampaignGrant)
            .where(CampaignGrant.id == str(grant_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if grant is None or str(grant.campaign_id) != str(campaign_id):
        raise CampaignRuntimeConflict(REASON_GRANT_NOT_FOUND, ("grant_id",))
    if grant.revoked_at is not None:
        raise CampaignRuntimeConflict(REASON_GRANT_REVOKED, ("grant_id",))

    account = await _find_budget_account(
        db, grant_id=str(grant_id), resource=str(resource), lock=True
    )
    if account is None:
        raise CampaignRuntimeConflict(REASON_BUDGET_ACCOUNT_NOT_FOUND, ("resource",))
    available = int(account.limit) - int(account.reserved) - int(account.spent)
    if available < int(units):
        raise CampaignRuntimeConflict(REASON_BUDGET_CONFLICT, ("units",))

    try:
        intent = ExecutionIntent(
            campaign_id=str(campaign.id),
            grant_id=str(grant.id),
            branch_id=branch_id,
            plan_digest=plan_digest,
            step_key=step_key,
            attempt=int(attempt),
            business_key=business_key,
            state=INTENT_STATE_RESERVED,
            cancel_state=None,
            workflow_run_id=None,
            backend_ref=None,
            resource=str(resource),
            reserved_units=int(units),
        )
        db.add(intent)
        await db.flush()

        entry = BudgetEntry(
            account_id=str(account.id),
            intent_id=str(intent.id),
            resource=str(resource),
            kind=ENTRY_KIND_RESERVE,
            units=int(units),
            source_event=correlation_id,
        )
        db.add(entry)
        account.reserved = int(account.reserved) + int(units)
        await append_campaign_event(
            db,
            campaign,
            event_type=EVENT_INTENT_RESERVED,
            revision=int(campaign.current_revision),
            data={
                "intent_id": str(intent.id),
                "grant_id": str(grant.id),
                "business_key": business_key,
                "step_key": step_key,
                "plan_digest": plan_digest,
                "resource": str(resource),
                "units": int(units),
            },
            correlation_id=correlation_id,
        )
        await db.flush()
        intent_id = str(intent.id)
        account_id = str(account.id)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_violation_error(exc):
            existing = await lookup_intent_by_business_key(db, business_key)
            if existing is not None:
                if _intent_matches_reservation(
                    existing,
                    campaign_id=campaign_id,
                    grant_id=grant_id,
                    plan_digest=plan_digest,
                    step_key=step_key,
                    resource=resource,
                    units=units,
                    attempt=attempt,
                ):
                    account = await _find_budget_account(
                        db,
                        grant_id=str(existing.grant_id),
                        resource=str(existing.resource),
                    )
                    return ReserveIntentResult(
                        intent=existing, replayed=True, account=account
                    )
                raise CampaignRuntimeConflict(
                    REASON_KEY_REUSED, ("business_key",)
                ) from exc
        raise
    except BaseException:
        await db.rollback()
        raise

    stored_intent = (
        await db.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == intent_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    stored_account = (
        await db.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    stored_entry = (
        await db.execute(
            select(BudgetEntry)
            .where(
                BudgetEntry.intent_id == intent_id,
                BudgetEntry.resource == str(resource),
                BudgetEntry.kind == ENTRY_KIND_RESERVE,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return ReserveIntentResult(
        intent=stored_intent,
        replayed=False,
        account=stored_account,
        entry=stored_entry,
    )


async def reconcile_budget_account(
    db: AsyncSession,
    *,
    grant_id: str | None = None,
    account_id: str | None = None,
    resource: str = RESOURCE_COMPUTE_UNITS,
    apply: bool = False,
) -> BudgetReconciliation:
    """按流水重算预算账户并对比记录值；``apply=True`` 时修复并提交。"""
    if account_id is not None:
        statement = select(BudgetAccount).where(BudgetAccount.id == str(account_id))
    elif grant_id is not None:
        statement = select(BudgetAccount).where(
            BudgetAccount.grant_id == str(grant_id),
            BudgetAccount.resource == str(resource),
        )
    else:
        raise CampaignRuntimeConflict(
            REASON_BUDGET_ACCOUNT_NOT_FOUND, ("grant_id", "account_id")
        )
    account = (
        await db.execute(statement.execution_options(populate_existing=True))
    ).scalar_one_or_none()
    if account is None:
        raise CampaignRuntimeConflict(REASON_BUDGET_ACCOUNT_NOT_FOUND, ("grant_id",))

    entries = (
        await db.execute(
            select(BudgetEntry)
            .where(BudgetEntry.account_id == str(account.id))
            .order_by(BudgetEntry.created_at.asc(), BudgetEntry.id.asc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    computed_reserved, computed_spent = budget_totals_from_entries(entries)
    recorded_reserved = int(account.reserved or 0)
    recorded_spent = int(account.spent or 0)
    consistent = (
        recorded_reserved == computed_reserved and recorded_spent == computed_spent
    )
    if apply and not consistent:
        account.reserved = computed_reserved
        account.spent = computed_spent
        await db.commit()
        await db.refresh(account)
    return BudgetReconciliation(
        account_id=str(account.id),
        grant_id=str(account.grant_id),
        resource=str(account.resource),
        limit=int(account.limit or 0),
        recorded_reserved=recorded_reserved,
        recorded_spent=recorded_spent,
        computed_reserved=computed_reserved,
        computed_spent=computed_spent,
        consistent=consistent,
    )


# ---------------------------------------------------------------------------
# 事件流读取
# ---------------------------------------------------------------------------


async def load_campaign_events(
    db: AsyncSession, *, campaign_id: str, after: int = 0
) -> list[CampaignEvent]:
    """读取 ``seq > after`` 的持久事件，按序号升序。"""
    return list(
        (
            await db.execute(
                select(CampaignEvent)
                .where(
                    CampaignEvent.campaign_id == str(campaign_id),
                    CampaignEvent.seq > int(after),
                )
                .order_by(CampaignEvent.seq.asc())
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
    )


__all__ = [
    "AUTHORIZED_CAMPAIGN_STATUS",
    "AUTHORIZE_STATE_ACCEPTED",
    "AuthorizedCampaign",
    "BudgetReconciliation",
    "CampaignRuntimeConflict",
    "ENTRY_KINDS",
    "ENTRY_KIND_ADJUST",
    "ENTRY_KIND_RELEASE",
    "ENTRY_KIND_RESERVE",
    "ENTRY_KIND_SETTLE",
    "EVENT_GRANT_ACCEPTED",
    "EVENT_GRANT_REVOKED",
    "EVENT_INTENT_RESERVED",
    "INITIAL_AUTHORIZE_STEP_KEY",
    "INTENT_STATE_RESERVED",
    "REASON_BUDGET_ACCOUNT_NOT_FOUND",
    "REASON_BUDGET_CONFLICT",
    "REASON_CAMPAIGN_NOT_FOUND",
    "REASON_GRANT_NOT_FOUND",
    "REASON_GRANT_REVOKED",
    "REASON_KEY_REUSED",
    "REASON_PLAN_DRIFT",
    "REASON_STALE_REVISION",
    "RESOURCE_COMPUTE_UNITS",
    "REVOKE_STATUS_REVOKED",
    "ReserveIntentResult",
    "RevokedGrant",
    "UNSETTLED_INTENT_STATES",
    "append_campaign_event",
    "authorize_campaign",
    "budget_totals_from_entries",
    "build_event_envelope",
    "build_plan_payload",
    "build_scope",
    "campaign_plan_digest",
    "campaign_plan_ref",
    "campaign_scope_ref",
    "format_sse_event",
    "get_campaign_state",
    "load_campaign",
    "load_campaign_events",
    "lookup_intent_by_business_key",
    "reconcile_budget_account",
    "reserve_intent",
    "revoke_campaign_grant",
    "scope_sha256",
]
