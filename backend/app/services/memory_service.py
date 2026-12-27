"""Personal memory service: dialog history, language, instructions, GDPR erasure.

Every row is isolated by user_id. There is no shared memory file between
users. Account deletion removes all personal data; payment records are kept
for accounting/legal obligations only (documented GDPR decision).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.message import Message
from app.models.reminder import Reminder
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.task import Task
from app.models.usage import UsageDaily, UsageRecord
from app.models.user import User


class MemoryService:
    async def save_message(
        self, db: AsyncSession, user_id, role: str, content: str
    ) -> Message:
        message = Message(user_id=user_id, role=role, content=content[:60000])
        db.add(message)
        await db.commit()
        return message

    async def get_history(
        self, db: AsyncSession, user_id, limit: int = 50
    ) -> list[Message]:
        rows = (
            await db.execute(
                select(Message)
                .where(Message.user_id == user_id)
                .order_by(Message.created_at.desc())
                .limit(limit)
            )
        ).scalars().all()
        return list(reversed(rows))

    async def clear_history(self, db: AsyncSession, user_id) -> int:
        result = await db.execute(delete(Message).where(Message.user_id == user_id))
        await db.commit()
        return result.rowcount or 0

    async def set_language(self, db: AsyncSession, user: User, code: str) -> None:
        user.language_code = code[:8]
        await db.commit()

    async def set_instructions(self, db: AsyncSession, user: User, text: str) -> None:
        user.personal_instructions = text[:4000]
        await db.commit()

    async def delete_all_data(self, db: AsyncSession, user: User) -> dict:
        """GDPR right to erasure.

        Removes dialog history, usage records and the OpenClaw session
        binding; cancels active subscriptions. Payment records are retained
        for accounting obligations. Returns deletion counts.
        """
        messages_deleted = (
            await db.execute(delete(Message).where(Message.user_id == user.id))
        ).rowcount or 0
        usage_deleted = (
            await db.execute(delete(UsageRecord).where(UsageRecord.user_id == user.id))
        ).rowcount or 0
        daily_deleted = (
            await db.execute(delete(UsageDaily).where(UsageDaily.user_id == user.id))
        ).rowcount or 0
        reminders_deleted = (
            await db.execute(delete(Reminder).where(Reminder.user_id == user.id))
        ).rowcount or 0
        tasks_deleted = (
            await db.execute(delete(Task).where(Task.user_id == user.id))
        ).rowcount or 0

        await db.execute(
            update(Subscription)
            .where(
                Subscription.user_id == user.id,
                Subscription.status == SubscriptionStatus.ACTIVE.value,
            )
            .values(
                status=SubscriptionStatus.CANCELLED.value,
                cancelled_at=datetime.now(timezone.utc),
            )
        )

        user.ai_session_key = None
        user.ai_session_gen += 1
        user.personal_instructions = None
        user.username = None
        user.timezone = "UTC"
        user.digest_enabled = False
        user.digest_frequency = "daily"
        user.digest_hour = 9
        user.last_digest_at = None

        await db.commit()
        return {
            "messages_deleted": messages_deleted,
            "usage_records_deleted": usage_deleted,
            "usage_daily_deleted": daily_deleted,
            "reminders_deleted": reminders_deleted,
            "tasks_deleted": tasks_deleted,
            "session_unbound": True,
            "subscriptions_cancelled": True,
        }