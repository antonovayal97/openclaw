"""Reminder CRUD and due-reminder queries.

Reminders are always scoped to their owner: a user can only list or cancel
their own reminders. The scheduler reads pending reminders whose ``due_at``
has passed and marks them sent/failed.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reminder import Reminder, ReminderStatus
from app.models.user import User
from app.utils.recurrence import normalize_recurrence


class ReminderService:
    async def create(
        self,
        db: AsyncSession,
        user: User,
        text: str,
        due_at: datetime,
        recurrence: str | None = None,
    ) -> Reminder:
        rule = normalize_recurrence(recurrence) if recurrence else None
        reminder = Reminder(
            user_id=user.id,
            text=text[:2000],
            due_at=due_at,
            status=ReminderStatus.PENDING.value,
            recurrence=rule,
            anchor_at=due_at if rule else None,
        )
        db.add(reminder)
        await db.commit()
        await db.refresh(reminder)
        return reminder

    async def count_pending(self, db: AsyncSession, user: User) -> int:
        row = await db.execute(
            select(func.count(Reminder.id)).where(
                Reminder.user_id == user.id,
                Reminder.status == ReminderStatus.PENDING.value,
            )
        )
        return int(row.scalar() or 0)

    async def list_pending(
        self, db: AsyncSession, user: User, limit: int = 20
    ) -> list[Reminder]:
        rows = (
            await db.execute(
                select(Reminder)
                .where(
                    Reminder.user_id == user.id,
                    Reminder.status == ReminderStatus.PENDING.value,
                )
                .order_by(Reminder.due_at)
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)

    async def cancel(
        self, db: AsyncSession, user: User, reminder_id: str
    ) -> Reminder | None:
        try:
            rid = uuid.UUID(reminder_id)
        except (ValueError, AttributeError):
            return None
        reminder = (
            await db.execute(
                select(Reminder).where(
                    Reminder.id == rid,
                    Reminder.user_id == user.id,
                    Reminder.status == ReminderStatus.PENDING.value,
                )
            )
        ).scalar_one_or_none()
        if reminder is None:
            return None
        reminder.status = ReminderStatus.CANCELLED.value
        await db.commit()
        return reminder

    async def due(
        self, db: AsyncSession, now: datetime, limit: int = 100
    ) -> list[Reminder]:
        rows = (
            await db.execute(
                select(Reminder)
                .where(
                    Reminder.status == ReminderStatus.PENDING.value,
                    Reminder.due_at <= now,
                )
                .order_by(Reminder.due_at)
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)

    async def mark_sent(
        self, db: AsyncSession, reminder: Reminder, now: datetime | None = None
    ) -> None:
        reminder.status = ReminderStatus.SENT.value
        reminder.sent_at = now or datetime.now(timezone.utc)
        await db.commit()

    async def reschedule(
        self,
        db: AsyncSession,
        reminder: Reminder,
        next_due_at: datetime,
        now: datetime | None = None,
    ) -> None:
        """Move a repeating reminder to its next occurrence.

        The status stays ``pending`` so the scheduler delivers it again;
        ``sent_at`` records the most recent delivery.
        """
        reminder.due_at = next_due_at
        reminder.sent_at = now or datetime.now(timezone.utc)
        await db.commit()

    async def mark_failed(self, db: AsyncSession, reminder: Reminder) -> None:
        reminder.status = ReminderStatus.FAILED.value
        await db.commit()

    async def cleanup(self, db: AsyncSession, older_than_days: int = 30) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        result = await db.execute(
            delete(Reminder).where(
                Reminder.status != ReminderStatus.PENDING.value,
                Reminder.created_at < cutoff,
            )
        )
        await db.commit()
        return result.rowcount or 0
