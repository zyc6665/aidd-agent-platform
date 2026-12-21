"""Campaign 事件序号与续读游标的纯工具（DD01，不依赖数据库与网络）。

约定（设计 §7.2）：
- 每个事件至少有 campaign_id、seq、revision、type、at、correlation_id、data；
- 事件序号在 Campaign 内单调递增，心跳不占序号；
- 客户端先取快照，再携带 ``after`` / ``Last-Event-ID`` 续读，``seq <= 游标`` 直接丢弃，
  发现缺口应补读，游标过期返回 410 并刷新快照。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

#: 续读游标过期时上层应返回 HTTP 410 的机器码语义。
EVENT_CURSOR_EXPIRED = "CURSOR_EXPIRED"
#: 发生事件缺口时上层应补读的机器码语义。
EVENT_GAP_DETECTED = "GAP_DETECTED"

#: A 阶段事件类型示例。
EVENT_CAMPAIGN_CREATED = "campaign.created"
EVENT_REVISION_CREATED = "campaign.revision_created"
EVENT_GRANT_ACCEPTED = "campaign.grant_accepted"
EVENT_PLAN_PREVIEWED = "campaign.plan_previewed"
EVENT_INPUT_RECEIVED = "campaign.input_received"
EVENT_INTENT_SETTLED = "campaign.intent_settled"
EVENT_RECOMMENDATION_READY = "campaign.recommendation_ready"


@dataclass(frozen=True)
class EventCursor:
    """事件续读游标：表示调用方已消费到的最大序号。"""

    last_seq: int = 0

    def __post_init__(self) -> None:
        if self.last_seq < 0:
            raise ValueError("last_seq must be non-negative")

    @classmethod
    def parse(cls, raw: str | int | None) -> "EventCursor":
        """解析 ``after`` 查询参数或 ``Last-Event-ID`` 头；非法值按 0 处理。"""
        if raw is None or raw == "":
            return cls(0)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return cls(0)
        return cls(max(value, 0))

    @property
    def next_expected(self) -> int:
        """下一条期望事件的序号。"""
        return self.last_seq + 1

    def advance(self, seq: int) -> "EventCursor":
        """消费一条事件后推进游标；回退的旧序号不改变游标。"""
        return EventCursor(max(self.last_seq, seq))


@dataclass(frozen=True)
class EventEnvelope:
    """持久事件的传输结构；data 仅含摘要与引用，不含原始敏感输入。"""

    campaign_id: str
    seq: int
    revision: int
    event_type: str
    at: str
    correlation_id: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        """转换为对外 JSON 结构。"""
        return {
            "campaign_id": self.campaign_id,
            "seq": self.seq,
            "revision": self.revision,
            "type": self.event_type,
            "at": self.at,
            "correlation_id": self.correlation_id,
            "data": dict(self.data),
        }


def next_seq(current_seq: int) -> int:
    """在 Campaign 当前序号基础上分配下一个事件序号（心跳不调用此函数）。"""
    if current_seq < 0:
        raise ValueError("current_seq must be non-negative")
    return current_seq + 1


def filter_after_cursor(
    events: Iterable[EventEnvelope],
    cursor: EventCursor,
) -> list[EventEnvelope]:
    """丢弃不晚于游标的事件，并按序号升序返回。"""
    kept = [event for event in events if event.seq > cursor.last_seq]
    kept.sort(key=lambda event: event.seq)
    return kept


def has_gap(events: Iterable[EventEnvelope], cursor: EventCursor) -> bool:
    """判断给定事件流相对游标是否存在序号缺口。"""
    expected = cursor.next_expected
    for event in sorted(events, key=lambda item: item.seq):
        if event.seq > cursor.last_seq:
            if event.seq != expected:
                return True
            expected += 1
    return False


__all__ = [
    "EVENT_CAMPAIGN_CREATED",
    "EVENT_CURSOR_EXPIRED",
    "EVENT_GAP_DETECTED",
    "EVENT_GRANT_ACCEPTED",
    "EVENT_INPUT_RECEIVED",
    "EVENT_INTENT_SETTLED",
    "EVENT_PLAN_PREVIEWED",
    "EVENT_RECOMMENDATION_READY",
    "EVENT_REVISION_CREATED",
    "EventCursor",
    "EventEnvelope",
    "filter_after_cursor",
    "has_gap",
    "next_seq",
]
