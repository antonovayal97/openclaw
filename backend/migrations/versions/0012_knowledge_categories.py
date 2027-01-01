"""Replace fixed knowledge categories with user-defined categories.

Existing items keep their category: for every distinct (user, category) pair a
personal category is created and linked to the items. New users start with an
empty category list and create their own categories in the Mini App.

Revision ID: 0012_knowledge_categories
Revises: 0011_chats
Create Date: 2027-01-01
"""
import uuid
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0012_knowledge_categories"
down_revision: Union[str, None] = "0011_chats"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LEGACY_CATEGORY_NAMES = {
    "work": "Работа",
    "business": "Бизнес",
    "learning": "Обучение",
    "personal": "Личное",
}


def upgrade() -> None:
    op.create_table(
        "knowledge_categories",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_knowledge_categories_user_id", "knowledge_categories", ["user_id"]
    )

    op.add_column(
        "knowledge_items", sa.Column("category_id", sa.Uuid(), nullable=True)
    )

    bind = op.get_bind()
    categories = sa.table(
        "knowledge_categories",
        sa.column("id", sa.Uuid()),
        sa.column("user_id", sa.Uuid()),
        sa.column("name", sa.String()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    items = sa.table(
        "knowledge_items",
        sa.column("user_id", sa.Uuid()),
        sa.column("category", sa.String()),
        sa.column("category_id", sa.Uuid()),
    )

    rows = bind.execute(
        sa.select(items.c.user_id, items.c.category).distinct()
    ).all()
    now = datetime.now(timezone.utc)
    for user_id, legacy in rows:
        name = LEGACY_CATEGORY_NAMES.get(legacy or "", legacy or "Личное")
        category_id = uuid.uuid4()
        bind.execute(
            categories.insert().values(
                id=category_id,
                user_id=user_id,
                name=name,
                created_at=now,
                updated_at=now,
            )
        )
        bind.execute(
            items.update()
            .where(
                items.c.user_id == user_id,
                items.c.category == legacy,
            )
            .values(category_id=category_id)
        )

    with op.batch_alter_table("knowledge_items") as batch_op:
        batch_op.create_foreign_key(
            "fk_knowledge_items_category_id",
            "knowledge_categories",
            ["category_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_knowledge_items_category_id", ["category_id"])
        batch_op.drop_index("ix_knowledge_items_category")
        batch_op.drop_column("category")


def downgrade() -> None:
    op.add_column(
        "knowledge_items",
        sa.Column(
            "category",
            sa.String(length=16),
            nullable=False,
            server_default="personal",
        ),
    )
    op.create_index("ix_knowledge_items_category", "knowledge_items", ["category"])

    bind = op.get_bind()
    items = sa.table(
        "knowledge_items",
        sa.column("category", sa.String()),
        sa.column("category_id", sa.Uuid()),
    )
    categories = sa.table(
        "knowledge_categories",
        sa.column("id", sa.Uuid()),
        sa.column("name", sa.String()),
    )
    reverse_names = {name: value for value, name in LEGACY_CATEGORY_NAMES.items()}
    rows = bind.execute(
        sa.select(items.c.category_id, categories.c.name).select_from(
            items.join(categories, categories.c.id == items.c.category_id)
        )
    ).all()
    for category_id, name in rows:
        legacy = reverse_names.get(name, "personal")
        bind.execute(
            items.update()
            .where(items.c.category_id == category_id)
            .values(category=legacy)
        )

    with op.batch_alter_table("knowledge_items") as batch_op:
        batch_op.drop_index("ix_knowledge_items_category_id")
        batch_op.drop_constraint(
            "fk_knowledge_items_category_id", type_="foreignkey"
        )
        batch_op.drop_column("category_id")
    op.drop_index(
        "ix_knowledge_categories_user_id", table_name="knowledge_categories"
    )
    op.drop_table("knowledge_categories")
