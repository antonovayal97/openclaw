"""Add recurrence column for repeating reminders.

Revision ID: 0008_reminder_recurrence
Revises: 0007_tasks
Create Date: 2026-12-27
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_reminder_recurrence"
down_revision: Union[str, None] = "0007_tasks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "reminders",
        sa.Column("recurrence", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "reminders",
        sa.Column("anchor_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("reminders", "anchor_at")
    op.drop_column("reminders", "recurrence")
