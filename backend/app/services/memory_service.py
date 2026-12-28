"""Personal memory service: dialog history, language, instructions, GDPR erasure.

Every row is isolated by user_id. There is no shared memory file between
users. Account deletion removes all personal data; payment records are kept
for accounting/legal obligations only (documented GDPR decision).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KnowledgeChunk, KnowledgeItem
from app.models.message import Message
from app.models.reminder import Reminder
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.task import Task
from app.models.usage import UsageDaily, UsageRecord
from app.models.user import User
from app.services.media_service import MediaService


class MemoryService:
    def __init__(self, media: MediaService | None = None) -> None:
        self._media = media

    async def save_message(
        self,
        db: AsyncSession,
        user_id,
        role: str,
        content: str,
        *,
        images: list | None = None,
        files: list | None = None,
        video: str | None = None,
    ) -> Message:
        stored_images = list(images) if images else None
        stored_files = list(files) if files else None
        stored_video = video
        if self._media is not None:
            stored_images = await self._media.save_images(user_id, images)
            stored_files = await self._media.save_files(user_id, files)
            stored_video = await self._media.save_video(user_id, video)
        message = Message(
            user_id=user_id,
            role=role,
            content=content[:60000],
            images=stored_images,
            files=stored_files,
            video=stored_video,
        )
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
        if self._media is not None:
            await self._media.delete_user_media(user_id)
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
        knowledge_chunks_deleted = (
            await db.execute(
                delete(KnowledgeChunk).where(KnowledgeChunk.user_id == user.id)
            )
        ).rowcount or 0
        knowledge_items_deleted = (
            await db.execute(
                delete(KnowledgeItem).where(KnowledgeItem.user_id == user.id)
            )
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
        if self._media is not None:
            await self._media.delete_user_media(user.id)
        return {
            "messages_deleted": messages_deleted,
            "usage_records_deleted": usage_deleted,
            "usage_daily_deleted": daily_deleted,
            "reminders_deleted": reminders_deleted,
            "tasks_deleted": tasks_deleted,
            "knowledge_items_deleted": knowledge_items_deleted,
            "knowledge_chunks_deleted": knowledge_chunks_deleted,
            "session_unbound": True,
            "subscriptions_cancelled": True,
        }