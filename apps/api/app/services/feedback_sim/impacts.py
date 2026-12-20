"""模拟修订影响清单骨架（Phase C / 设计 §6.1、§7 DD10）。

更正/撤回只影响相关引用：旧建议显示来源变更并标为需复核，人工决定保持原样；
不重新发起计算、不自动训练、不触发真实湿实验，也不创建任何真实作业。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.campaigns.commands import CommandContext

#: 影响清单语义常量。
IMPACT_ONLY_RELATED_REFS_AFFECTED = True
IMPACT_OLD_RECOMMENDATIONS_MARK_REVIEW = True
IMPACT_HUMAN_DECISIONS_UNCHANGED = True
IMPACT_RECOMPUTES_NOTHING = True
IMPACT_TRIGGERS_NO_TRAINING = True
IMPACT_TRIGGERS_NO_REAL_WET_LAB = True
IMPACT_REVIEW_FLAG = "needs_review"
IMPACT_NO_REAL_JOBS = True


@dataclass(frozen=True, slots=True)
class ImpactPage:
    """影响清单分页结果（cursor/limit）。"""

    items: tuple[str, ...] = ()
    next_cursor: str | None = None


class ImpactService:
    """影响清单服务端口（占位，实现留待后续 Wave）。"""

    async def list_impacts(
        self,
        context: CommandContext,
        *,
        event_id: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ImpactPage:
        """按 event_id 分页读取受影响引用、复核标记与水位。"""
        raise NotImplementedError("Wave 1 skeleton: ImpactService.list_impacts")


__all__ = [
    "IMPACT_HUMAN_DECISIONS_UNCHANGED",
    "IMPACT_NO_REAL_JOBS",
    "IMPACT_ONLY_RELATED_REFS_AFFECTED",
    "IMPACT_OLD_RECOMMENDATIONS_MARK_REVIEW",
    "IMPACT_RECOMPUTES_NOTHING",
    "IMPACT_REVIEW_FLAG",
    "IMPACT_TRIGGERS_NO_REAL_WET_LAB",
    "IMPACT_TRIGGERS_NO_TRAINING",
    "ImpactPage",
    "ImpactService",
]
