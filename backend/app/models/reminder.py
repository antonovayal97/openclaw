"""User reminders delivered by the bot scheduler."""

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ReminderStatus(str, enum.Enum):
    PENDING = "pending"
    SENT = "sent"
    CANCELLED = "cancelled"
    FAILED = "failed"


class Reminder(Base):
    """A reminder created by a user and delivered at ``due_at``.

    ``due_at`` is always stored in UTC. The user's timezone is applied only
    when parsing input, formatting output, and advancing a repeating
    reminder. ``recurrence`` is ``NULL`` for one-off reminders; see
    :mod:`app.utils.recurrence` for the canonical rule values.
    """

    __tablename__ = "reminders"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id"), index=True, nullable=False
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    due_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ReminderStatus.PENDING.value
    )
    recurrence: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Original first occurrence of a repeating reminder. Monthly/yearly rules
    # anchor on it so the day of month/year does not drift after clamping
    # (Jan 31 -> Feb 28 -> Mar 31, not Mar 28).
    anchor_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["User"] = relationship(lazy="joined")  # noqa: F821

    def __repr__(self) -> str:
        return f"<Reminder id={self.id} user={self.user_id} status={self.status}>"


from app.models.user import User  # noqa: E402,F401
