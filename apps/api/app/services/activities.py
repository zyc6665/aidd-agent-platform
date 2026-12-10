"""活性数据与导入批次服务（DATA-02-3 / DATA-03-4）。

承载六类用例：

- 批量导入：结构化行或 CSV 文本；逐行校验字段 / 数值有限性 / 项目内引用，
  失败行写 ``import_error``，成功行写 ``activity_record``，返回批次摘要与错误；
- 分页查询：按化合物 / 候选物 / 靶点 / 指标编码 / 测定名过滤，排除软删除行，
  并沿用与候选物一致的 ``PRIVATE`` 可见性口径；
- 软删除：只写 ``deleted_at``，物理清理由生命周期任务负责；
- 批次列表 / 详情 / 逐行错误查询。

并发口径：写入前在嵌套事务里锁住 ``projects`` 行，与项目删除串行化——项目
删除先锁同一行再清理附属行，因此不会出现「清完 activity_record、导入又插回
一行」的半删状态。

跨方言口径：查询只用通用 SQL，不对 ``Text`` / CLOB 列做 ``DISTINCT``。
"""

from __future__ import annotations

import csv
import io
import json
import math
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.common.exceptions import NotFoundException, ValidationException
from app.common.time import isoformat_utc, utcnow
from app.models.activities import (
    BATCH_STATUS_FAILED,
    BATCH_STATUS_PARTIAL_SUCCESS,
    BATCH_STATUS_SUCCEEDED,
    BATCH_STATUSES,
    BUSINESS_TYPES,
    MAX_IMPORT_ROWS,
    ActivityRecord,
    ImportBatch,
    ImportError,
    generate_activity_record_id,
    generate_import_batch_id,
    generate_import_error_id,
)
from app.models.compounds import Candidate
from app.models.files import File as FileModel
from app.models.project_data_grants import CompoundProjectRef
from app.models.projects import Project
from app.models.targets import Target
from app.models.uploads import Dataset
from app.models.users import User
from app.schemas.activities import ActivityImportRequest, ActivityRowCreate
from app.services import domain_compounds
from app.services.project_access import load_project_membership, require_project_role

WRITE_ROLES = ("owner", "editor")
READ_ROLES = ("owner", "editor", "runner", "viewer")

#: CSV 表头必须包含的列：缺了没法定位「哪一行、什么值」。
_REQUIRED_CSV_COLUMNS = ("assay_name", "metric_code", "metric_value")
_ROW_FIELDS = frozenset(ActivityRowCreate.model_fields)

#: 单条错误里保留的原始行快照长度上限（Text 列，防止一次请求撑爆存储）。
_RAW_DATA_LIMIT = 10_000

#: CSV 行里「表头之外的多余单元格」在内部字典中的占位键：``csv.DictReader``
#: 把多出来的值放在 ``None`` 键下，这里显式收进来，由导入循环记成逐行错误，
#: 而不是静默丢弃。
_EXTRA_CELLS_KEY = "__extra_cells__"


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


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


def _iso(value: Any) -> str | None:
    return isoformat_utc(value) if value is not None else None


def serialize_activity(record: ActivityRecord) -> dict[str, Any]:
    return {
        "activity_id": record.activity_id,
        "project_id": record.project_id,
        "compound_id": record.compound_id,
        "candidate_id": record.candidate_id,
        "target_id": record.target_id,
        "assay_name": record.assay_name,
        "assay_type": record.assay_type,
        "metric_code": record.metric_code,
        "metric_name": record.metric_name,
        "metric_value": _as_number(record.metric_value),
        "unit": record.unit,
        "relation_type": record.relation_type,
        "result_status": record.result_status,
        "source_type": record.source_type,
        "dataset_id": record.dataset_id,
        "import_batch_id": record.import_batch_id,
        "literature_id": record.literature_id,
        "experiment_id": record.experiment_id,
        "measured_at": _iso(record.measured_at),
        "created_by": record.created_by,
        "created_at": _iso(record.created_at),
        "deleted_at": _iso(record.deleted_at),
    }


def serialize_import_batch(batch: ImportBatch) -> dict[str, Any]:
    return {
        "import_batch_id": batch.import_batch_id,
        "project_id": batch.project_id,
        "dataset_id": batch.dataset_id,
        "batch_no": batch.batch_no,
        "business_type": batch.business_type,
        "source_type": batch.source_type,
        "source_system": batch.source_system,
        "source_uri": batch.source_uri,
        "file_id": batch.file_id,
        "total_rows": batch.total_rows,
        "success_rows": batch.success_rows,
        "failed_rows": batch.failed_rows,
        "status": batch.status,
        "started_at": _iso(batch.started_at),
        "finished_at": _iso(batch.finished_at),
        "operator_id": batch.operator_id,
        "operator_name": batch.operator_name,
        "error_summary": batch.error_summary,
        "created_at": _iso(batch.created_at),
    }


def serialize_import_error(error: ImportError) -> dict[str, Any]:
    return {
        "import_error_id": error.import_error_id,
        "import_batch_id": error.import_batch_id,
        "row_no": error.row_no,
        "column_name": error.column_name,
        "error_code": error.error_code,
        "error_message": error.error_message,
        "raw_data": error.raw_data,
        "created_at": _iso(error.created_at),
    }


# ---------------------------------------------------------------------------
# Raw row parsing / error capture
# ---------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    """把非有限浮点转成字符串，保证落库的错误快照是合法 JSON 文本。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _dump_raw(raw: Any) -> str:
    try:
        dumped = json.dumps(_json_safe(raw), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        dumped = str(raw)
    return dumped[:_RAW_DATA_LIMIT]


def _parse_csv_rows(csv_text: str) -> list[tuple[int, dict[str, Any]]]:
    """解析 CSV 文本，返回 ``(起始物理行号, 原始行)`` 列表。

    第一行是表头，因此数据行号从 2 开始。``ImportError.row_no`` 记录每条记录在
    原始文本中的**起始物理行**：``csv.reader.line_num`` 在读取前后分别给出上一条
    的结束行与当前记录的结束行，含引号的多行字段、记录之间的空行都不会让后续
    行号漂移。未识别的列忽略（但仍可通过错误快照看到整行），空白的可选列归一
    成 ``None``。
    """
    reader = csv.reader(io.StringIO(csv_text))
    try:
        raw_header = next(reader)
    except StopIteration:
        raise ValidationException("CSV 缺少表头") from None

    header: dict[str, int] = {}
    for index, name in enumerate(raw_header):
        if name is None:
            continue
        stripped = name.strip().lstrip("﻿")
        if stripped:
            header[stripped] = index
    missing = [column for column in _REQUIRED_CSV_COLUMNS if column not in header]
    if missing:
        raise ValidationException(
            f"CSV 表头缺少必需列: {', '.join(missing)}"
        )

    rows: list[tuple[int, dict[str, Any]]] = []
    previous_line = reader.line_num  # 表头结束的物理行（通常为第 1 行）
    while True:
        start_line = previous_line + 1
        try:
            raw_row = next(reader)
        except StopIteration:
            break
        previous_line = reader.line_num
        if not raw_row:
            # 空行：``csv.reader`` 返回空列表。跳过但行号已经推进，后续记录
            # 的起始物理行仍准确。
            continue
        values: dict[str, Any] = {}
        all_blank = True
        for field_name, column_index in header.items():
            if field_name not in _ROW_FIELDS:
                continue
            value = raw_row[column_index] if column_index < len(raw_row) else None
            if isinstance(value, str):
                value = value.strip() or None
            if value is not None:
                all_blank = False
            values[field_name] = value
        # 表头之外的额外单元格不能静默丢掉（可能是错位列 / 未转义逗号），
        # 记成逐行错误。
        extra_cells = raw_row[len(raw_header):]
        if extra_cells:
            values[_EXTRA_CELLS_KEY] = list(extra_cells)
            all_blank = False
        if all_blank:
            continue
        rows.append((start_line, values))

    if not rows:
        raise ValidationException("CSV 没有数据行")
    if len(rows) > MAX_IMPORT_ROWS:
        raise ValidationException(f"CSV 行数超过上限 {MAX_IMPORT_ROWS}")
    return rows


def _structured_rows(rows: list[dict[str, Any]]) -> list[tuple[int, dict[str, Any]]]:
    if len(rows) > MAX_IMPORT_ROWS:
        raise ValidationException(f"rows 超过上限 {MAX_IMPORT_ROWS}")
    return [(index + 1, raw) for index, raw in enumerate(rows)]


def _validation_error_detail(exc: ValidationError) -> tuple[str | None, str]:
    """把 Pydantic 错误压成「列名 + 可读消息」，不把输入值回显进响应。"""
    column: str | None = None
    messages: list[str] = []
    for error in exc.errors()[:5]:
        loc = ".".join(str(part) for part in error.get("loc", ()))
        if column is None and loc:
            column = loc.split(".")[0]
        message = error.get("msg", "invalid value")
        messages.append(f"{loc}: {message}" if loc else message)
    return column, "; ".join(messages)[:2000]


def _make_import_error(
    *,
    batch_id: str,
    row_no: int,
    raw: Any,
    code: str,
    message: str,
    column: str | None = None,
) -> ImportError:
    return ImportError(
        import_error_id=generate_import_error_id(),
        import_batch_id=batch_id,
        row_no=row_no,
        column_name=column,
        error_code=code,
        error_message=message[:2000],
        raw_data=_dump_raw(raw),
        created_at=utcnow(),
    )


# ---------------------------------------------------------------------------
# Reference validation
# ---------------------------------------------------------------------------


async def _load_reference_maps(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
    rows: list[ActivityRowCreate],
) -> tuple[set[str], dict[str, str | None], set[str], set[str]]:
    """一次性加载本批次涉及的化合物引用、候选物、靶点与隐藏化合物集合。"""
    compound_ids = {row.compound_id for row in rows if row.compound_id}
    candidate_ids = {row.candidate_id for row in rows if row.candidate_id}
    target_ids = {row.target_id for row in rows if row.target_id}

    project_compounds: set[str] = set()
    if compound_ids:
        result = await db.execute(
            select(CompoundProjectRef.compound_id).where(
                CompoundProjectRef.project_id == project_id,
                CompoundProjectRef.deleted_at.is_(None),
                CompoundProjectRef.compound_id.in_(compound_ids),
            )
        )
        project_compounds = {row[0] for row in result.all()}

    candidates: dict[str, str | None] = {}
    if candidate_ids:
        result = await db.execute(
            select(Candidate.id, Candidate.compound_id).where(
                Candidate.project_id == project_id,
                Candidate.id.in_(candidate_ids),
            )
        )
        candidates = {row[0]: row[1] for row in result.all()}

    targets: set[str] = set()
    if target_ids:
        result = await db.execute(
            select(Target.id).where(
                Target.project_id == project_id,
                Target.id.in_(target_ids),
            )
        )
        targets = {row[0] for row in result.all()}

    hidden = await domain_compounds.hidden_compounds_for_user(
        db, project_id=project_id, user=user
    )
    return project_compounds, candidates, targets, hidden


def _reference_error(
    row: ActivityRowCreate,
    *,
    project_compounds: set[str],
    candidates: dict[str, str | None],
    targets: set[str],
    hidden: set[str],
) -> tuple[str | None, str] | None:
    """返回 ``(列名, 错误消息)``；引用全部合法时返回 ``None``。"""
    if row.compound_id:
        if row.compound_id not in project_compounds:
            return "compound_id", "化合物不属于当前项目或未在本项目登记"
        if row.compound_id in hidden:
            return "compound_id", "化合物对当前用户不可见"
    if row.candidate_id:
        if row.candidate_id not in candidates:
            return "candidate_id", "候选物不属于当前项目"
        candidate_compound = candidates[row.candidate_id]
        if candidate_compound and candidate_compound in hidden:
            return "candidate_id", "候选物关联的化合物对当前用户不可见"
        if (
            row.compound_id
            and candidate_compound
            and candidate_compound != row.compound_id
        ):
            return "candidate_id", "候选物与化合物不匹配"
    if row.target_id and row.target_id not in targets:
        return "target_id", "靶点不属于当前项目"
    return None


# ---------------------------------------------------------------------------
# Batch import
# ---------------------------------------------------------------------------


async def _require_batch_options(
    db: AsyncSession,
    *,
    project_id: str,
    data: ActivityImportRequest,
) -> None:
    if data.dataset_id:
        dataset_project_id = await db.scalar(
            select(Dataset.project_id).where(Dataset.id == data.dataset_id)
        )
        if dataset_project_id is None:
            raise ValidationException("数据集不存在")
        if str(dataset_project_id) != str(project_id):
            raise ValidationException("数据集不属于当前项目")
    if data.file_id:
        # 文件必须存在且属于当前项目：否则一个项目可以拿别的项目的文件
        # 登记导入批次，项目删除时还会因 ``import_batch.file_id`` 外键与
        # 文件清理顺序冲突。对外统一 404，避免泄露其它项目的文件是否存在。
        #
        # 这里必须在 ``Project`` 行锁之后按 ``Project -> File`` 的固定顺序锁住
        # File 行：``artifact_gc`` 删对象前也会对同一 File 加 ``FOR UPDATE`` 并
        # 复核引用，二者由行锁串行化——否则 GC 可能在批次落库前把文件清掉。
        file_project_id = await db.scalar(
            select(FileModel.project_id)
            .where(FileModel.id == data.file_id)
            .with_for_update()
        )
        if file_project_id is None or str(file_project_id) != str(project_id):
            raise NotFoundException("文件不存在")


def _build_batch_no(data: ActivityImportRequest, now) -> str:
    if data.batch_no:
        return data.batch_no
    return f"IMP-{now:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8].upper()}"


async def import_activities(
    db: AsyncSession,
    *,
    project_id: str,
    data: ActivityImportRequest,
    user: User,
) -> tuple[ImportBatch, list[ImportError]]:
    """导入一批活性记录。

    - 字段 / 数值错误：单行写 ``import_error``，不影响其它行；
    - 引用错误（跨项目化合物 / 候选物 / 靶点，或他人 ``PRIVATE`` 化合物）：
      同样写 ``import_error``；
    - 批次状态：全成功 ``SUCCEEDED``、部分成功 ``PARTIAL_SUCCESS``、全失败
      ``FAILED``。
    """
    await require_project_role(
        db, project_id=project_id, user=user, allowed_roles=WRITE_ROLES
    )

    # CSV / 结构化的语法级错误直接 422：连表头都没有时没有「逐行」可谈。
    raw_rows = (
        _structured_rows(data.rows or [])
        if data.rows is not None
        else _parse_csv_rows(data.csv_text or "")
    )

    batch: ImportBatch | None = None
    errors: list[ImportError] = []
    async with db.begin_nested():
        locked = await db.scalar(
            select(Project.id).where(Project.id == project_id).with_for_update()
        )
        if locked is None:
            raise NotFoundException("研究项目不存在")
        await _require_batch_options(db, project_id=project_id, data=data)

        now = utcnow()
        batch = ImportBatch(
            import_batch_id=generate_import_batch_id(),
            project_id=project_id,
            dataset_id=data.dataset_id,
            batch_no=_build_batch_no(data, now),
            business_type=data.business_type,
            source_type=data.source_type,
            source_system=data.source_system,
            source_uri=data.source_uri,
            file_id=data.file_id,
            total_rows=len(raw_rows),
            success_rows=0,
            failed_rows=0,
            status=BATCH_STATUS_FAILED,
            started_at=now,
            finished_at=now,
            operator_id=str(user.id),
            operator_name=getattr(user, "username", None)
            or getattr(user, "display_name", None),
            created_at=now,
        )
        db.add(batch)
        await db.flush()

        validated: list[tuple[int, dict[str, Any], ActivityRowCreate]] = []
        for row_no, raw in raw_rows:
            if raw.get(_EXTRA_CELLS_KEY):
                errors.append(
                    _make_import_error(
                        batch_id=batch.import_batch_id,
                        row_no=row_no,
                        raw=raw,
                        code="EXTRA_COLUMNS",
                        message="CSV 行包含表头之外的多余单元格，请检查列错位或未转义逗号",
                    )
                )
                continue
            try:
                parsed = ActivityRowCreate.model_validate(raw)
            except ValidationError as exc:
                column, message = _validation_error_detail(exc)
                errors.append(
                    _make_import_error(
                        batch_id=batch.import_batch_id,
                        row_no=row_no,
                        raw=raw,
                        code="INVALID_FIELD",
                        message=message,
                        column=column,
                    )
                )
                continue
            validated.append((row_no, raw, parsed))

        project_compounds, candidates, targets, hidden = await _load_reference_maps(
            db,
            project_id=project_id,
            user=user,
            rows=[parsed for _row_no, _raw, parsed in validated],
        )

        activities: list[ActivityRecord] = []
        for row_no, raw, parsed in validated:
            reference_error = _reference_error(
                parsed,
                project_compounds=project_compounds,
                candidates=candidates,
                targets=targets,
                hidden=hidden,
            )
            if reference_error is not None:
                column, message = reference_error
                errors.append(
                    _make_import_error(
                        batch_id=batch.import_batch_id,
                        row_no=row_no,
                        raw=raw,
                        code="INVALID_REFERENCE",
                        message=message,
                        column=column,
                    )
                )
                continue
            activities.append(
                ActivityRecord(
                    activity_id=generate_activity_record_id(),
                    project_id=project_id,
                    compound_id=parsed.compound_id,
                    candidate_id=parsed.candidate_id,
                    target_id=parsed.target_id,
                    assay_name=parsed.assay_name,
                    assay_type=parsed.assay_type,
                    metric_code=parsed.metric_code,
                    metric_name=parsed.metric_name,
                    metric_value=parsed.metric_value,
                    unit=parsed.unit,
                    relation_type=parsed.relation_type,
                    result_status=parsed.result_status,
                    source_type=parsed.source_type,
                    dataset_id=data.dataset_id,
                    import_batch_id=batch.import_batch_id,
                    literature_id=parsed.literature_id,
                    experiment_id=parsed.experiment_id,
                    measured_at=parsed.measured_at,
                    created_by=str(user.id),
                    created_at=now,
                )
            )

        # 字段错误与引用错误分两轮产生，按行号重排后响应与 error_summary 才稳定。
        errors.sort(key=lambda error: (error.row_no, error.import_error_id))

        success_rows = len(activities)
        failed_rows = len(errors)
        if failed_rows == 0:
            batch.status = BATCH_STATUS_SUCCEEDED
        elif success_rows == 0:
            batch.status = BATCH_STATUS_FAILED
        else:
            batch.status = BATCH_STATUS_PARTIAL_SUCCESS
        batch.success_rows = success_rows
        batch.failed_rows = failed_rows
        if errors:
            first = errors[0]
            batch.error_summary = (
                f"共 {failed_rows} 行失败；第 {first.row_no} 行：{first.error_message}"
            )[:2000]

        if activities:
            db.add_all(activities)
        if errors:
            db.add_all(errors)
        await db.flush()

    await db.commit()
    return batch, errors


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def _normalize_enum_filter(
    value: str | None, allowed: tuple[str, ...], label: str
) -> str | None:
    if value is None:
        return None
    normalized = value.strip().upper()
    if not normalized:
        return None
    if normalized not in allowed:
        raise ValidationException(f"{label} 不合法: {value}")
    return normalized


async def list_activities(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
    compound_id: str | None = None,
    candidate_id: str | None = None,
    target_id: str | None = None,
    metric_code: str | None = None,
    assay_name: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[ActivityRecord], int]:
    await load_project_membership(db, project_id=project_id, user_id=user.id)

    conditions = [
        ActivityRecord.project_id == project_id,
        ActivityRecord.deleted_at.is_(None),
    ]
    if compound_id:
        conditions.append(ActivityRecord.compound_id == compound_id)
    if candidate_id:
        conditions.append(ActivityRecord.candidate_id == candidate_id)
    if target_id:
        conditions.append(ActivityRecord.target_id == target_id)
    if metric_code:
        conditions.append(ActivityRecord.metric_code == metric_code.strip().upper())
    if assay_name:
        conditions.append(ActivityRecord.assay_name == assay_name.strip())

    # 与候选物 / 预测结果同一可见性口径：别人 PRIVATE 引用遮住的分子，其活性
    # 记录也不能经列表带出。条件进 SQL，分页 total 才与 items 一致。
    hidden = await domain_compounds.hidden_compounds_for_user(
        db, project_id=project_id, user=user
    )
    if hidden:
        hidden_candidate_ids = select(Candidate.id).where(
            Candidate.project_id == project_id,
            Candidate.compound_id.in_(hidden),
        )
        conditions.append(
            or_(
                and_(
                    ActivityRecord.compound_id.is_(None),
                    ActivityRecord.candidate_id.is_(None),
                ),
                and_(
                    or_(
                        ActivityRecord.compound_id.is_(None),
                        ActivityRecord.compound_id.notin_(hidden),
                    ),
                    or_(
                        ActivityRecord.candidate_id.is_(None),
                        ActivityRecord.candidate_id.notin_(hidden_candidate_ids),
                    ),
                ),
            )
        )

    total = await db.scalar(
        select(func.count(ActivityRecord.activity_id)).where(*conditions)
    )
    rows = (
        await db.execute(
            select(ActivityRecord)
            .where(*conditions)
            .order_by(
                ActivityRecord.created_at.desc(),
                ActivityRecord.activity_id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return list(rows), int(total or 0)


async def _activity_hidden_from_user(
    db: AsyncSession, record: ActivityRecord, hidden: set[str]
) -> bool:
    """活性行是否被同项目里别人的 ``PRIVATE`` 引用遮住。

    与列表守卫同一口径：直接挂着隐藏化合物，或候选物关联到隐藏化合物。
    """
    if record.compound_id and record.compound_id in hidden:
        return True
    if record.candidate_id:
        candidate_compound = await db.scalar(
            select(Candidate.compound_id).where(Candidate.id == record.candidate_id)
        )
        return bool(candidate_compound and candidate_compound in hidden)
    return False


async def soft_delete_activity(
    db: AsyncSession, *, project_id: str, activity_id: str, user: User
) -> ActivityRecord:
    await require_project_role(
        db, project_id=project_id, user=user, allowed_roles=WRITE_ROLES
    )
    record = await db.scalar(
        select(ActivityRecord).where(
            ActivityRecord.activity_id == activity_id,
            ActivityRecord.project_id == project_id,
            ActivityRecord.deleted_at.is_(None),
        )
    )
    if record is None:
        raise NotFoundException("活性记录不存在")
    # 删除也是「读」的一种：别人 PRIVATE 引用遮住的分子，其活性行必须表现
    # 得像不存在（404），否则成员可以按 ID 猜删别人的私有数据。
    hidden = await domain_compounds.hidden_compounds_for_user(
        db, project_id=project_id, user=user
    )
    if hidden and await _activity_hidden_from_user(db, record, hidden):
        raise NotFoundException("活性记录不存在")
    record.deleted_at = utcnow()
    await db.commit()
    await db.refresh(record)
    return record


async def list_import_batches(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
    business_type: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[ImportBatch], int]:
    await load_project_membership(db, project_id=project_id, user_id=user.id)

    normalized_business = _normalize_enum_filter(
        business_type, BUSINESS_TYPES, "business_type"
    )
    normalized_status = _normalize_enum_filter(status, BATCH_STATUSES, "status")

    conditions = [ImportBatch.project_id == project_id]
    if normalized_business:
        conditions.append(ImportBatch.business_type == normalized_business)
    if normalized_status:
        conditions.append(ImportBatch.status == normalized_status)

    total = await db.scalar(
        select(func.count(ImportBatch.import_batch_id)).where(*conditions)
    )
    rows = (
        await db.execute(
            select(ImportBatch)
            .where(*conditions)
            .order_by(
                ImportBatch.created_at.desc(),
                ImportBatch.import_batch_id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return list(rows), int(total or 0)


async def load_import_batch(
    db: AsyncSession, *, project_id: str, import_batch_id: str, user: User
) -> ImportBatch:
    await load_project_membership(db, project_id=project_id, user_id=user.id)
    batch = await db.scalar(
        select(ImportBatch).where(
            ImportBatch.import_batch_id == import_batch_id,
            ImportBatch.project_id == project_id,
        )
    )
    if batch is None:
        raise NotFoundException("导入批次不存在")
    return batch


def _can_view_raw_data(batch: ImportBatch, user: User) -> bool:
    """逐行错误快照可能含私有分子 ID / 备注：仅批次操作者与平台管理员可见。"""
    if getattr(user, "role", None) == "admin":
        return True
    return batch.operator_id is not None and str(batch.operator_id) == str(user.id)


async def list_import_errors(
    db: AsyncSession,
    *,
    project_id: str,
    import_batch_id: str,
    user: User,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[ImportError], int]:
    batch = await load_import_batch(
        db,
        project_id=project_id,
        import_batch_id=import_batch_id,
        user=user,
    )
    condition = ImportError.import_batch_id == import_batch_id
    total = await db.scalar(select(func.count(ImportError.import_error_id)).where(condition))
    rows = (
        await db.execute(
            select(ImportError)
            .where(condition)
            .order_by(ImportError.row_no.asc(), ImportError.import_error_id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            # 每次请求都从库里重读快照，避免上一个请求的脱敏值留在 identity map。
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    items = list(rows)
    if items and not _can_view_raw_data(batch, user):
        for item in items:
            # ``set_committed_value`` 只改会话内的已加载值，不标记脏、不会被
            # commit 写回库——脱敏仅作用于本次响应。
            set_committed_value(item, "raw_data", None)
    return items, int(total or 0)


async def count_import_errors(db: AsyncSession, *, import_batch_id: str) -> int:
    total = await db.scalar(
        select(func.count(ImportError.import_error_id)).where(
            ImportError.import_batch_id == import_batch_id
        )
    )
    return int(total or 0)


__all__ = [
    "count_import_errors",
    "import_activities",
    "list_activities",
    "list_import_batches",
    "list_import_errors",
    "load_import_batch",
    "serialize_activity",
    "serialize_import_batch",
    "serialize_import_error",
    "soft_delete_activity",
]
