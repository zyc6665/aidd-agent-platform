"""隔离分析执行器骨架（Phase C / 设计 §3.1 DD08）。

Sandbox Runner 只负责：拉起隔离实例、准备限定输入、回收指定输出与查询状态。
硬性隔离约束（任何实现都不得放宽）：

- 默认关闭网络（``DEFAULT_NETWORK_DISABLED``），禁止任意联网安装；
- 只读根文件系统（``READ_ONLY_ROOT``），仅指定输出区域可回收；
- 禁止宿主挂载与平台凭据进入实例；
- 禁止回退到原宿主 Python 执行器；
- 实际隔离能力不可验证时只允许存储提案，不得执行代码（无隔离回执只允许提案）；
- 进程、存储、CPU 与墙钟上限由服务端授权与执行器上限交集决定。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

#: 隔离执行约束常量。
DEFAULT_NETWORK_DISABLED = True
READ_ONLY_ROOT = True
ALLOW_NETWORK_INSTALL = False
HOST_MOUNTS_ALLOWED = False
PLATFORM_CREDENTIALS_IN_SANDBOX = False
ALLOW_HOST_PYTHON_FALLBACK = False
REQUIRE_ISOLATION_RECEIPT = True
PROPOSAL_ONLY_WITHOUT_ISOLATION = True

#: 允许进入实例的输入模式（只读）。
INPUT_MODE_READ_ONLY = "read_only"
NETWORK_MODE_DISABLED = "disabled"


class SandboxUnavailableError(RuntimeError):
    """隔离能力不可验证/执行器不可用时抛出；此时只允许保存分析提案。"""

    def __init__(self, reason: str = "sandbox isolation unavailable") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SandboxIsolationReceipt:
    """隔离能力核验回执；没有该回执只能存储提案，不能进入执行。"""

    isolation_ref: str
    runner_ref: str
    verified: bool
    read_only_root: bool = READ_ONLY_ROOT
    network_enabled: bool = not DEFAULT_NETWORK_DISABLED
    host_mounts: tuple[str, ...] = ()
    platform_credentials_mounted: bool = False
    issued_at: str | None = None


class SandboxRunner(Protocol):
    """隔离执行器抽象端口（拉起实例/准备输入/回收输出/查询状态/回收空间）。"""

    async def launch(self, spec: Mapping[str, Any]) -> SandboxIsolationReceipt:
        """按 AnalysisSpec 拉起非特权隔离实例并返回隔离能力回执。"""
        ...

    async def prepare_inputs(
        self,
        run_ref: str,
        input_refs: Sequence[str],
    ) -> Mapping[str, str]:
        """只读准备限定输入，返回输入引用到实例内路径的映射。"""
        ...

    async def collect_outputs(
        self,
        run_ref: str,
        output_slot: str,
    ) -> Sequence[str]:
        """仅从指定输出区域回收输出文件引用，不读取宿主路径。"""
        ...

    async def query_status(self, run_ref: str) -> Mapping[str, Any]:
        """查询实例/运行状态与隔离回执，供后端对账使用。"""
        ...

    async def reclaim(self, run_ref: str) -> None:
        """回收临时空间与实例，保留受控诊断信息。"""
        ...


__all__ = [
    "ALLOW_HOST_PYTHON_FALLBACK",
    "ALLOW_NETWORK_INSTALL",
    "DEFAULT_NETWORK_DISABLED",
    "HOST_MOUNTS_ALLOWED",
    "INPUT_MODE_READ_ONLY",
    "NETWORK_MODE_DISABLED",
    "PLATFORM_CREDENTIALS_IN_SANDBOX",
    "PROPOSAL_ONLY_WITHOUT_ISOLATION",
    "READ_ONLY_ROOT",
    "REQUIRE_ISOLATION_RECEIPT",
    "SandboxIsolationReceipt",
    "SandboxRunner",
    "SandboxUnavailableError",
]
