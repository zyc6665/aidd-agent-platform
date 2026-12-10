"""预测结果模型（ADMET-05 / G3 / D-05 / D-08）。

对齐《04A-达梦8-DDL/01_create_tables.sql》的 ``prediction_result``：

一条记录 = 一次任务对某个候选物产出的**单个**指标值（亲和力 / ADMET /
理化性质）。同一候选物在同一任务下可有多条（``BBB`` / ``logP`` / ``logD`` /
``TPSA`` / ``QED`` / ``BINDING_AFFINITY`` …），由 ``metric_code`` 区分。

跨方言口径：只用 ``String`` / ``DateTime`` / ``Numeric`` 通用类型与
``CURRENT_TIMESTAMP`` 默认值，PostgreSQL、SQLite、达梦 8 均可执行；主键沿用
附件 DDL 的 ``VARCHAR(40)``，用 ``prd_`` + UUID hex 生成，与
``project_data_grant`` 的取号方式一致。
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    text,
)
from sqlalchemy.orm import relationship

from app.common.time import utcnow
from app.database.base import Base

#: 指标分组（对应 DDL 的 ``metric_group``）。
METRIC_GROUP_AFFINITY = "AFFINITY"
METRIC_GROUP_ADMET = "ADMET"
METRIC_GROUP_PHYSICOCHEMICAL = "PHYSICOCHEMICAL"
METRIC_GROUPS = (
    METRIC_GROUP_AFFINITY,
    METRIC_GROUP_ADMET,
    METRIC_GROUP_PHYSICOCHEMICAL,
)

#: 结论（对应 DDL 的 ``verdict``）。
VERDICT_GOOD = "GOOD"
VERDICT_MODERATE = "MODERATE"
VERDICT_POOR = "POOR"
VERDICT_UNKNOWN = "UNKNOWN"
VERDICTS = (
    VERDICT_GOOD,
    VERDICT_MODERATE,
    VERDICT_POOR,
    VERDICT_UNKNOWN,
)

#: 筛查最常用的核心指标：血脑屏障通透性。
METRIC_CODE_BBB = "BBB"

PREDICTION_RESULT_ID_PREFIX = "prd_"

#: 单次批量写入的指标条数上限：防止一次请求无限撑大事务。
MAX_BATCH_METRICS = 500


def generate_prediction_result_id() -> str:
    """生成 40 字符以内的预测结果主键：``prd_`` + 32 位 UUID hex。"""
    return f"{PREDICTION_RESULT_ID_PREFIX}{uuid.uuid4().hex}"


class PredictionResult(Base):
    """预测结果（ADMET / 亲和力 / 理化性质）。"""

    __tablename__ = "prediction_result"
    __table_args__ = (
        CheckConstraint(
            "metric_group IN ('AFFINITY', 'ADMET', 'PHYSICOCHEMICAL')",
            name="ck_prediction_result_metric_group",
        ),
        CheckConstraint(
            "verdict IS NULL OR verdict IN ('GOOD', 'MODERATE', 'POOR', 'UNKNOWN')",
            name="ck_prediction_result_verdict",
        ),
        # 项目结果列表 / 筛查：项目等值 + 创建时间倒序翻页。
        Index(
            "ix_prediction_result_project_created",
            "project_id",
            "created_at",
        ),
        # 按任务回读一次运行的完整指标集。
        Index(
            "ix_prediction_result_task_created",
            "task_id",
            "created_at",
        ),
        # 按指标筛选 / 排序：项目 + 分组 + 指标编码。
        Index(
            "ix_prediction_result_project_metric",
            "project_id",
            "metric_group",
            "metric_code",
        ),
        # 单个候选物的指标演进（筛查时取每个指标的最新值）。
        Index(
            "ix_prediction_result_candidate_created",
            "candidate_id",
            "created_at",
        ),
        # 筛查「取最新」窗口函数：项目等值 + 分区键 (candidate_id, metric_code)
        # + 排序键 created_at（迁移 20261209_01）。
        Index(
            "ix_prediction_result_proj_cand_metric_created",
            "project_id",
            "candidate_id",
            "metric_code",
            "created_at",
        ),
    )

    result_id = Column(
        String(40), primary_key=True, default=generate_prediction_result_id
    )
    task_id = Column(
        String(40),
        ForeignKey("tasks.id", name="fk_prediction_result_task_id"),
        nullable=False,
    )
    project_id = Column(
        String(40),
        ForeignKey("projects.id", name="fk_prediction_result_project_id"),
        nullable=False,
    )
    candidate_id = Column(
        String(40),
        ForeignKey(
            "candidates.id", name="fk_prediction_result_candidate_id"
        ),
        nullable=True,
    )
    target_id = Column(
        String(40),
        ForeignKey("targets.id", name="fk_prediction_result_target_id"),
        nullable=True,
    )
    metric_group = Column(String(32), nullable=False)
    metric_code = Column(String(64), nullable=False)
    metric_name = Column(String(128), nullable=True)
    metric_value = Column(Numeric(18, 6, asdecimal=True), nullable=True)
    value_text = Column(String(500), nullable=True)
    unit = Column(String(32), nullable=True)
    verdict = Column(String(16), nullable=True)
    confidence = Column(Numeric(6, 4), nullable=True)
    model_id = Column(String(40), nullable=True)
    model_name = Column(String(128), nullable=True)
    model_version = Column(String(64), nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    task = relationship("Task")
    project = relationship("Project")
    candidate = relationship("Candidate")
    target = relationship("Target")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<PredictionResult {self.result_id} "
            f"task={self.task_id} candidate={self.candidate_id} "
            f"{self.metric_group}:{self.metric_code}={self.metric_value}>"
        )


__all__ = [
    "PredictionResult",
    "METRIC_GROUP_AFFINITY",
    "METRIC_GROUP_ADMET",
    "METRIC_GROUP_PHYSICOCHEMICAL",
    "METRIC_GROUPS",
    "VERDICT_GOOD",
    "VERDICT_MODERATE",
    "VERDICT_POOR",
    "VERDICT_UNKNOWN",
    "VERDICTS",
    "METRIC_CODE_BBB",
    "PREDICTION_RESULT_ID_PREFIX",
    "MAX_BATCH_METRICS",
    "generate_prediction_result_id",
]
