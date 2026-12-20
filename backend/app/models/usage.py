"""Usage tracking models.

Billing unit is the REQUEST, counted server-side (see docs/ARCHITECTURE.md
section 1.6). Token figures are best-effort: the OpenClaw HTTP API does not
expose per-session token usage in non-streaming responses.
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UsageRecord(Base):
    """One row per AI request. The authoritative billing counter."""

    __tablename__ = "usage_records"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id"), index=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False, default=utcnow
    )

    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ok"
    )  # ok | error | limited

    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model: Mapped[str | None] = mapped_column(String(64))
    latency_ms: Mapped[int | None] = mapped_column(Integer)

    user: Mapped["User"] = relationship(back_populates="usage_records")  # noqa: F821

    def __repr__(self) -> str:
        return f"<UsageRecord user={self.user_id} status={self.status}>"


class UsageDaily(Base):
    """Pre-aggregated daily totals for fast limit checks and reporting."""

    __tablename__ = "usage_daily"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id"), index=True, nullable=False
    )
    day: Mapped[date] = mapped_column(Date, nullable=False)

    requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint("user_id", "day", name="uq_usage_daily_user_day"),
    )

    def __repr__(self) -> str:
        return f"<UsageDaily user={self.user_id} day={self.day} requests={self.requests}>"


from app.models.user import User  # noqa: E402,F401