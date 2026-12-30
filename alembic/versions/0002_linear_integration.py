"""Linear integration: issue sync columns, linear_configs, linear_sync_runs.

Revision ID: 0002_linear_integration
Revises: 0001_initial
Create Date: 2026-12-30
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_linear_integration"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("issues", sa.Column("linear_issue_id", sa.String(length=128), nullable=True))
    op.add_column("issues", sa.Column("linear_issue_identifier", sa.String(length=64), nullable=True))
    op.add_column("issues", sa.Column("linear_issue_url", sa.String(length=512), nullable=True))
    op.add_column("issues", sa.Column("linear_synced_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_issues_linear_issue_id", "issues", ["linear_issue_id"])

    op.create_table(
        "linear_configs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("encrypted_api_key", sa.Text(), nullable=True),
        sa.Column("workspace_name", sa.String(length=255), nullable=True),
        sa.Column("team_id", sa.String(length=128), nullable=True),
        sa.Column("team_name", sa.String(length=255), nullable=True),
        sa.Column("daily_sync_time", sa.String(length=8), nullable=False, server_default="11:00"),
        sa.Column(
            "issue_title_template",
            sa.String(length=255),
            nullable=False,
            server_default="Reported issues on [date]",
        ),
        sa.Column("auto_sync_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_status", sa.String(length=32), nullable=False, server_default="never"),
        sa.Column("last_sync_error", sa.Text(), nullable=True),
        sa.Column("last_linear_issue_identifier", sa.String(length=64), nullable=True),
        sa.Column("last_linear_issue_url", sa.String(length=512), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "linear_sync_runs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("trigger_type", sa.String(length=16), nullable=False),
        sa.Column("sync_date", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("linear_issue_id", sa.String(length=128), nullable=True),
        sa.Column("linear_issue_identifier", sa.String(length=64), nullable=True),
        sa.Column("linear_issue_url", sa.String(length=512), nullable=True),
        sa.Column("issues_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_linear_sync_runs_sync_date", "linear_sync_runs", ["sync_date"])


def downgrade() -> None:
    op.drop_index("ix_linear_sync_runs_sync_date", table_name="linear_sync_runs")
    op.drop_table("linear_sync_runs")
    op.drop_table("linear_configs")
    op.drop_index("ix_issues_linear_issue_id", table_name="issues")
    with op.batch_alter_table("issues") as batch:
        batch.drop_column("linear_synced_at")
        batch.drop_column("linear_issue_url")
        batch.drop_column("linear_issue_identifier")
        batch.drop_column("linear_issue_id")
