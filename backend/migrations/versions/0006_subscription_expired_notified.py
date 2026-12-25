"""Track post-expiry subscription notifications.

Revision ID: 0006_subscription_expired_notified
Revises: 0005_reminders_digests
Create Date: 2026-12-25
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_subscription_expired_notified"
down_revision: Union[str, None] = "0005_reminders_digests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("expired_notified_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "expired_notified_at")
