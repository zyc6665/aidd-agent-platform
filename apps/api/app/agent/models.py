"""智能体会话与消息（演示版）。

刻意与 ``app/models/`` 下的核心模型分开放：本模块随功能一起可整体删除，
迁移里也只建这两张表，不触碰任何既有表。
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
