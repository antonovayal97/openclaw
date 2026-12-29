"""User and admin ORM models."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    """A paying customer, identified by their Telegram ID.

    The legacy OpenClaw session key is derived ONLY from the internal user
    id and a server-side generation counter; each chat thread has its own
    server-derived key (see app/services/openclaw_service.py). User-controlled
    input never reaches any session key.
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    telegram_id: Mapped[int] = mapped_column(
        BigInteger, unique=True, index=True, nullable=False
    )
    username: Mapped[str | None] = mapped_column(String(64))
    language_code: Mapped[str] = mapped_column(String(8), nullable=False, default="en")
    personal_instructions: Mapped[str | None] = mapped_column(Text)

    # Reminder/digest preferences. Timezone is an IANA name (e.g. Europe/Moscow).
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    digest_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    digest_frequency: Mapped[str] = mapped_column(
        String(16), nullable=False, default="daily"
    )
    digest_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=9)
    last_digest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # OpenClaw session routing (server-derived only)
    ai_session_key: Mapped[str | None] = mapped_column(String(160))
    ai_session_gen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    is_blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    subscriptions: Mapped[list["Subscription"]] = relationship(  # noqa: F821
        back_populates="user", lazy="selectin"
    )
    usage_records: Mapped[list["UsageRecord"]] = relationship(  # noqa: F821
        back_populates="user", lazy="noload"
    )

    def __repr__(self) -> str:
        return f"<User id={self.id} telegram_id={self.telegram_id}>"


class AdminUser(Base):
    """Administrator account for the admin panel."""

    __tablename__ = "admin_users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="admin")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<AdminUser id={self.id} username={self.username} role={self.role}>"


# Imported late to avoid circular imports at module definition time.
from app.models.subscription import Subscription  # noqa: E402,F401
from app.models.usage import UsageRecord  # noqa: E402,F401