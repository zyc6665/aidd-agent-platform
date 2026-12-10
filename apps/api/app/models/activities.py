"""活性数据与导入批次模型（DATA-02-3 / DATA-03-4）。

对齐《04A-达梦8-DDL/01_create_tables.sql》的三张权威表：

``activity_record``
    一条实测活性值（``IC50`` / ``EC50`` / ``Ki`` / ``Kd`` / ``pIC50`` /
    ``INHIBITION`` …）。可挂在化合物、候选物、靶点上，也可只挂测定；
    ``metric_value`` 是数值真值，``relation_type`` 表达「<」「>」「~」等
    区间/近似语义，``result_status`` 区分有效 / 合格 / 无效。
``import_batch``
    一次导入的批次头：来源、行数统计、状态与起止时间。活动行的
    ``import_batch_id`` 指回批次，便于按批次追溯与回滚。
``import_error``
    批次内的逐行错误：行号、列名、错误码与原始数据（``Text``，DM8 落
    CLOB），随批次删除级联清理。

跨方言口径：只使用 ``String`` / ``Numeric`` / ``DateTime`` / ``Text`` /
``Integer`` 通用类型与 ``CURRENT_TIMESTAMP`` 默认值，PostgreSQL、SQLite、
达梦 8 均可直接执行；不引入 JSONB / UUID / ARRAY。索引全部为复合索引或
不被更长索引前缀覆盖的单列索引（见 ``test/test_index_governance.py``）。
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)

from app.common.time import utcnow
from app.database.base import Base

#: 活性值的来源（DDL ``source_type``）。
SOURCE_TYPE_IMPORT = "IMPORT"
SOURCE_TYPE_MANUAL = "MANUAL"
SOURCE_TYPE_LITERATURE = "LITERATURE"
SOURCE_TYPE_EXPERIMENT = "EXPERIMENT"
SOURCE_TYPES = (
    SOURCE_TYPE_IMPORT,
    SOURCE_TYPE_MANUAL,
    SOURCE_TYPE_LITERATURE,
    SOURCE_TYPE_EXPERIMENT,
)

#: 数值关系（DDL ``relation_type``）：等号、区间与近似。
RELATION_TYPES = ("=", "<", "<=", ">", ">=", "~")

#: 结果状态（DDL ``result_status``）。
RESULT_STATUS_VALID = "VALID"
RESULT_STATUS_QUALIFIED = "QUALIFIED"
RESULT_STATUS_INVALID = "INVALID"
RESULT_STATUSES = (
    RESULT_STATUS_VALID,
    RESULT_STATUS_QUALIFIED,
    RESULT_STATUS_INVALID,
)

#: 批次业务类型（DDL ``business_type``）。
BUSINESS_TYPE_COMPOUND = "COMPOUND"
BUSINESS_TYPE_ACTIVITY = "ACTIVITY"
BUSINESS_TYPE_PROTEIN = "PROTEIN"
BUSINESS_TYPE_DATASET = "DATASET"
BUSINESS_TYPE_EXCLUSION = "EXCLUSION"
BUSINESS_TYPES = (
    BUSINESS_TYPE_COMPOUND,
    BUSINESS_TYPE_ACTIVITY,
    BUSINESS_TYPE_PROTEIN,
    BUSINESS_TYPE_DATASET,
    BUSINESS_TYPE_EXCLUSION,
)

#: 批次来源（DDL ``import_batch.source_type``）。
BATCH_SOURCE_UPLOAD = "UPLOAD"
BATCH_SOURCE_API = "API"
BATCH_SOURCE_EXTERNAL = "EXTERNAL"
BATCH_SOURCE_TYPES = (BATCH_SOURCE_UPLOAD, BATCH_SOURCE_API, BATCH_SOURCE_EXTERNAL)

#: 批次状态（DDL ``import_batch.status``）。
BATCH_STATUS_PENDING = "PENDING"
BATCH_STATUS_RUNNING = "RUNNING"
BATCH_STATUS_SUCCEEDED = "SUCCEEDED"
BATCH_STATUS_PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
BATCH_STATUS_FAILED = "FAILED"
BATCH_STATUSES = (
    BATCH_STATUS_PENDING,
    BATCH_STATUS_RUNNING,
    BATCH_STATUS_SUCCEEDED,
    BATCH_STATUS_PARTIAL_SUCCESS,
    BATCH_STATUS_FAILED,
)

#: 主键前缀（VARCHAR(40) 内足够：3~4 位前缀 + 32 位 UUID hex）。
ACTIVITY_RECORD_ID_PREFIX = "act_"
IMPORT_BATCH_ID_PREFIX = "imp_"
IMPORT_ERROR_ID_PREFIX = "ime_"

#: 单次导入的行数上限：防止一个请求无限撑大事务与批次错误表。
MAX_IMPORT_ROWS = 1000


def generate_activity_record_id() -> str:
    """生成 ``act_`` + 32 位 UUID hex 的活性记录主键。"""
    return f"{ACTIVITY_RECORD_ID_PREFIX}{uuid.uuid4().hex}"


def generate_import_batch_id() -> str:
    """生成 ``imp_`` + 32 位 UUID hex 的导入批次主键。"""
    return f"{IMPORT_BATCH_ID_PREFIX}{uuid.uuid4().hex}"


def generate_import_error_id() -> str:
    """生成 ``ime_`` + 32 位 UUID hex 的导入错误主键。"""
    return f"{IMPORT_ERROR_ID_PREFIX}{uuid.uuid4().hex}"


def _in_clause(column: str, values: tuple[str, ...], *, nullable: bool = False) -> str:
    literals = ", ".join(f"'{value}'" for value in values)
    body = f"{column} IN ({literals})"
    return f"{column} IS NULL OR {body}" if nullable else body


class ActivityRecord(Base):
    """实测活性值（DATA-02-3）。"""

    __tablename__ = "activity_record"
    __table_args__ = (
        CheckConstraint(
            _in_clause("source_type", SOURCE_TYPES),
            name="ck_activity_record_source_type",
        ),
        CheckConstraint(
            _in_clause("relation_type", RELATION_TYPES, nullable=True),
            name="ck_activity_record_relation_type",
        ),
        CheckConstraint(
            _in_clause("result_status", RESULT_STATUSES, nullable=True),
            name="ck_activity_record_result_status",
        ),
        # 项目活性列表：项目等值 + 创建时间倒序翻页。
        Index("ix_activity_record_project_created", "project_id", "created_at"),
        # 单个候选物的指标演进 / 按指标筛选。
        Index(
            "ix_activity_record_candidate_metric",
            "candidate_id",
            "metric_code",
        ),
        # 删除靶点 / 数据集时按外键列反查并置空（PG 不会自动为引用列建索引）。
        Index("ix_activity_record_target_id", "target_id"),
        Index("ix_activity_record_dataset_id", "dataset_id"),
    )

    activity_id = Column(
        String(40), primary_key=True, default=generate_activity_record_id
    )
    project_id = Column(
        String(40),
        ForeignKey("projects.id", name="fk_activity_record_project_id"),
        nullable=False,
    )
    compound_id = Column(
        String(40),
        ForeignKey("compounds.id", name="fk_activity_record_compound_id"),
        nullable=True,
    )
    candidate_id = Column(
        String(40),
        ForeignKey("candidates.id", name="fk_activity_record_candidate_id"),
        nullable=True,
    )
    target_id = Column(
        String(40),
        ForeignKey("targets.id", name="fk_activity_record_target_id"),
        nullable=True,
    )
    assay_name = Column(String(300), nullable=False)
    assay_type = Column(String(64), nullable=True)
    metric_code = Column(String(32), nullable=False)
    metric_name = Column(String(64), nullable=True)
    metric_value = Column(Numeric(18, 6, asdecimal=True), nullable=False)
    unit = Column(String(32), nullable=True)
    relation_type = Column(String(8), nullable=True)
    result_status = Column(String(16), nullable=True)
    source_type = Column(String(16), nullable=False)
    dataset_id = Column(
        String(40),
        ForeignKey("datasets.id", name="fk_activity_record_dataset_id"),
        nullable=True,
    )
    import_batch_id = Column(
        String(40),
        ForeignKey(
            "import_batch.import_batch_id",
            name="fk_activity_record_import_batch_id",
        ),
        nullable=True,
    )
    literature_id = Column(String(40), nullable=True)
    experiment_id = Column(String(40), nullable=True)
    measured_at = Column(DateTime, nullable=True)
    created_by = Column(String(64), nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    #: 软删除：活性数据是溯源链的一环，删除只打标记，物理清理由生命周期任务负责。
    deleted_at = Column(DateTime, nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ActivityRecord {self.activity_id} project={self.project_id} "
            f"{self.metric_code}={self.metric_value}>"
        )


class ImportBatch(Base):
    """一次导入的批次头（DATA-03-4）。"""

    __tablename__ = "import_batch"
    __table_args__ = (
        CheckConstraint(
            _in_clause("business_type", BUSINESS_TYPES),
            name="ck_import_batch_business_type",
        ),
        CheckConstraint(
            _in_clause("source_type", BATCH_SOURCE_TYPES, nullable=True),
            name="ck_import_batch_source_type",
        ),
        CheckConstraint(
            _in_clause("status", BATCH_STATUSES),
            name="ck_import_batch_status",
        ),
        # 批次列表：项目等值 + 创建时间倒序翻页。
        Index("ix_import_batch_project_created", "project_id", "created_at"),
        # 按业务类型 / 状态筛选。
        Index(
            "ix_import_batch_project_business_status",
            "project_id",
            "business_type",
            "status",
        ),
    )

    import_batch_id = Column(
        String(40), primary_key=True, default=generate_import_batch_id
    )
    project_id = Column(
        String(40),
        ForeignKey("projects.id", name="fk_import_batch_project_id"),
        nullable=False,
    )
    dataset_id = Column(
        String(40),
        ForeignKey("datasets.id", name="fk_import_batch_dataset_id"),
        nullable=True,
    )
    batch_no = Column(String(64), nullable=False)
    business_type = Column(String(32), nullable=False)
    source_type = Column(String(32), nullable=True)
    source_system = Column(String(128), nullable=True)
    source_uri = Column(String(1000), nullable=True)
    file_id = Column(
        String(40),
        ForeignKey("files.id", name="fk_import_batch_file_id"),
        nullable=True,
    )
    total_rows = Column(Integer, nullable=False, default=0, server_default=text("0"))
    success_rows = Column(Integer, nullable=False, default=0, server_default=text("0"))
    failed_rows = Column(Integer, nullable=False, default=0, server_default=text("0"))
    status = Column(String(16), nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    operator_id = Column(String(40), nullable=True)
    operator_name = Column(String(64), nullable=True)
    error_summary = Column(String(2000), nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ImportBatch {self.import_batch_id} {self.batch_no} "
            f"{self.status} {self.success_rows}/{self.total_rows}>"
        )


class ImportError(Base):
    """批次内逐行错误（DATA-03-4）。"""

    __tablename__ = "import_error"
    __table_args__ = (
        # 批次错误列表：批次等值 + 行号顺序（翻页稳定）。
        Index("ix_import_error_batch_row", "import_batch_id", "row_no"),
    )

    import_error_id = Column(
        String(40), primary_key=True, default=generate_import_error_id
    )
    import_batch_id = Column(
        String(40),
        ForeignKey(
            "import_batch.import_batch_id",
            name="fk_import_error_import_batch_id",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    row_no = Column(Integer, nullable=False)
    column_name = Column(String(128), nullable=True)
    error_code = Column(String(64), nullable=True)
    error_message = Column(String(2000), nullable=False)
    #: 原始行数据的 JSON 文本；DM8 上落 CLOB，故不参与 DISTINCT / 排序。
    raw_data = Column(Text, nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ImportError {self.import_error_id} batch={self.import_batch_id} "
            f"row={self.row_no} {self.error_code}>"
        )


__all__ = [
    "ActivityRecord",
    "ImportBatch",
    "ImportError",
    "SOURCE_TYPES",
    "RELATION_TYPES",
    "RESULT_STATUSES",
    "BUSINESS_TYPES",
    "BATCH_SOURCE_TYPES",
    "BATCH_STATUSES",
    "ACTIVITY_RECORD_ID_PREFIX",
    "IMPORT_BATCH_ID_PREFIX",
    "IMPORT_ERROR_ID_PREFIX",
    "MAX_IMPORT_ROWS",
    "generate_activity_record_id",
    "generate_import_batch_id",
    "generate_import_error_id",
]
