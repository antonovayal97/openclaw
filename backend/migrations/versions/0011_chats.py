"""Add per-user chat threads and bind messages to a chat.

Existing messages are moved into one default chat per user. The user's
current OpenClaw session key is copied to that chat so the agent context
survives the upgrade.

Revision ID: 0011_chats
Revises: 0010_knowledge_base
Create Date: 2026-12-29
"""
import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_chats"
down_revision: Union[str, None] = "0010_knowledge_base"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "chats",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "title",
            sa.String(length=200),
            nullable=False,
            server_default="Новый чат",
        ),
        sa.Column("session_key", sa.String(length=160), nullable=True),
        sa.Column(
            "session_gen", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_chats_user_id", "chats", ["user_id"])

    op.add_column("messages", sa.Column("chat_id", sa.Uuid(), nullable=True))

    bind = op.get_bind()
    messages = sa.table(
        "messages",
        sa.column("id", sa.Uuid()),
        sa.column("user_id", sa.Uuid()),
        sa.column("chat_id", sa.Uuid()),
        sa.column("role", sa.String()),
        sa.column("content", sa.Text()),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    users = sa.table(
        "users",
        sa.column("id", sa.Uuid()),
        sa.column("ai_session_key", sa.String()),
        sa.column("ai_session_gen", sa.Integer()),
    )
    chats = sa.table(
        "chats",
        sa.column("id", sa.Uuid()),
        sa.column("user_id", sa.Uuid()),
        sa.column("title", sa.String()),
        sa.column("session_key", sa.String()),
        sa.column("session_gen", sa.Integer()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )

    rows = bind.execute(
        sa.select(
            messages.c.user_id,
            sa.func.min(messages.c.created_at).label("first_at"),
            sa.func.max(messages.c.created_at).label("last_at"),
            users.c.ai_session_key,
            users.c.ai_session_gen,
        )
        .select_from(
            messages.join(users, users.c.id == messages.c.user_id)
        )
        .group_by(
            messages.c.user_id,
            users.c.ai_session_key,
            users.c.ai_session_gen,
        )
    ).all()

    for row in rows:
        first_user_message = bind.execute(
            sa.select(messages.c.content)
            .where(
                messages.c.user_id == row.user_id,
                messages.c.role == "user",
            )
            .order_by(messages.c.created_at.asc())
            .limit(1)
        ).scalar()
        title = "Основной чат"
        if first_user_message:
            candidate = first_user_message.strip().splitlines()[0][:60].strip()
            if candidate:
                title = candidate
        chat_id = uuid.uuid4()
        bind.execute(
            chats.insert().values(
                id=chat_id,
                user_id=row.user_id,
                title=title,
                session_key=row.ai_session_key,
                session_gen=int(row.ai_session_gen or 0),
                created_at=row.first_at,
                updated_at=row.last_at,
            )
        )
        bind.execute(
            messages.update()
            .where(messages.c.user_id == row.user_id)
            .values(chat_id=chat_id)
        )

    with op.batch_alter_table("messages") as batch_op:
        batch_op.alter_column(
            "chat_id", existing_type=sa.Uuid(), nullable=False
        )
        batch_op.create_foreign_key(
            "fk_messages_chat_id", "chats", ["chat_id"], ["id"]
        )
        batch_op.create_index("ix_messages_chat_id", ["chat_id"])


def downgrade() -> None:
    with op.batch_alter_table("messages") as batch_op:
        batch_op.drop_index("ix_messages_chat_id")
        batch_op.drop_constraint("fk_messages_chat_id", type_="foreignkey")
        batch_op.drop_column("chat_id")
    op.drop_index("ix_chats_user_id", table_name="chats")
    op.drop_table("chats")
