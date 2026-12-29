"""Per-user chat threads (multiple dialogs per user)."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Chat(Base):
    """One dialog thread owned by a user.

    Each chat has its own OpenClaw session key so the agent keeps a separate
    context per thread. The key is server-derived from the user id, chat id
    and a generation counter; user input never reaches it.
    """

    __tablename__ = "chats"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id"), index=True, nullable=False
    )
    title: Mapped[str] = mapped_column(
        String(200), nullable=False, default="Новый чат"
    )
    session_key: Mapped[str | None] = mapped_column(String(160))
    session_gen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    def __repr__(self) -> str:
        return f"<Chat id={self.id} user={self.user_id} title={self.title!r}>"
