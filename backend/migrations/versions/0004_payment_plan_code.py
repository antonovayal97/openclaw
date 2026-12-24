"""Bind payments to the plan they were created for (plan_code).

Revision ID: 0004_payment_plan_code
Revises: 0003_system_settings
Create Date: 2026-12-24
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_payment_plan_code"
down_revision: Union[str, None] = "0003_system_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "payments",
        sa.Column("plan_code", sa.String(length=16), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("payments", "plan_code")
