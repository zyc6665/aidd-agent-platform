"""五组建议组装占位（DD12 / DD09，Wave 1 骨架）。

按项目规则在合格池内确定可选集合，固定五组输出：
- ``stable`` 稳妥：先已支持系列且满足合格条件；
- ``explore`` 探索：满足硬条件但需探索理由；
- ``alternate`` 替补：满足硬条件但未占名额，标原因；
- ``needs_evidence`` 待补证：证据缺失、条件不兼容或母体未定；
- ``eliminated`` 淘汰：可比但违反明确硬条件。

满足硬条件但无合格候选时保留空缺；同一分子只占一个推荐名额。
建议版本不可变，当前版本指针以期望版本条件更新。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: 五组固定键名。
GROUP_STABLE = "stable"
GROUP_EXPLORE = "explore"
GROUP_ALTERNATE = "alternate"
GROUP_NEEDS_EVIDENCE = "needs_evidence"
GROUP_ELIMINATED = "eliminated"
RECOMMENDATION_GROUPS: tuple[str, ...] = (
    GROUP_STABLE,
    GROUP_EXPLORE,
    GROUP_ALTERNATE,
    GROUP_NEEDS_EVIDENCE,
    GROUP_ELIMINATED,
)

#: 建议版本状态。
REC_ASSEMBLING = "assembling"
REC_PARTIAL = "partial"
REC_READY = "ready"
REC_SUPERSEDED = "superseded"


@dataclass(frozen=True)
class RecommendationCandidate:
    """单个候选的建议归属与依据引用。"""

    candidate_id: str
    group: str
    reason: str | None = None
    evidence_refs: tuple[str, ...] = ()
    series_key: str | None = None
    metrics: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecommendationGroups:
    """一份不可变的建议版本内容（按固定五组组织）。"""

    campaign_id: str
    version: int
    revision: int
    evidence_id: str
    policy_ref: str | None = None
    prior_id: str | None = None
    status: str = REC_ASSEMBLING
    groups: Mapping[str, tuple[RecommendationCandidate, ...]] = field(default_factory=dict)


class RecommendationService:
    """建议组装服务端口（占位，实现留待后续 Wave）。"""

    async def assemble_recommendations(
        self,
        *,
        campaign_id: str,
        revision: int,
        evidence_id: str,
        candidates: Sequence[Mapping[str, Any]] = (),
        policy: Mapping[str, Any] | None = None,
    ) -> RecommendationGroups:
        """按项目规则把候选分入五组并生成固定建议版本。"""
        raise NotImplementedError("Wave 1 skeleton: assemble_recommendations")

    async def get_recommendation(self, *, version: int) -> RecommendationGroups:
        """读取固定的建议版本（支持回看旧版，不被新版覆盖）。"""
        raise NotImplementedError("Wave 1 skeleton: get_recommendation")
