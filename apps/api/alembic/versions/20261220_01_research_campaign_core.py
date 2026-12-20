"""Research Campaign v2.0 核心表（Wave 0 骨架）。

新增 campaigns / campaign_revisions / campaign_grants / research_branches 四张表，
对应《AIDD 总体与三阶段详细设计 v2.0》§7.1 的核心持久化对象。不修改任何既有表。

幂等语义：仓库基线迁移 ``20260624_01`` 通过 ``Base.metadata.create_all(checkfirst=True)``
建表，``app.models`` 已注册 campaigns 模型，因此基线在任何库上都会提前建出这四张表。
本迁移遵循仓库既有的「幂等跳过」约定，不再把同名表视为冲突；但为避免误把外部/其他
来源的同名表当成本迁移的表并在回滚时误删，``upgrade`` 与 ``downgrade`` 都会先核对
已存在目标表的**列签名**（列集合必须与本迁移期望完全一致）：

* 结构签名一致 → 视为本迁移的表，``upgrade`` 跳过创建，``downgrade`` 允许删除；
* 结构签名不一致 → 抛出 ``RuntimeError``（包含表名与差异），``upgrade`` 不做部分创建，
  ``downgrade`` 不删除任何表，交由人工确认来源。

JSONB：§7.1 指定规则/清单类字段使用 PostgreSQL ``JSONB``。迁移以
``sa.JSON().with_variant(JSONB, "postgresql")`` 声明，PostgreSQL 上生成 ``JSONB``，
SQLite 与达梦 8 仍分别编译为通用 JSON / CLOB。

Revision ID: 20261220_01
Revises: 20261218_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261220_01"
down_revision = "20261210_01"
BASELINE_REVISION = "20260624_01"
OWNERSHIP_TABLE = "arch_v2_table_ownership"
branch_labels = None
depends_on = None

TABLE_NAMES: tuple[str, ...] = (
    "campaigns",
    "campaign_revisions",
    "campaign_grants",
    "research_branches",
)

#: 四张表的期望列签名（与 app/models/campaigns.py 及本迁移 create_table 完全一致）。
EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "campaigns": frozenset(
        {
            "id",
            "project_id",
            "owner_id",
            "status",
            "current_revision",
            "event_seq",
            "current_rec_id",
            "created_at",
            "updated_at",
        }
    ),
    "campaign_revisions": frozenset(
        {
            "id",
            "campaign_id",
            "revision",
            "parent_rev",
            "goal",
            "snapshot_ref",
            "hard",
            "preferences",
            "plan_ref",
            "digest",
            "actor_id",
            "created_at",
            "updated_at",
        }
    ),
    "campaign_grants": frozenset(
        {
            "id",
            "campaign_id",
            "base_revision",
            "actor_id",
            "scope",
            "digest",
            "expires_at",
            "revoked_at",
            "created_at",
            "updated_at",
        }
    ),
    "research_branches": frozenset(
        {
            "id",
            "campaign_id",
            "revision",
            "cycle",
            "route",
            "instance",
            "status",
            "control_epoch",
            "reason",
            "depends_on",
            "created_at",
            "updated_at",
        }
    ),
}


def _json_type() -> sa.types.TypeEngine:
    """PostgreSQL 用 ``JSONB``（设计 §7.1），SQLite / 达梦沿用通用 ``JSON``。"""
    return sa.JSON().with_variant(JSONB, "postgresql")


def _existing_target_columns() -> dict[str, set[str]]:
    """返回已存在的目标表及其实际列集合。"""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    return {
        table_name: {column["name"] for column in inspector.get_columns(table_name)}
        for table_name in TABLE_NAMES
        if table_name in existing_tables
    }


#: Phase B 迁移 ``20261220_02`` 在 research_branches 上追加的扩展列。基线
#: ``20260624_01`` 的 ``create_all`` 会按最新 metadata 预建这些列，因此 01 的
#: 列签名需同时接受 Phase A 基准列集与「基准列 + Phase B 扩展列」两种形态，
#: 以免与 02 的幂等列补齐冲突；其它任意额外/缺失列仍会被拒绝。
PHASE_B_BRANCH_EXTENSION_COLUMNS: frozenset[str] = frozenset(
    {"controller", "paused", "required", "input_digest", "route_state"}
)


def _allowed_signatures(table_name: str, expected: set[str]) -> list[set[str]]:
    signatures = [expected]
    if table_name == "research_branches":
        signatures.append(expected | set(PHASE_B_BRANCH_EXTENSION_COLUMNS))
    return signatures


def _column_mismatches(
    existing_columns: dict[str, set[str]],
) -> dict[str, dict[str, list[str]]]:
    """比较已存在目标表的列集合与期望签名，返回差异明细。"""
    mismatches: dict[str, dict[str, list[str]]] = {}
    for table_name, actual_columns in existing_columns.items():
        expected = set(EXPECTED_COLUMNS[table_name])
        allowed = _allowed_signatures(table_name, expected)
        if actual_columns in allowed:
            continue
        nearest = min(allowed, key=lambda signature: len(signature ^ actual_columns))
        mismatches[table_name] = {
            "missing": sorted(nearest - actual_columns),
            "unexpected": sorted(actual_columns - nearest),
        }
    return mismatches


def _format_mismatches(mismatches: dict[str, dict[str, list[str]]]) -> str:
    return "；".join(
        f"{table_name}（缺少列：{detail['missing'] or '无'}，"
        f"多出列：{detail['unexpected'] or '无'}）"
        for table_name, detail in sorted(mismatches.items())
    )


def upgrade() -> None:
    existing = _existing_target_columns()
    mismatches = _column_mismatches(existing)
    if mismatches:
        raise RuntimeError(
            "迁移 20261220_01 拒绝执行：已存在同名表但列签名与迁移期望不一致："
            f"{_format_mismatches(mismatches)}。请人工确认这些表的来源后处理；"
            "本迁移不会跳过结构不匹配的表，也不会部分创建。"
        )

    # 结构签名一致的同名表（例如基线 20260624_01 的 create_all 已建出）幂等跳过。
    if "campaigns" not in existing:
        op.create_table(
            "campaigns",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
            sa.Column("current_revision", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("event_seq", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_rec_id", sa.String(length=36), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_campaigns_project_updated", "campaigns", ["project_id", "updated_at", "id"])

    if "campaign_revisions" not in existing:
        op.create_table(
            "campaign_revisions",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "campaign_id",
                sa.String(length=36),
                sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("parent_rev", sa.Integer(), nullable=True),
            sa.Column("goal", sa.Text(), nullable=False, server_default=""),
            sa.Column("snapshot_ref", sa.String(length=255), nullable=True),
            sa.Column("hard", _json_type(), nullable=False, server_default="{}"),
            sa.Column("preferences", _json_type(), nullable=False, server_default="{}"),
            sa.Column("plan_ref", sa.String(length=255), nullable=True),
            sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("actor_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("campaign_id", "revision", name="uq_campaign_revisions_campaign_revision"),
        )

    if "campaign_grants" not in existing:
        op.create_table(
            "campaign_grants",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "campaign_id",
                sa.String(length=36),
                sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("base_revision", sa.Integer(), nullable=False),
            sa.Column("actor_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("scope", _json_type(), nullable=False, server_default="{}"),
            sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_campaign_grants_campaign", "campaign_grants", ["campaign_id"])

    if "research_branches" not in existing:
        op.create_table(
            "research_branches",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "campaign_id",
                sa.String(length=36),
                sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("cycle", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("route", sa.String(length=64), nullable=False),
            sa.Column("instance", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("control_epoch", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("depends_on", _json_type(), nullable=False, server_default="[]"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "campaign_id", "revision", "cycle", "route", "instance",
                name="uq_research_branches_route_instance",
            ),
        )


def _cleanup_baseline_ownership(bind) -> None:
    """删除本迁移四张表（及 research_branches 扩展列）的 baseline 归属行。

    账本表不存在时安全跳过；清理表行与所有列行，避免旧凭据在后续重升级中
    误认领外部新增列。
    """
    inspector = sa.inspect(bind)
    if OWNERSHIP_TABLE not in set(inspector.get_table_names()):
        return
    dropped_tables = set(TABLE_NAMES)
    rows = bind.execute(
        sa.text(
            f"SELECT object_type, object_name FROM {OWNERSHIP_TABLE} "
            "WHERE revision = :revision"
        ),
        {"revision": BASELINE_REVISION},
    ).fetchall()
    deletions = []
    for object_type, object_name in rows:
        if object_type == "table" and object_name in dropped_tables:
            deletions.append((object_type, object_name))
        elif object_type == "column":
            if any(
                object_name.startswith(f"{table_name}.")
                for table_name in dropped_tables
            ):
                deletions.append((object_type, object_name))
    if not deletions:
        return
    bind.execute(
        sa.text(
            f"DELETE FROM {OWNERSHIP_TABLE} "
            "WHERE revision = :revision AND object_type = :object_type "
            "AND object_name = :object_name"
        ),
        [
            {
                "revision": BASELINE_REVISION,
                "object_type": object_type,
                "object_name": object_name,
            }
            for object_type, object_name in deletions
        ],
    )


def downgrade() -> None:
    """校验已存在目标表的列签名后按创建逆序删除；签名不匹配时不删除任何表。"""
    existing = _existing_target_columns()
    mismatches = _column_mismatches(existing)
    if mismatches:
        raise RuntimeError(
            "迁移 20261220_01 拒绝回滚：已存在同名表但列签名与迁移期望不一致："
            f"{_format_mismatches(mismatches)}。未删除任何表，请人工确认来源。"
        )
    bind = op.get_bind()
    if "research_branches" in existing:
        op.drop_table("research_branches")
    if "campaign_grants" in existing:
        op.drop_table("campaign_grants")
    if "campaign_revisions" in existing:
        op.drop_table("campaign_revisions")
    if "campaigns" in existing:
        op.drop_table("campaigns")
    _cleanup_baseline_ownership(bind)
