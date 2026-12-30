from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from relay.db.base import Base, UTCDateTime, utc_now


class UserRole(StrEnum):
    ADMIN = "admin"
    AGENT = "agent"
    VIEWER = "viewer"


class ConnectionStatus(StrEnum):
    CONNECTED = "connected"
    CONNECTING = "connecting"
    DISCONNECTED = "disconnected"
    AUTH_EXPIRED = "auth_expired"
    ERROR = "error"


class IssueStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    CLOSED = "closed"


class SyncStatus(StrEnum):
    NEVER = "never"
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


class CommandStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default=UserRole.AGENT.value)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class WhatsAppConnection(Base):
    __tablename__ = "whatsapp_connections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_identifier: Mapped[str | None] = mapped_column(String(128), nullable=True)
    connection_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ConnectionStatus.DISCONNECTED.value
    )
    encrypted_session_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    qr_code_data_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    qr_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_connected_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_disconnected_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    worker_heartbeat_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class WhatsAppGroup(Base):
    __tablename__ = "whatsapp_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_group_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    group_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    community_jid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    community_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_community: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_joined: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    participant_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_monitored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    issues: Mapped[list[Issue]] = relationship(back_populates="source_group")
    sync_checkpoint: Mapped[SyncCheckpoint | None] = relationship(
        back_populates="group", uselist=False, cascade="all, delete-orphan"
    )


class AppSettings(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issue_tag: Mapped[str] = mapped_column(String(64), nullable=False, default="#issue")
    grouping_window_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    daily_sync_time: Mapped[str] = mapped_column(String(8), nullable=False, default="11:00")
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Karachi")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class Issue(Base):
    __tablename__ = "issues"
    __table_args__ = (
        Index("ix_issues_created_at", "created_at"),
        Index("ix_issues_status", "status"),
        Index("ix_issues_group_sender_last_msg", "source_group_id", "created_by_sender_id", "last_message_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    initial_message: Mapped[str] = mapped_column(Text, nullable=False)
    source_group_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_groups.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    created_by_sender_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    created_by_sender_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=IssueStatus.OPEN.value)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )
    last_message_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    # None means the issue is still pending for Linear; set once a sync includes it.
    linear_issue_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    linear_issue_identifier: Mapped[str | None] = mapped_column(String(64), nullable=True)
    linear_issue_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    linear_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    source_group: Mapped[WhatsAppGroup] = relationship(back_populates="issues")
    messages: Mapped[list[IssueMessage]] = relationship(
        back_populates="issue",
        cascade="all, delete-orphan",
        order_by="IssueMessage.whatsapp_timestamp.asc(), IssueMessage.id.asc()",
    )


class IssueMessage(Base):
    __tablename__ = "issue_messages"
    __table_args__ = (
        UniqueConstraint("external_message_id", name="uq_issue_messages_external_id"),
        Index("ix_issue_messages_issue_id", "issue_id"),
        Index("ix_issue_messages_external_id", "external_message_id"),
        Index("ix_issue_messages_sender_id", "sender_id"),
        Index("ix_issue_messages_whatsapp_ts", "whatsapp_timestamp"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issue_id: Mapped[int] = mapped_column(
        ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
    )
    external_message_id: Mapped[str] = mapped_column(String(191), nullable=False)
    sender_id: Mapped[str] = mapped_column(String(128), nullable=False)
    sender_alt_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    sender_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    message_text: Mapped[str] = mapped_column(Text, nullable=False)
    whatsapp_timestamp: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)

    issue: Mapped[Issue] = relationship(back_populates="messages")


class SyncCheckpoint(Base):
    __tablename__ = "sync_checkpoints"
    __table_args__ = (
        UniqueConstraint("group_id", name="uq_sync_checkpoints_group_id"),
        Index("ix_sync_checkpoints_status", "last_sync_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("whatsapp_groups.id", ondelete="CASCADE"), nullable=False, index=True
    )
    last_successful_sync_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_processed_message_id: Mapped[str | None] = mapped_column(String(191), nullable=True)
    last_processed_message_from_me: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_processed_message_ts: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_sync_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=SyncStatus.NEVER.value
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    group: Mapped[WhatsAppGroup] = relationship(back_populates="sync_checkpoint")


class LidMapping(Base):
    """Maps WhatsApp opaque @lid identifiers to phone-number JIDs (@s.whatsapp.net)."""

    __tablename__ = "lid_mappings"

    lid_jid: Mapped[str] = mapped_column(String(128), primary_key=True)
    pn_jid: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class LinearSyncTrigger(StrEnum):
    DAILY = "daily"
    MANUAL = "manual"


class LinearSyncRunStatus(StrEnum):
    SUCCESS = "success"
    SKIPPED = "skipped"
    FAILED = "failed"


class LinearConfig(Base):
    """Single-row Linear integration config."""

    __tablename__ = "linear_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    encrypted_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    workspace_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    team_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    daily_sync_time: Mapped[str] = mapped_column(String(8), nullable=False, default="11:00")
    issue_title_template: Mapped[str] = mapped_column(
        String(255), nullable=False, default="Reported issues on [date]"
    )
    auto_sync_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_sync_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=SyncStatus.NEVER.value
    )
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_linear_issue_identifier: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_linear_issue_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # JSON list of {"name", "phone"}; phones are digits only (see linear_service.normalize_phone).
    report_recipients_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class LinearSyncRun(Base):
    __tablename__ = "linear_sync_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trigger_type: Mapped[str] = mapped_column(String(16), nullable=False)
    sync_date: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    linear_issue_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    linear_issue_identifier: Mapped[str | None] = mapped_column(String(64), nullable=True)
    linear_issue_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    issues_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class WorkerCommand(Base):
    """DB-backed command queue so FastAPI never holds a WhatsApp socket."""

    __tablename__ = "worker_commands"
    __table_args__ = (Index("ix_worker_commands_status_created", "status", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    command: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=CommandStatus.PENDING.value)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
