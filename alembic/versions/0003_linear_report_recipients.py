"""Linear report recipients: WhatsApp contacts told about each successful Linear sync.

Revision ID: 0003_linear_report_recipients
Revises: 0002_linear_integration
Create Date: 2026-12-30
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_linear_report_recipients"
down_revision: str | None = "0002_linear_integration"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "linear_configs",
        sa.Column("report_recipients_json", sa.Text(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    with op.batch_alter_table("linear_configs") as batch:
        batch.drop_column("report_recipients_json")
