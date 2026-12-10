"""Derive a workflow run's effective timeout from its canvas.

Q-07：单个 run 的预算不能再用一个固定的 12 小时，否则 72 小时的 MD 节点会在
第 13 小时被父 run 判失败，而子任务仍按自己的契约继续烧算力。

预算口径：

    effective = min(
        max(
            WORKFLOW_RUN_TIMEOUT_SECONDS,                 # 兜底下限（默认 12h）
            ceil(关键路径秒数 × WORKFLOW_RUN_TIMEOUT_BUFFER_RATIO),
        ),
        max(                                          # 病态图保护上限
            TASK_TIMEOUT_MAX_SECONDS × MAX_LOOP_ITERATIONS
            × WORKFLOW_RUN_TIMEOUT_BUFFER_RATIO × 2,
            兜底下限,
        ),
    )

上限取「单个合法 loop 节点理论上限」的 2 倍：``workflow_validation`` 把
``max_iterations`` 限制在 100、单任务限制在 ``TASK_TIMEOUT_MAX_SECONDS``
（默认 7 天），再乘缓冲系数和 2 倍余量。任何单个合法 loop/map 节点都不会
被截断；只有「数百个 7 天节点串行」这类病态画布才会触顶。

关键路径是**串行链上工具时限之和**；并行分支（例如 MD 与自由能都从同一个
上游节点出发）取 max 而不是 sum，因为它们可以同时跑。工具时限的唯一真源是
``platform_tool_seeding.TOOL_TIMEOUT_MINUTES``，本模块只读不写；调用方可以
传入数据库里的真实 ``resource_profile.timeout_minutes`` 覆盖平台表（自定义/
用户工具不在平台表里，不能按默认 60 分钟估）。

控制流节点的预算（Q-07 返修 P1-1）：

* ``loop``：``max_iterations × body 关键路径``。body 在每次迭代内并发执行，
  迭代之间串行，因此单轮取 body 各工具预算的 max。
* ``map``：``ceil(N / max_parallelism) × 单件工具预算``。map 子任务按
  ``max_parallelism`` 分批创建、批与批之间串行，总耗时与运行时并发口径
  一致。N 由调用方从 run 状态解析（``node_states.map_total`` 或
  ``input_files`` 的列表长度）；map 尚未开始时 N 未知，先按 1 批估算，
  ``map_total`` 落库后的下一轮巡检会自动按真实件数放宽。这里显式解析 map
  节点自己的工具，而不是依赖 materialize 恰好写入 ``tool_slug`` 让
  ``is_tool_node()`` 意外为真。
* 其他非工具节点（input/condition）不占时限。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from app.common.exceptions import ValidationException
from app.config import settings
from app.services.platform_tool_seeding import timeout_minutes_for
from app.services.workflow_validation import (
    is_loop_node,
    is_map_node,
    is_tool_node,
    node_id,
    workflow_dependency_map,
    workflow_nodes,
)


DEFAULT_BUFFER_RATIO = 1.2
# loop 节点未写 max_iterations 时与运行时调度保持一致（workflow_loop_scheduler）。
DEFAULT_LOOP_ITERATIONS = 10
# map 节点未写 max_parallelism 时与运行时调度保持一致（workflow_map_scheduler）。
DEFAULT_MAP_PARALLELISM = 10
# ``workflow_validation`` 对 loop 迭代次数的硬上限。推导上限按它计算，
# 保证任何单个合法 loop 节点（含默认 10 轮 × 72h）都不会被截断。
MAX_LOOP_ITERATIONS = 100
# 推导预算的图规模上限：超时推导在 ``with_for_update`` 持锁期间执行，必须
# 对 O(V+E) 与最终数值都有界，避免一张病态大图把巡检锁住或推出数月预算。
# ``loop`` 的 body 子节点同样计入（展开后递归统计）。
MAX_DERIVABLE_NODES = 512
MAX_DERIVABLE_EDGES = 2048
# 推导值上限相对「单个合法 loop 节点理论上限」的余量。取 2 倍，让上限内的
# loop 节点即使再串一个上游节点也不会被截断。
DERIVED_TIMEOUT_CAP_MARGIN = 2.0


def _positive_int(value: Any) -> int | None:
    """把配置值解析为正整数；布尔值/非数字/非正数返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _non_negative_int(value: Any) -> int | None:
    """解析非负整数；``0`` 是合法值（map 的空集合即 0 件），缺失才返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _clamp_timeout_minutes(minutes: int) -> int:
    """按 ``TASK_TIMEOUT_MAX_SECONDS`` 截断单工具时限（与资源调度口径一致）。"""
    max_seconds = int(getattr(settings, "TASK_TIMEOUT_MAX_SECONDS", 0) or 0)
    if max_seconds <= 0:
        return minutes
    return min(minutes, max(1, max_seconds // 60))


def _tool_budget_seconds(
    node: dict[str, Any],
    *,
    tool_timeout_minutes: Mapping[str, int] | None = None,
) -> float:
    """单个工具节点的预算秒数。

    ``tool_timeout_minutes`` 是调用方从数据库取到的真实时限索引（slug 或
    tool_id -> 分钟），优先于平台工具表；自定义/用户工具只有走这条路径才能
    拿到真实 ``resource_profile.timeout_minutes``，而不是默认 60 分钟。
    """
    slug = str(node.get("tool_slug") or "").strip()
    if slug:
        minutes = None
        if tool_timeout_minutes is not None:
            minutes = tool_timeout_minutes.get(slug)
        if minutes is None:
            minutes = timeout_minutes_for(slug)
        return float(_clamp_timeout_minutes(int(minutes))) * 60.0

    tool_id = str(node.get("tool_id") or "").strip()
    if tool_id and tool_timeout_minutes is not None:
        minutes = tool_timeout_minutes.get(tool_id)
        if minutes is not None:
            return float(_clamp_timeout_minutes(int(minutes))) * 60.0
    return 0.0


def _map_batch_count(
    node: dict[str, Any],
    map_item_counts: Mapping[str, int] | None,
) -> int:
    """map 节点的串行批次数：``ceil(N / max_parallelism)``。

    N 优先取调用方从 run 状态解析出的实际件数；map 尚未开始时 N 未知，
    先按 1 批估算（此时活动锚点由上游子任务维持，``map_total`` 落库后的
    下一轮巡检会拿到真实件数）。空集合不占预算。
    """
    count: int | None = None
    if map_item_counts is not None:
        current = node_id(node)
        if current:
            count = _non_negative_int(map_item_counts.get(current))
    if count is None:
        count = 1
    if count <= 0:
        return 0
    parallelism = (
        _positive_int(node.get("max_parallelism")) or DEFAULT_MAP_PARALLELISM
    )
    return int(math.ceil(count / parallelism))


def _node_budget_seconds(
    node: dict[str, Any],
    *,
    tool_timeout_minutes: Mapping[str, int] | None = None,
    map_item_counts: Mapping[str, int] | None = None,
) -> float:
    """单个节点的预算秒数（含 loop/map 的展开预算）。"""
    if is_loop_node(node):
        body = node.get("body")
        if not isinstance(body, list):
            return 0.0
        # body 在单次迭代内全部并发调度，迭代之间串行：取 max 而不是 sum。
        iteration_budget = max(
            (
                _tool_budget_seconds(
                    child, tool_timeout_minutes=tool_timeout_minutes
                )
                for child in body
                if isinstance(child, dict)
            ),
            default=0.0,
        )
        iterations = (
            _positive_int(node.get("max_iterations")) or DEFAULT_LOOP_ITERATIONS
        )
        return iteration_budget * iterations
    if is_map_node(node):
        # 批与批之间串行：总预算 = 批次数 × 单件预算。显式解析自己的工具，
        # 不依赖 is_tool_node 的偶然判定。
        item_budget = _tool_budget_seconds(
            node, tool_timeout_minutes=tool_timeout_minutes
        )
        return item_budget * _map_batch_count(node, map_item_counts)
    if not is_tool_node(node):
        return 0.0
    return _tool_budget_seconds(node, tool_timeout_minutes=tool_timeout_minutes)


def validate_derivable_definition(definition: dict[str, Any]) -> None:
    """拒绝结构自相矛盾或规模超限的图。

    ``workflow_dependency_map`` 会校验重复 ID、悬空边、未知节点引用，
    ``workflow_edges`` 会校验 edges 类型；但 ``workflow_edges`` 对非对象边
    是静默过滤的，若不在这里拦住，「边列表里混入字符串」会被当成没有这条
    边继续算预算（单 MD 图退化为 311,040s 而不是 12h）。这类结构性错误
    **不可降级**——用剩余节点/边算出的数值只是看起来合理，必须整体交给
    外层兜底（12h 下限）。

    节点上限按**展开 loop body 后**的总数统计：超时推导与工具时限查询都在
    ``with_for_update`` 持锁期间执行，只限制顶层节点会被「1 个 loop + 数万
    个 body 子节点」绕过，让持锁事务做数十万元素的 ``Tool.slug.in_(...)``
    （Q-07 复审 P2）。调用方应先用本函数校验，再查工具。
    """
    raw_nodes = definition.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValidationException("Workflow definition must include nodes")
    if any(not isinstance(node, dict) for node in raw_nodes):
        raise ValidationException("Workflow node must be an object")

    # 迭代展开（不用递归，避免病态嵌套触发 RecursionError）；超过上限立刻
    # 停止，统计本身也不会被超大 body 拖住。
    expanded = 0
    stack = list(raw_nodes)
    while stack:
        current = stack.pop()
        if not isinstance(current, dict):
            continue
        expanded += 1
        if expanded > MAX_DERIVABLE_NODES:
            raise ValidationException(
                "Workflow definition has too many nodes (expanded body "
                f"count >{MAX_DERIVABLE_NODES})"
            )
        body = current.get("body")
        if isinstance(body, list):
            stack.extend(body)

    raw_edges = definition.get("edges", [])
    if not isinstance(raw_edges, list):
        raise ValidationException("Workflow definition edges must be a list")
    if len(raw_edges) > MAX_DERIVABLE_EDGES:
        raise ValidationException(
            f"Workflow definition has too many edges (>{MAX_DERIVABLE_EDGES})"
        )
    if any(not isinstance(edge, dict) for edge in raw_edges):
        raise ValidationException("Workflow edge must be an object")


def _explicit_dependency_ids(
    definition: dict[str, Any],
    *,
    indexed_node_ids: set[str],
) -> dict[str, set[str]]:
    """只按画布显式 ``edges`` 构建依赖图；边不可用时抛校验异常。

    这是依赖映射失败后的降级路径（Q-31）：边列表类型、元素类型、端点
    引用任何一项不合法，都说明显式结构同样不可信，调用方必须退回 12h。
    """
    raw_edges = definition.get("edges", [])
    if not isinstance(raw_edges, list):
        raise ValidationException("Workflow definition edges must be a list")

    dependencies: dict[str, set[str]] = {current: set() for current in indexed_node_ids}
    for edge in raw_edges:
        if not isinstance(edge, dict):
            raise ValidationException("Workflow edge must be an object")
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if source not in indexed_node_ids or target not in indexed_node_ids:
            raise ValidationException("Workflow edge references unknown node")
        dependencies[target].add(source)
    return dependencies


def _dependency_ids(
    definition: dict[str, Any],
    *,
    indexed_node_ids: set[str],
) -> dict[str, set[str]]:
    """返回节点依赖图，**包含 condition 的分支边**。

    ``workflow_dependency_map`` 出于调度需要刻意忽略 condition 的 true/false
    分支边（运行时只会走其中一条）；但做超时推导时两条分支都可能被执行，
    必须都算进关键路径，故这里把原始 edges 再并进来。

    ``workflow_dependency_map`` 的 ``ValidationException`` 由调用方识别为
    结构矛盾并整体回退到 ``WORKFLOW_RUN_TIMEOUT_SECONDS``；本函数只负责
    把显式 edges 并入依赖图，不吞异常（Q-31 的降级路径由调用方另行处理）。
    """
    dependencies: dict[str, set[str]] = {current: set() for current in indexed_node_ids}
    for target, sources in workflow_dependency_map(definition).items():
        if target in dependencies:
            dependencies[target].update(sources)

    for target, sources in _explicit_dependency_ids(
        definition, indexed_node_ids=indexed_node_ids
    ).items():
        dependencies[target].update(sources)
    return dependencies


def _critical_path_seconds(
    dependencies: dict[str, set[str]],
    weights: dict[str, float],
) -> float:
    """DAG 上带节点权重的关键路径（最长路径）秒数。

    并行分支天然取 max：一个节点的起始时间取所有前驱的最晚完成时间。
    若图存在环（正常创建流程会拒绝），返回 0 让调用方退回兜底下限。
    """
    dependents: dict[str, list[str]] = {current: [] for current in dependencies}
    indegree: dict[str, int] = {}
    for target, sources in dependencies.items():
        indegree[target] = len(sources)
        for source in sources:
            dependents.setdefault(source, []).append(target)

    ready = [current for current, degree in indegree.items() if degree == 0]
    finish: dict[str, float] = {current: 0.0 for current in dependencies}
    critical = 0.0
    visited = 0

    while ready:
        current = ready.pop()
        visited += 1
        finish[current] += weights.get(current, 0.0)
        critical = max(critical, finish[current])
        for target in dependents.get(current, []):
            finish[target] = max(finish[target], finish[current])
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)

    if visited != len(dependencies):
        return 0.0
    return critical


def _exception_reason(exc: Exception) -> str:
    """把异常压成可直接写日志的一行原因。"""
    return str(exc).strip() or type(exc).__name__


def _derived_timeout_cap(floor: int, ratio: float) -> int:
    """推导值上限：单个合法 loop 节点理论上限的 2 倍。

    ``MAX_LOOP_ITERATIONS``（100）× ``TASK_TIMEOUT_MAX_SECONDS``（默认 7 天）
    × 缓冲系数，即约 840 天，再乘 2 倍余量。这保证：

    - 默认 10 轮 × 72h 的 loop（30 天）完整保留，不再被旧的 14 天上限截断；
    - 100 轮 × 7 天工具这种 validation 允许的极端 loop 也不会被截断；
    - 数百个 7 天节点串行推出的多年预算仍然有界。

    返回 0 表示 ``TASK_TIMEOUT_MAX_SECONDS`` 未配置（不设上限）。
    """
    task_cap = int(getattr(settings, "TASK_TIMEOUT_MAX_SECONDS", 0) or 0)
    if task_cap <= 0:
        return max(floor, 0)
    ceiling = (
        task_cap * MAX_LOOP_ITERATIONS * max(ratio, 1.0) * DERIVED_TIMEOUT_CAP_MARGIN
    )
    return max(int(math.ceil(ceiling)), floor)


def workflow_run_timeout_decision(
    definition: dict[str, Any] | None,
    *,
    tool_timeout_minutes: Mapping[str, int] | None = None,
    map_item_counts: Mapping[str, int] | None = None,
) -> tuple[int, str | None]:
    """返回 ``(有效超时秒数, 兜底原因)``。

    第二个元素为 ``None`` 表示按关键路径正常推导；非空字符串表示 definition
    不可用于推导、本次整体退回 ``WORKFLOW_RUN_TIMEOUT_SECONDS``，内容为可直接
    写日志的原因摘要（校验异常原文 / definition 类型错误 / 成环）。

    依赖映射读取失败但原始显式边仍可用时，改用显式边推导（Q-31）；这属于
    降级推导而非兜底，成功时第二个元素仍为 ``None``。只有显式边也不可用才
    整体退回下限。

    ``tool_timeout_minutes`` 是调用方从数据库加载的真实工具时限索引（slug 或
    tool_id -> 分钟），用于覆盖平台工具表：未登记的自定义/用户工具不能按默认
    60 分钟估，否则长任务会被 12h 下限误杀（Q-07 返修 P2-3）。

    ``map_item_counts`` 是调用方从 run 状态解析的 ``node_id -> 件数``，用于
    按 ``ceil(N / max_parallelism)`` 计入 map 的多批耗时；未知时按 1 批估算。

    推导结果还会按 :func:`_derived_timeout_cap` 封顶，避免超长链在持锁期间
    推出数年预算（P2-2）；上限已放宽到单个合法 loop 节点的理论最大值，
    默认 10 轮 × 72h、map 多批次都不会被截断。

    本函数仍是纯函数、不写日志：它拿不到 run_id，由调用方
    （``workflow_reconciliation``）结合 run 上下文记录。返回值语义与
    :func:`workflow_run_timeout_seconds` 完全一致，后者只是取第一位。
    """
    floor = max(int(settings.WORKFLOW_RUN_TIMEOUT_SECONDS), 0)
    ratio = float(settings.WORKFLOW_RUN_TIMEOUT_BUFFER_RATIO)
    if not math.isfinite(ratio) or ratio < 1.0:
        ratio = DEFAULT_BUFFER_RATIO

    if not isinstance(definition, dict):
        return floor, "workflow definition is not an object"
    # 巡检在逐 run 的异常保护**之前**调用本函数；任何畸形 definition（缺
    # nodes、edges: null、节点/边结构异常）都必须在这里内部兜底，绝不能把
    # 异常抛给调用方，否则一行坏数据会让整批健康 run 都得不到处理。
    try:
        validate_derivable_definition(definition)
        nodes = workflow_nodes(definition)

        indexed: dict[str, dict[str, Any]] = {}
        for node in nodes:
            current = node_id(node)
            if current:
                indexed[current] = node
        indexed_node_ids = set(indexed)
    except Exception as exc:  # noqa: BLE001 - 历史/手工数据可能不完整
        return floor, _exception_reason(exc)

    try:
        dependencies = _dependency_ids(definition, indexed_node_ids=indexed_node_ids)
    except ValidationException as exc:
        # 重复 ID、悬空边、未知节点引用等结构矛盾不可降级：显式边同样基于
        # 一张自相矛盾的图，硬算只会得到貌似合理的错误预算。
        return floor, _exception_reason(exc)
    except Exception as exc:  # noqa: BLE001 - 依赖映射读取失败可降级
        # 依赖映射本身读取失败（非 definition 结构矛盾），但原始显式边
        # 仍可用时，用显式边推导；显式边也不可用才退回 12h（Q-31）。
        try:
            dependencies = _explicit_dependency_ids(
                definition, indexed_node_ids=indexed_node_ids
            )
        except Exception as inner:  # noqa: BLE001 - 显式边也不可用
            # 两个异常都要记：外层说明依赖映射为什么失败，内层说明为什么
            # 显式边也不能作为降级依据。只报外层会误导排查（P3）。
            return floor, (
                f"dependency map failed ({_exception_reason(exc)}); "
                f"explicit edges unavailable ({_exception_reason(inner)})"
            )

    weights = {
        current: _node_budget_seconds(
            node,
            tool_timeout_minutes=tool_timeout_minutes,
            map_item_counts=map_item_counts,
        )
        for current, node in indexed.items()
    }
    critical_seconds = _critical_path_seconds(dependencies, weights)
    if critical_seconds <= 0:
        # 全是非工具节点（权重为 0）时关键路径天然为 0，不算脏数据；
        # 有正权重却算不出路径，只可能是成环（拓扑排序未覆盖全部节点）。
        reason = (
            "workflow definition contains a cycle"
            if any(weight > 0 for weight in weights.values())
            else None
        )
        return floor, reason
    derived = max(floor, int(math.ceil(critical_seconds * ratio)))
    return min(derived, _derived_timeout_cap(floor, ratio)), None


def workflow_run_timeout_seconds(
    definition: dict[str, Any] | None,
    *,
    tool_timeout_minutes: Mapping[str, int] | None = None,
    map_item_counts: Mapping[str, int] | None = None,
) -> int:
    """返回一个工作流 run 的有效超时（秒）。

    对空/非法/成环的 definition 一律退回 ``WORKFLOW_RUN_TIMEOUT_SECONDS``，
    保证巡检不会因为历史脏数据而不收口。需要知道兜底原因时用
    :func:`workflow_run_timeout_decision`。
    """
    return workflow_run_timeout_decision(
        definition,
        tool_timeout_minutes=tool_timeout_minutes,
        map_item_counts=map_item_counts,
    )[0]


__all__ = [
    "validate_derivable_definition",
    "workflow_run_timeout_decision",
    "workflow_run_timeout_seconds",
]
