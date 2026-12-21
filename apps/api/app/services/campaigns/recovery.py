"""Campaign 恢复与对账服务占位（DD01，Wave 1 骨架）。

覆盖租约过期回收、启动恢复、执行意图对账与迟到回调处理。恢复只依赖权威
记录与检查点，不读取原始推理文本；所有动作都经命令/桥接端口写入。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: 初始租约参数（设计 §6.4），后续可按端点时延调整。
HEARTBEAT_INTERVAL_SECONDS = 15
LEASE_TTL_SECONDS = 60
LEASE_REAP_INTERVAL_SECONDS = 30


@dataclass(frozen=True)
class RecoveryReport:
    """一次恢复/对账任务的统计回执。"""

    expired_leases: int = 0
    resumed_runs: int = 0
    reconciled_intents: int = 0
    unknown_backends: int = 0
    notes: tuple[str, ...] = ()


class RecoveryService:
    """恢复服务端口（占位，实现留待后续 Wave）。"""

    async def reap_expired_leases(self, *, now_iso: str | None = None) -> RecoveryReport:
        """回收过期租约：先核对已记录动作与工具回执，再从检查点新建 Run。"""
        raise NotImplementedError("Wave 1 skeleton: RecoveryService.reap_expired_leases")

    async def recover_on_startup(self) -> RecoveryReport:
        """进程重启后的恢复：找回已提交但未推进的运行与未决意图。"""
        raise NotImplementedError("Wave 1 skeleton: RecoveryService.recover_on_startup")

    async def reconcile_intents(self) -> RecoveryReport:
        """执行意图对账：按 run/node/attempt/shard 与后端 execution_id 找回唯一运行。"""
        raise NotImplementedError("Wave 1 skeleton: RecoveryService.reconcile_intents")

    async def handle_late_result(self, *, intent_id: str, payload: Any) -> None:
        """迟到旧结果：先履行结算，再仅按旧版本归档，不覆盖新版证据。"""
        raise NotImplementedError("Wave 1 skeleton: RecoveryService.handle_late_result")
