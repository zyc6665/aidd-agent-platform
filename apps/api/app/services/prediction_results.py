"""预测结果服务（ADMET-05 / G3 / D-05 / D-08）。

本模块承载 ``prediction_result`` 的全部领域用例：

- 批量写入：一次任务运行针对某个候选物 / 靶点产出的指标集；写入前校验
  ``task_id`` / ``candidate_id`` / ``target_id`` 都属于当前项目，并锁住
  ``projects`` 行与项目删除串行化；
- 分页查询：按任务 / 候选物 / 靶点 / 指标分组 / 指标编码 / 结论过滤；
- 多指标筛查与排序：血脑屏障（``BBB``）快捷过滤 + 任意数值指标的区间 /
  结论过滤，每个候选物只取各指标的**最新**值参与过滤与排序；
- 可见性：与候选物读取口径一致——同项目里别人登记的 ``PRIVATE`` 引用
  不允许借预测结果把分子结构带出来。

跨方言口径：查询只用通用 SQL，不使用 ``SELECT DISTINCT``（达梦 DM8 默认
拒绝对 CLOB 列做 DISTINCT）；筛查的「取最新」用 ``ROW_NUMBER() OVER``
窗口函数在库内完成（PostgreSQL、SQLite 3.25+、达梦 8 均支持），只把每个
``(candidate_id, metric_code)`` 的最新一行拉回应用层做 Decimal 精确过滤与排序。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import NotFoundException, ValidationException
from app.common.time import isoformat_utc, utcnow
from app.models.compounds import Candidate
from app.models.prediction_results import (
    METRIC_CODE_BBB,
    PredictionResult,
    generate_prediction_result_id,
)
from app.models.projects import Project
from app.models.targets import Target
from app.models.tasks import Task
from app.models.users import User
from app.schemas.prediction_results import (
    PredictionResultBatchCreate,
    PredictionScreenRequest,
)
from app.services import domain_compounds
from app.services.project_access import load_project_membership, require_project_role

WRITE_ROLES = ("owner", "editor")
READ_ROLES = ("owner", "editor", "runner", "viewer")


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _as_number(value: Any) -> float | str | None:
    """序列化 ``Numeric(18, 6)`` 列：普通值保持 JSON number，边界值保持精确。

    ``float(Decimal("999999999999.999999"))`` 会舍入成 ``1e12``——既超出
    ``Numeric(18, 6)`` 的合法范围，也会让前端看到错值。只有在 ``float`` 可以
    无损表达该十进制值时才返回 ``float``（保持既有接口的数字类型），否则退回
    精确的十进制字符串。

    注意：SQLite 的 ``Numeric`` 列实际落在 ``REAL`` 上，受 53 位硬件浮点限制，
    只有 PG / DM8 的 ``NUMERIC(18,6)`` 才能完整保留 18 位十进制精度；本函数
    对已经读出的 ``Decimal`` 做精确比较与格式化，不额外引入 float 中转。
    """
    if value is None:
        return None
    try:
        exact = value if isinstance(value, Decimal) else Decimal(str(value))
        as_float = float(exact)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return str(value)
    if Decimal(str(as_float)) == exact:
        return as_float
    return format(exact, "f")


def _as_decimal(value: Any) -> Decimal | None:
    """把 ORM/内存中的数值统一成 ``Decimal``，绝不经 ``float`` 中转。"""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def serialize_prediction_result(record: PredictionResult) -> dict[str, Any]:
    return {
        "result_id": record.result_id,
        "task_id": record.task_id,
        "project_id": record.project_id,
        "candidate_id": record.candidate_id,
        "target_id": record.target_id,
        "metric_group": record.metric_group,
        "metric_code": record.metric_code,
        "metric_name": record.metric_name,
        "metric_value": _as_number(record.metric_value),
        "value_text": record.value_text,
        "unit": record.unit,
        "verdict": record.verdict,
        "confidence": _as_float(record.confidence),
        "model_id": record.model_id,
        "model_name": record.model_name,
        "model_version": record.model_version,
        "created_at": isoformat_utc(record.created_at),
    }


# ---------------------------------------------------------------------------
# Batch write
# ---------------------------------------------------------------------------


async def _require_task_in_project(
    db: AsyncSession, *, task_id: str, project_id: str
) -> None:
    task_project_id = await db.scalar(
        select(Task.project_id).where(Task.id == task_id)
    )
    if task_project_id is None:
        raise ValidationException("任务不存在")
    if str(task_project_id) != str(project_id):
        raise ValidationException("任务不属于当前项目")


async def _require_candidate_in_project(
    db: AsyncSession, *, candidate_id: str, project_id: str
) -> None:
    candidate_project_id = await db.scalar(
        select(Candidate.project_id).where(Candidate.id == candidate_id)
    )
    if candidate_project_id is None:
        raise ValidationException("候选物不存在")
    if str(candidate_project_id) != str(project_id):
        raise ValidationException("候选物不属于当前项目")


async def _require_target_in_project(
    db: AsyncSession, *, target_id: str, project_id: str
) -> None:
    target_project_id = await db.scalar(
        select(Target.project_id).where(Target.id == target_id)
    )
    if target_project_id is None:
        raise ValidationException("靶点不存在")
    if str(target_project_id) != str(project_id):
        raise ValidationException("靶点不属于当前项目")


async def record_prediction_results(
    db: AsyncSession,
    *,
    project_id: str,
    data: PredictionResultBatchCreate,
    user: User,
) -> list[PredictionResult]:
    """批量写入一次任务运行的指标集。

    校验在锁住 ``projects`` 行之后进行：项目删除先锁同一行再清理附属行，
    因此不会出现「删完 prediction_result、批量写又插回一行」的半删状态。
    跨项目的 ``task_id`` / ``candidate_id`` / ``target_id`` 一律 422——否则
    一次提交就能把 A 项目的结果挂到 B 项目名下。
    """
    await require_project_role(
        db, project_id=project_id, user=user, allowed_roles=WRITE_ROLES
    )

    records: list[PredictionResult] = []
    async with db.begin_nested():
        locked = await db.scalar(
            select(Project.id).where(Project.id == project_id).with_for_update()
        )
        if locked is None:
            raise NotFoundException("研究项目不存在")

        await _require_task_in_project(
            db, task_id=data.task_id, project_id=project_id
        )
        if data.candidate_id:
            await _require_candidate_in_project(
                db, candidate_id=data.candidate_id, project_id=project_id
            )
        if data.target_id:
            await _require_target_in_project(
                db, target_id=data.target_id, project_id=project_id
            )

        now = utcnow()
        for metric in data.metrics:
            records.append(
                PredictionResult(
                    result_id=generate_prediction_result_id(),
                    task_id=data.task_id,
                    project_id=project_id,
                    candidate_id=data.candidate_id,
                    target_id=data.target_id,
                    metric_group=metric.metric_group.upper(),
                    metric_code=metric.metric_code,
                    metric_name=metric.metric_name,
                    metric_value=metric.metric_value,
                    value_text=metric.value_text,
                    unit=metric.unit,
                    verdict=metric.verdict,
                    confidence=metric.confidence,
                    model_id=metric.model_id,
                    model_name=metric.model_name,
                    model_version=metric.model_version,
                    created_at=now,
                )
            )
        db.add_all(records)
        await db.flush()

    await db.commit()
    return records


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------


async def list_prediction_results(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
    task_id: str | None = None,
    candidate_id: str | None = None,
    target_id: str | None = None,
    metric_group: str | None = None,
    metric_code: str | None = None,
    verdict: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[PredictionResult], int]:
    await load_project_membership(db, project_id=project_id, user_id=user.id)

    conditions = [PredictionResult.project_id == project_id]
    if task_id:
        conditions.append(PredictionResult.task_id == task_id)
    if candidate_id:
        conditions.append(PredictionResult.candidate_id == candidate_id)
    if target_id:
        conditions.append(PredictionResult.target_id == target_id)
    if metric_group:
        conditions.append(PredictionResult.metric_group == metric_group.upper())
    if metric_code:
        conditions.append(PredictionResult.metric_code == metric_code.strip().upper())
    if verdict:
        conditions.append(PredictionResult.verdict == verdict.upper())

    # 与候选物 / 筛查同一可见性口径：同项目里别人登记的 PRIVATE 引用遮住其
    # 分子，对应的预测结果也不允许经列表带出（任务级指标 candidate_id 为空，
    # 不涉及分子结构，保留）。隐藏条件放进 SQL，分页 total 才与 items 一致。
    hidden_compounds = await domain_compounds.hidden_compounds_for_user(
        db, project_id=project_id, user=user
    )
    if hidden_compounds:
        hidden_candidate_ids = select(Candidate.id).where(
            Candidate.project_id == project_id,
            Candidate.compound_id.in_(hidden_compounds),
        )
        conditions.append(
            or_(
                PredictionResult.candidate_id.is_(None),
                PredictionResult.candidate_id.notin_(hidden_candidate_ids),
            )
        )

    total = await db.scalar(
        select(func.count(PredictionResult.result_id)).where(*conditions)
    )
    rows = (
        await db.execute(
            select(PredictionResult)
            .where(*conditions)
            .order_by(
                PredictionResult.created_at.desc(),
                PredictionResult.result_id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return list(rows), int(total or 0)


# ---------------------------------------------------------------------------
# Screening / ranking
# ---------------------------------------------------------------------------


def _metric_passes(
    metric: PredictionResult | None,
    *,
    minimum: Decimal | None,
    maximum: Decimal | None,
    verdicts: set[str],
) -> bool:
    if metric is None:
        return False
    if verdicts and (metric.verdict or "").upper() not in verdicts:
        return False
    if minimum is not None or maximum is not None:
        value = _as_decimal(metric.metric_value)
        lower = _as_decimal(minimum)
        upper = _as_decimal(maximum)
        if value is None or not value.is_finite():
            return False
        if lower is not None and value < lower:
            return False
        if upper is not None and value > upper:
            return False
    return True


def _metric_sort_value(
    metric: PredictionResult | None, *, descending: bool
) -> tuple[int, Decimal]:
    """排序键：有值指标按精确 ``Decimal`` 比较，缺失指标排在最后。

    不能用 ``float(metric.metric_value)``：``999999999999.999997`` /
    ``999999999999.999998`` / ``999999999999.999999`` 都会舍入成同一个
    ``1e12``，排序退化成按候选物 ID 的伪随机顺序。SQLite 的 ``REAL`` 存储
    只有 53 位精度，但 PG / DM8 的 ``NUMERIC(18,6)`` 与内存 ``Decimal``
    都保留完整精度，这里直接按 ``Decimal`` 比较。
    """
    if metric is None or metric.metric_value is None:
        # 缺少排序指标一律排在最后，避免把 None 当 0 参与比较。
        return (1, Decimal(0))
    value = _as_decimal(metric.metric_value)
    if value is None or not value.is_finite():
        return (1, Decimal(0))
    return (0, -value if descending else value)


async def screen_prediction_results(
    db: AsyncSession,
    *,
    project_id: str,
    data: PredictionScreenRequest,
    user: User,
) -> tuple[list[dict[str, Any]], int]:
    """候选物多指标筛查与排序，返回 ``(items, total)``。

    每个 ``(candidate_id, metric_code)`` 只保留最新一条（``created_at``，
    再以 ``result_id`` 兜底全序）。候选物必须仍属于本项目，且其分子没有被
    同项目里别人的 ``PRIVATE`` 引用遮住。
    """
    await load_project_membership(db, project_id=project_id, user_id=user.id)

    conditions = [PredictionResult.project_id == project_id]
    if data.task_id:
        conditions.append(PredictionResult.task_id == data.task_id)
    if data.metric_group:
        conditions.append(PredictionResult.metric_group == data.metric_group.upper())
    # 任务级指标（没有候选物）不参与候选物排名，直接在库内排除。
    conditions.append(PredictionResult.candidate_id.isnot(None))

    # 库内取最新：每个 (candidate_id, metric_code) 按 created_at DESC、
    # result_id DESC 编号，只取 rn = 1。task_id / metric_group 过滤在窗口
    # 之前生效，与旧实现「先过滤、再在 Python 里后写覆盖先写」完全等价。
    # 子查询只投影主键与序号，不涉及大字段；ROW_NUMBER() OVER 在
    # PostgreSQL、SQLite 3.25+、达梦 8 上均可执行。
    ranked = (
        select(
            PredictionResult.result_id.label("result_id"),
            func.row_number()
            .over(
                partition_by=(
                    PredictionResult.candidate_id,
                    PredictionResult.metric_code,
                ),
                order_by=(
                    PredictionResult.created_at.desc(),
                    PredictionResult.result_id.desc(),
                ),
            )
            .label("rn"),
        )
        .where(*conditions)
        .subquery("ranked_prediction_result")
    )
    rows = (
        await db.execute(
            select(PredictionResult)
            .join(ranked, ranked.c.result_id == PredictionResult.result_id)
            .where(ranked.c.rn == 1)
            .order_by(
                PredictionResult.created_at.asc(),
                PredictionResult.result_id.asc(),
            )
        )
    ).scalars().all()

    latest: dict[str, dict[str, PredictionResult]] = {}
    for row in rows:
        latest.setdefault(str(row.candidate_id), {})[str(row.metric_code)] = row

    candidate_ids = list(latest.keys())
    candidate_meta: dict[str, Any] = {}
    if candidate_ids:
        result = await db.execute(
            select(Candidate.id, Candidate.project_id, Candidate.compound_id).where(
                Candidate.id.in_(candidate_ids)
            )
        )
        candidate_meta = {str(row.id): row for row in result.all()}
    hidden_compounds = await domain_compounds.hidden_compounds_for_user(
        db, project_id=project_id, user=user
    )

    filters: list[tuple[str, Decimal | None, Decimal | None, set[str]]] = []
    for item in data.metric_filters:
        filters.append(
            (
                item.metric_code.strip().upper(),
                item.min,
                item.max,
                {value.upper() for value in (item.verdicts or [])},
            )
        )
    if (
        data.bbb_min is not None
        or data.bbb_max is not None
        or data.bbb_verdicts is not None
    ):
        filters.append(
            (
                METRIC_CODE_BBB,
                data.bbb_min,
                data.bbb_max,
                {value.upper() for value in (data.bbb_verdicts or [])},
            )
        )

    matched: list[tuple[str, dict[str, PredictionResult]]] = []
    for candidate_id, metrics in latest.items():
        candidate = candidate_meta.get(candidate_id)
        if candidate is None or str(candidate.project_id) != str(project_id):
            continue
        if candidate.compound_id and candidate.compound_id in hidden_compounds:
            # 非管理员不能借预测结果看到别人的 PRIVATE 分子结构。
            continue
        if not all(
            _metric_passes(
                metrics.get(code),
                minimum=minimum,
                maximum=maximum,
                verdicts=verdicts,
            )
            for code, minimum, maximum, verdicts in filters
        ):
            continue
        matched.append((candidate_id, metrics))

    sort_keys = [
        (item.metric_code.strip().upper(), item.direction == "desc")
        for item in data.sort
    ]

    def _sort_key(item: tuple[str, dict[str, PredictionResult]]):
        _candidate_id, metrics = item
        keys: list[tuple[int, Decimal]] = [
            _metric_sort_value(metrics.get(code), descending=descending)
            for code, descending in sort_keys
        ]
        # 兜底键保证结果稳定（同分时按候选物 ID）。
        keys.append((0, Decimal(0)))
        return (tuple(keys), _candidate_id)

    matched.sort(key=_sort_key)

    total = len(matched)
    window = matched[data.offset : data.offset + data.limit]
    items: list[dict[str, Any]] = []
    for rank, (candidate_id, metrics) in enumerate(window, start=data.offset + 1):
        values = {
            code: _as_number(metric.metric_value)
            for code, metric in metrics.items()
            if metric.metric_value is not None
        }
        items.append(
            {
                "rank": rank,
                "candidate_id": candidate_id,
                "values": values,
                "metrics": {
                    code: serialize_prediction_result(metric)
                    for code, metric in metrics.items()
                },
                "bbb": (
                    serialize_prediction_result(metrics[METRIC_CODE_BBB])
                    if METRIC_CODE_BBB in metrics
                    else None
                ),
            }
        )
    return items, total


__all__ = [
    "WRITE_ROLES",
    "READ_ROLES",
    "serialize_prediction_result",
    "record_prediction_results",
    "list_prediction_results",
    "screen_prediction_results",
]
