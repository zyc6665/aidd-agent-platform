"""下一轮草案服务骨架（Phase C / 设计 §5、§7 C18）。

按最新有效证据水位生成草案：不创建真实作业（``new_jobs = 0``），不自动继承旧授权，
只生成可回放/待人工确认的下一轮草案；旧授权不自动继承，需重新预演与授权。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.campaigns.commands import CommandContext

#: 下一轮草案约束常量。
NEXT_ROUND_CREATES_JOBS = False
NEXT_ROUND_NEW_JOBS = 0
NEXT_ROUND_INHERITS_AUTHORIZATION = False
NEXT_ROUND_REQUIRES_REPLAY_CONFIRMATION = True
NEXT_ROUND_REQUIRES_HUMAN_CONFIRMATION = True
NEXT_ROUND_DEFAULT_STATE = "draft"


@dataclass(frozen=True, slots=True)
class RoundDraft:
    """下一轮草案摘要（对应契约 round-drafts 响应 data）。"""

    draft_ref: str
    state: str = NEXT_ROUND_DEFAULT_STATE
    new_jobs: int = NEXT_ROUND_NEW_JOBS
    revision: int = 0
    requires_replay_confirmation: bool = NEXT_ROUND_REQUIRES_REPLAY_CONFIRMATION


class NextRoundService:
    """下一轮草案服务端口（占位，实现留待后续 Wave）。"""

    async def propose_draft(
        self,
        context: CommandContext,
        *,
        expected_revision: int,
        source_ref: str,
        watermark: int,
        diff_ref: str,
    ) -> RoundDraft:
        """按水位与差异生成下一轮草案；不建作业、不继承旧授权，需重放/人工确认。"""
        raise NotImplementedError("Wave 1 skeleton: NextRoundService.propose_draft")


__all__ = [
    "NEXT_ROUND_CREATES_JOBS",
    "NEXT_ROUND_DEFAULT_STATE",
    "NEXT_ROUND_INHERITS_AUTHORIZATION",
    "NEXT_ROUND_NEW_JOBS",
    "NEXT_ROUND_REQUIRES_HUMAN_CONFIRMATION",
    "NEXT_ROUND_REQUIRES_REPLAY_CONFIRMATION",
    "NextRoundService",
    "RoundDraft",
]
