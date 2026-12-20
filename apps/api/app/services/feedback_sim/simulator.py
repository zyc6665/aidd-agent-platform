"""回流模拟事件处理骨架（Phase C / 设计 §6.1、§7 DD10）。

- 模拟入口只允许来源系统 ``SIMULATOR``，使用独立命名空间，永不写正式活动表；
- 幂等键为 ``(source_system, event_id)``：同键同内容返回原回执，异文进入冲突队列；
- ``record`` revision=1、无 previous_event_id、measurement 完整；``correct``/``withdraw``
  revision 连续且大于等于 2、必须给出前序与原因，withdraw 的 measurement 为空；
- 按项目/来源/record_id 锁定同一序列；前序未到的乱序事件暂存，晚到事件不得覆盖较新版本；
- 模拟事件绝不触发真实湿实验、训练或计算。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.services.campaigns.commands import CommandContext

#: 模拟操作与事件结果。
SIM_OP_RECORD = "record"
SIM_OP_CORRECT = "correct"
SIM_OP_WITHDRAW = "withdraw"
SIM_OPERATIONS: tuple[str, ...] = (SIM_OP_RECORD, SIM_OP_CORRECT, SIM_OP_WITHDRAW)

SIM_RESULT_APPLIED = "applied"
SIM_RESULT_PENDING = "pending"
SIM_RESULT_DUPLICATE = "duplicate"
SIM_RESULT_QUARANTINED = "quarantined"
SIM_RESULT_CONFLICT = "conflict"
SIM_RESULTS: tuple[str, ...] = (
    SIM_RESULT_APPLIED,
    SIM_RESULT_PENDING,
    SIM_RESULT_DUPLICATE,
    SIM_RESULT_QUARANTINED,
    SIM_RESULT_CONFLICT,
)

#: 模拟命名空间与契约标识。
SIMULATION_SOURCE_SYSTEM = "SIMULATOR"
SIMULATION_NAMESPACE = "SIMULATOR"
FEEDBACK_ENVELOPE_KIND = "FeedbackEnvelope@1"
MEASUREMENT_SCHEMA_KIND = "MeasurementReturned@1"

#: 幂等/顺序/隔离策略常量。
SIM_IDEMPOTENCY_FIELDS: tuple[str, ...] = ("source_system", "event_id")
SIM_REVISION_RECORD = 1
SIM_REVISION_MIN_CORRECT = 2
SIM_OUT_OF_ORDER_STAGED = True
SIM_LATE_EVENT_OVERWRITES_NEWER = False
SIM_HEAD_CONDITIONAL_UPDATE = True
SIM_SAME_KEY_SAME_CONTENT_RETURNS_ORIGINAL = True
SIM_SAME_KEY_DIFF_CONTENT_QUARANTINED = True
SIM_NEVER_WRITES_FORMAL_ACTIVITY_TABLE = True
SIM_PRODUCES_ONLY_SIM_RECEIPTS = True
SIM_ALLOWS_REAL_WET_LAB = False
SIM_ALLOWS_REAL_TRAINING = False
SIM_ALLOWS_REAL_COMPUTE = False


@dataclass(frozen=True, slots=True)
class FeedbackEnvelope:
    """FeedbackEnvelope@1：包裹旧 MeasurementReturned@1 的模拟反馈事件。"""

    kind: str
    op: str
    source_system: str
    project_id: str
    record_id: str
    event_id: str
    revision: int
    previous_event_id: str | None
    reason: str
    measurement: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class FeedbackEventReceipt:
    """模拟事件受理回执（applied/pending/duplicate/quarantined/conflict）。"""

    event_id: str
    status: str = SIM_RESULT_PENDING
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class SimulationRecord:
    """模拟记录当前视图：修订、状态、事件序列与影响清单。"""

    record_id: str
    revision: int
    status: str
    events: tuple[str, ...] = ()
    impacts: tuple[str, ...] = ()


class FeedbackSimulator:
    """回流模拟器端口（占位，实现留待后续 Wave）。"""

    async def submit_event(
        self,
        context: CommandContext,
        envelope: FeedbackEnvelope,
    ) -> FeedbackEventReceipt:
        """接收并校验隔离模拟事件；同键同内容返回原回执，异文冲突。"""
        raise NotImplementedError("Wave 1 skeleton: FeedbackSimulator.submit_event")

    async def get_record(
        self,
        context: CommandContext,
        *,
        record_id: str,
    ) -> SimulationRecord:
        """读取模拟记录的事件序列、当前有效性与影响清单。"""
        raise NotImplementedError("Wave 1 skeleton: FeedbackSimulator.get_record")


__all__ = [
    "FEEDBACK_ENVELOPE_KIND",
    "MEASUREMENT_SCHEMA_KIND",
    "SIM_ALLOWS_REAL_COMPUTE",
    "SIM_ALLOWS_REAL_TRAINING",
    "SIM_ALLOWS_REAL_WET_LAB",
    "SIM_HEAD_CONDITIONAL_UPDATE",
    "SIM_IDEMPOTENCY_FIELDS",
    "SIM_LATE_EVENT_OVERWRITES_NEWER",
    "SIM_NEVER_WRITES_FORMAL_ACTIVITY_TABLE",
    "SIM_OPERATIONS",
    "SIM_OP_CORRECT",
    "SIM_OP_RECORD",
    "SIM_OP_WITHDRAW",
    "SIM_OUT_OF_ORDER_STAGED",
    "SIM_PRODUCES_ONLY_SIM_RECEIPTS",
    "SIM_RESULTS",
    "SIM_RESULT_APPLIED",
    "SIM_RESULT_CONFLICT",
    "SIM_RESULT_DUPLICATE",
    "SIM_RESULT_PENDING",
    "SIM_RESULT_QUARANTINED",
    "SIM_REVISION_MIN_CORRECT",
    "SIM_REVISION_RECORD",
    "SIM_SAME_KEY_DIFF_CONTENT_QUARANTINED",
    "SIM_SAME_KEY_SAME_CONTENT_RETURNS_ORIGINAL",
    "SIMULATION_NAMESPACE",
    "SIMULATION_SOURCE_SYSTEM",
    "FeedbackEnvelope",
    "FeedbackEventReceipt",
    "FeedbackSimulator",
    "SimulationRecord",
]
