"""Persist chat attachments (images, files, video) in message history.

Revision ID: 0009_message_media
Revises: 0008_reminder_recurrence
Create Date: 2026-12-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_message_media"
down_revision: Union[str, None] = "0008_reminder_recurrence"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("images", sa.JSON(), nullable=True))
    op.add_column("messages", sa.Column("files", sa.JSON(), nullable=True))
    op.add_column("messages", sa.Column("video", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "video")
    op.drop_column("messages", "files")
    op.drop_column("messages", "images")
