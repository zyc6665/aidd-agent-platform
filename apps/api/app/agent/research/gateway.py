"""模型网关协议与本地替身。

接口口径来自设计文档 §3.3：
- ``describe(deployment_id)`` 返回供应商适配器、模型与量化版本、最大输入输出、
  工具、结构化、并行、流式、区域与队列限制；
- ``generate(frame, tools, schema, deadline)`` 产出显示增量、动作、用量、完成或
  类型化错误；工具调用不可用时退到单个结构化 JSON 并严格校验；
- ``cancel(call_id)`` 只针对推理，不影响已提交的计算。

模型网关负责在无授权端点时停止对应调用（数据驻留规则），客户端声明的模型
必须在服务端允许列表中。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from app.agent.research.context import ContextFrame


class ModelGateway(Protocol):
    """模型推理网关的抽象端口（可注入本地替身或真实适配器）。"""

    async def describe(self, deployment_id: str) -> Mapping[str, Any]:
        """返回部署端点的能力描述（模型版本、限制、流式/结构化支持等）。"""
        ...

    async def generate(
        self,
        frame: ContextFrame,
        tools: Sequence[Mapping[str, Any]],
        schema: Mapping[str, Any],
        deadline: float,
    ) -> Mapping[str, Any]:
        """调用模型产出动作/增量/用量/完成或类型化错误。

        参数：
            frame: 服务端构造的上下文帧。
            tools: 当前角色与授权下可见的工具契约列表。
            schema: 期望输出的结构化 Schema。
            deadline: 本次调用的截止时间（单调时钟秒）。
        """
        ...


class StubModelGateway:
    """本地替身网关：仅供本地开发/测试注入，结果须在页面明确标识。

    Phase A 暂不实现任何推理与解析逻辑，所有方法均抛出 ``NotImplementedError``。
    """

    async def describe(self, deployment_id: str) -> Mapping[str, Any]:
        """返回本地替身的能力描述（Wave 1 骨架未实现）。"""
        raise NotImplementedError("Wave 1 skeleton")

    async def generate(
        self,
        frame: ContextFrame,
        tools: Sequence[Mapping[str, Any]],
        schema: Mapping[str, Any],
        deadline: float,
    ) -> Mapping[str, Any]:
        """本地替身生成（Wave 1 骨架未实现）。"""
        raise NotImplementedError("Wave 1 skeleton")
