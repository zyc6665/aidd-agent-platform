"""智能体会话、消息与审计事件。

刻意与 ``app/models/`` 下的核心模型分开放：本模块随功能一起可整体删除，
迁移里也只建这几张表，不触碰任何既有表。
"""

from sqlalchemy import JSON, Column, ForeignKey, Index, String, Text

from app.database.base import Base, TimestampMixin, UUIDMixin


class AgentSession(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "agent_sessions"
    __table_args__ = (Index("ix_agent_sessions_project_user", "project_id", "user_id"),)

    # project_id 不单独建索引：已被复合索引 ix_agent_sessions_project_user 前缀覆盖。
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(200), nullable=False, default="新会话")
    status = Column(String(32), nullable=False, default="idle", index=True)
    # {intent, narrative, steps: [...], model, error, protein_id}
    state = Column(JSON, nullable=False, default=dict)


class AgentMessage(Base, TimestampMixin, UUIDMixin):
    __tablename__ = "agent_messages"

    session_id = Column(
        String(36),
        ForeignKey("agent_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(String(16), nullable=False)  # user | assistant
    content = Column(Text, nullable=False, default="")
    meta = Column(JSON, nullable=False, default=dict)


class AgentAuditEvent(Base, TimestampMixin, UUIDMixin):
    """会话级只追加审计事件（run manifest 的证据链，不回改、不删除）。

    ``event_hash = sha256(prev_hash + 规范化载荷)`` 形成链，验证一次即可
    证明事件序列没有被事后篡改。
    """

    __tablename__ = "agent_audit_events"
    __table_args__ = (
        Index("ix_agent_audit_events_session_created", "session_id", "created_at"),
        Index("ix_agent_audit_events_project", "project_id"),
    )

    session_id = Column(
        String(36),
        ForeignKey("agent_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    plan_id = Column(String(64), nullable=True)
    kind = Column(String(32), nullable=False)  # tool_call | plan_approved | plan_rejected | ...
    actor_user_id = Column(String(36), ForeignKey("users.id"), nullable=True)
    payload = Column(JSON, nullable=False, default=dict)
    prev_hash = Column(String(64), nullable=False, default="")
    event_hash = Column(String(64), nullable=False, default="")
