"""Add reminders table, digest preferences and expiry reminder tracking.

Revision ID: 0005_reminders_digests
Revises: 0004_payment_plan_code
Create Date: 2026-12-25
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_reminders_digests"
down_revision: Union[str, None] = "0004_payment_plan_code"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "reminders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="pending"
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_reminders_user_id", "reminders", ["user_id"])
    op.create_index("ix_reminders_due_at", "reminders", ["due_at"])

    op.add_column(
        "users",
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default="UTC"),
    )
    op.add_column(
        "users",
        sa.Column(
            "digest_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "digest_frequency",
            sa.String(length=16),
            nullable=False,
            server_default="daily",
        ),
    )
    op.add_column(
        "users",
        sa.Column("digest_hour", sa.Integer(), nullable=False, server_default="9"),
    )
    op.add_column(
        "users",
        sa.Column("last_digest_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.add_column(
        "subscriptions",
        sa.Column("expiry_reminder_sent_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "expiry_reminder_sent_at")
    op.drop_column("users", "last_digest_at")
    op.drop_column("users", "digest_hour")
    op.drop_column("users", "digest_frequency")
    op.drop_column("users", "digest_enabled")
    op.drop_column("users", "timezone")
    op.drop_index("ix_reminders_due_at", table_name="reminders")
    op.drop_index("ix_reminders_user_id", table_name="reminders")
    op.drop_table("reminders")
