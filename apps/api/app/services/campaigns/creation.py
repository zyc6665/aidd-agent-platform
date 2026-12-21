"""Campaign 创建服务（DEV01）。

创建入口是 Campaign 权威记录的首个写入点：在同一事务内写入
``Campaign``、初始 ``CampaignRevision``（revision=1）以及主研究线程
``AgentSession``（``status="research"``）。主线程与快捷会话共用
``agent_sessions`` 表，靠状态与 ``state.research_mode`` 标识，快捷会话
接口会把这些线程视为不存在（见 ``api/v1/agent.py``）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.models.campaigns import Campaign, CampaignRevision
from app.services.campaigns.policy import canonical_json

#: 研究主线程在 ``agent_sessions.status`` 上的保留取值。
RESEARCH_SESSION_STATUS = "research"

#: Campaign 初始状态：尚未授权，处于草案阶段。
INITIAL_CAMPAIGN_STATUS = "draft"


@dataclass(frozen=True)
class CreatedCampaign:
    """创建命令的业务回执（与契约 CampaignCreateResponse 字段一致）。"""

    campaign_id: str
    thread_id: str
    revision: int


def campaign_revision_digest(*, goal: str, snapshot_ref: str) -> str:
    """对 ``(goal, snapshot_ref)`` 做稳定序列化后计算 sha256 摘要。"""
    payload = {"goal": goal, "snapshot_ref": snapshot_ref}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


async def create_campaign(
    db: AsyncSession,
    *,
    project_id: str,
    actor_id: str,
    goal: str,
    snapshot_ref: str,
) -> CreatedCampaign:
    """在同一事务内创建 Campaign、初始 Revision 与主线程并返回引用。

    调用方负责项目成员权限校验与请求级幂等；本函数只做数据写入与提交，
    任一步失败都会让整个事务回滚（不会留下半个 Campaign）。
    """
    campaign = Campaign(
        project_id=project_id,
        owner_id=actor_id,
        status=INITIAL_CAMPAIGN_STATUS,
        current_revision=1,
        event_seq=0,
    )
    db.add(campaign)
    # 主键由列默认值在 flush 时生成，子记录与线程状态需要引用它。
    await db.flush()

    revision = CampaignRevision(
        campaign_id=str(campaign.id),
        revision=1,
        goal=goal,
        snapshot_ref=snapshot_ref,
        digest=campaign_revision_digest(goal=goal, snapshot_ref=snapshot_ref),
        actor_id=actor_id,
        hard={},
        preferences={},
    )
    db.add(revision)

    thread = AgentSession(
        project_id=project_id,
        user_id=actor_id,
        title=goal[:200],
        status=RESEARCH_SESSION_STATUS,
        state={
            "research_mode": True,
            "campaign_id": str(campaign.id),
            "revision": 1,
            "thread_role": "lead",
        },
    )
    db.add(thread)
    await db.commit()
    await db.refresh(campaign)
    await db.refresh(thread)

    return CreatedCampaign(
        campaign_id=str(campaign.id),
        thread_id=str(thread.id),
        revision=int(revision.revision),
    )


__all__ = [
    "CreatedCampaign",
    "INITIAL_CAMPAIGN_STATUS",
    "RESEARCH_SESSION_STATUS",
    "campaign_revision_digest",
    "create_campaign",
]
