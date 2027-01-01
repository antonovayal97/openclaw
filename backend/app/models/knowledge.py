"""Personal knowledge base: notes, uploaded documents and searchable chunks.

Every row is isolated by ``user_id``. Items hold the full extracted text (or
note body); chunks are derived slices used for search and RAG context.
"""

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class KnowledgeKind(str, enum.Enum):
    NOTE = "note"
    DOCUMENT = "document"


class KnowledgeCategory(Base):
    """A user-defined category for knowledge base items."""

    __tablename__ = "knowledge_categories"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    def __repr__(self) -> str:
        return (
            f"<KnowledgeCategory id={self.id} user={self.user_id} "
            f"name={self.name!r}>"
        )


class KnowledgeItem(Base):
    """A note or an uploaded document in a user's personal knowledge base."""

    __tablename__ = "knowledge_items"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id"), index=True, nullable=False
    )
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=KnowledgeKind.NOTE.value
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("knowledge_categories.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    filename: Mapped[str | None] = mapped_column(String(255))
    mime_type: Mapped[str | None] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    category: Mapped["KnowledgeCategory | None"] = relationship(lazy="joined")
    chunks: Mapped[list["KnowledgeChunk"]] = relationship(
        back_populates="item", cascade="all, delete-orphan", lazy="noload"
    )

    def __repr__(self) -> str:
        return (
            f"<KnowledgeItem id={self.id} user={self.user_id} "
            f"kind={self.kind} category_id={self.category_id}>"
        )


class KnowledgeChunk(Base):
    """A searchable slice of a knowledge item."""

    __tablename__ = "knowledge_chunks"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("knowledge_items.id"), index=True, nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id"), index=True, nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content: Mapped[str] = mapped_column(Text, nullable=False)

    item: Mapped["KnowledgeItem"] = relationship(
        back_populates="chunks", lazy="noload"
    )

    def __repr__(self) -> str:
        return (
            f"<KnowledgeChunk id={self.id} item={self.item_id} "
            f"index={self.chunk_index}>"
        )


from app.models.user import User  # noqa: E402,F401
