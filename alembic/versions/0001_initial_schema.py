"""Initial Relay schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-30
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("issue_tag", sa.String(length=64), nullable=False),
        sa.Column("grouping_window_minutes", sa.Integer(), nullable=False),
        sa.Column("daily_sync_time", sa.String(length=8), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "lid_mappings",
        sa.Column("lid_jid", sa.String(length=128), nullable=False),
        sa.Column("pn_jid", sa.String(length=128), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("lid_jid"),
    )
    op.create_index("ix_lid_mappings_pn_jid", "lid_mappings", ["pn_jid"])

    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("password_hash", sa.String(length=512), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.create_index("ix_users_email", "users", ["email"])

    op.create_table(
        "whatsapp_connections",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("account_identifier", sa.String(length=128), nullable=True),
        sa.Column("connection_status", sa.String(length=32), nullable=False),
        sa.Column("encrypted_session_ref", sa.Text(), nullable=True),
        sa.Column("qr_code_data_url", sa.Text(), nullable=True),
        sa.Column("qr_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_disconnected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("worker_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "whatsapp_groups",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("external_group_id", sa.String(length=128), nullable=False),
        sa.Column("group_name", sa.String(length=255), nullable=False),
        sa.Column("community_jid", sa.String(length=128), nullable=True),
        sa.Column("community_name", sa.String(length=255), nullable=True),
        sa.Column("is_community", sa.Boolean(), nullable=False),
        sa.Column("is_joined", sa.Boolean(), nullable=False),
        sa.Column("participant_count", sa.Integer(), nullable=True),
        sa.Column("is_monitored", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("external_group_id"),
    )
    op.create_index("ix_whatsapp_groups_external_group_id", "whatsapp_groups", ["external_group_id"])
    op.create_index("ix_whatsapp_groups_community_jid", "whatsapp_groups", ["community_jid"])
    op.create_index("ix_whatsapp_groups_is_monitored", "whatsapp_groups", ["is_monitored"])

    op.create_table(
        "worker_commands",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("command", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_worker_commands_status_created", "worker_commands", ["status", "created_at"])

    op.create_table(
        "issues",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("initial_message", sa.Text(), nullable=False),
        sa.Column("source_group_id", sa.Integer(), nullable=False),
        sa.Column("created_by_sender_id", sa.String(length=128), nullable=False),
        sa.Column("created_by_sender_name", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["source_group_id"], ["whatsapp_groups.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_issues_created_at", "issues", ["created_at"])
    op.create_index("ix_issues_status", "issues", ["status"])
    op.create_index("ix_issues_source_group_id", "issues", ["source_group_id"])
    op.create_index("ix_issues_created_by_sender_id", "issues", ["created_by_sender_id"])
    op.create_index(
        "ix_issues_group_sender_last_msg",
        "issues",
        ["source_group_id", "created_by_sender_id", "last_message_at"],
    )

    op.create_table(
        "issue_messages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("issue_id", sa.Integer(), nullable=False),
        sa.Column("external_message_id", sa.String(length=191), nullable=False),
        sa.Column("sender_id", sa.String(length=128), nullable=False),
        sa.Column("sender_alt_id", sa.String(length=128), nullable=True),
        sa.Column("sender_name", sa.String(length=255), nullable=True),
        sa.Column("message_text", sa.Text(), nullable=False),
        sa.Column("whatsapp_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["issue_id"], ["issues.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("external_message_id", name="uq_issue_messages_external_id"),
    )
    op.create_index("ix_issue_messages_issue_id", "issue_messages", ["issue_id"])
    op.create_index("ix_issue_messages_external_id", "issue_messages", ["external_message_id"])
    op.create_index("ix_issue_messages_sender_id", "issue_messages", ["sender_id"])
    op.create_index("ix_issue_messages_whatsapp_ts", "issue_messages", ["whatsapp_timestamp"])

    op.create_table(
        "sync_checkpoints",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("last_successful_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_processed_message_id", sa.String(length=191), nullable=True),
        sa.Column("last_processed_message_from_me", sa.Boolean(), nullable=False),
        sa.Column("last_processed_message_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_status", sa.String(length=32), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["whatsapp_groups.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("group_id", name="uq_sync_checkpoints_group_id"),
    )
    op.create_index("ix_sync_checkpoints_group_id", "sync_checkpoints", ["group_id"])
    op.create_index("ix_sync_checkpoints_status", "sync_checkpoints", ["last_sync_status"])


def downgrade() -> None:
    op.drop_table("sync_checkpoints")
    op.drop_table("issue_messages")
    op.drop_table("issues")
    op.drop_table("worker_commands")
    op.drop_table("whatsapp_groups")
    op.drop_table("whatsapp_connections")
    op.drop_table("users")
    op.drop_table("lid_mappings")
    op.drop_table("app_settings")
