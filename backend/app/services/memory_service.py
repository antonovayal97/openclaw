"""Personal memory service: chat threads, dialog history, language, instructions.

Every row is isolated by user_id. There is no shared memory file between
users. Account deletion removes all personal data; payment records are kept
for accounting/legal obligations only (documented GDPR decision).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chat import Chat
from app.models.knowledge import KnowledgeCategory, KnowledgeChunk, KnowledgeItem
from app.models.message import Message
from app.models.reminder import Reminder
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.task import Task
from app.models.usage import UsageDaily, UsageRecord
from app.models.user import User
from app.services.media_service import MediaService

DEFAULT_CHAT_TITLE = "Новый чат"
# Titles that are replaced automatically by the first user message.
_AUTO_TITLES = {"", DEFAULT_CHAT_TITLE, "Основной чат"}


def _as_uuid(value) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _auto_title(content: str) -> str | None:
    text = (content or "").strip()
    if not text:
        return None
    first_line = text.splitlines()[0].strip()
    if not first_line:
        return None
    return first_line[:60]


class MemoryService:
    def __init__(self, media: MediaService | None = None) -> None:
        self._media = media

    # ------------------------------------------------------------------
    # Chat threads
    # ------------------------------------------------------------------

    async def create_chat(
        self, db: AsyncSession, user_id, title: str | None = None
    ) -> Chat:
        clean_title = (title or "").strip()[:200] or DEFAULT_CHAT_TITLE
        chat = Chat(user_id=user_id, title=clean_title)
        db.add(chat)
        await db.commit()
        return chat

    async def ensure_default_chat(self, db: AsyncSession, user_id) -> Chat:
        """Return the user's oldest chat, creating one if none exists."""
        chat = (
            await db.execute(
                select(Chat)
                .where(Chat.user_id == user_id)
                .order_by(Chat.created_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if chat is not None:
            return chat
        return await self.create_chat(db, user_id)

    async def list_chats(self, db: AsyncSession, user_id) -> list[Chat]:
        rows = (
            await db.execute(
                select(Chat)
                .where(Chat.user_id == user_id)
                .order_by(Chat.updated_at.desc(), Chat.created_at.desc())
            )
        ).scalars().all()
        return list(rows)

    async def get_chat(self, db: AsyncSession, user_id, chat_id) -> Chat | None:
        parsed = _as_uuid(chat_id)
        if parsed is None:
            return None
        return (
            await db.execute(
                select(Chat).where(Chat.id == parsed, Chat.user_id == user_id)
            )
        ).scalar_one_or_none()

    async def rename_chat(
        self, db: AsyncSession, user_id, chat_id, title: str
    ) -> Chat | None:
        chat = await self.get_chat(db, user_id, chat_id)
        if chat is None:
            return None
        clean_title = (title or "").strip()[:200]
        if not clean_title:
            return None
        chat.title = clean_title
        await db.commit()
        return chat

    async def delete_chat(self, db: AsyncSession, user_id, chat_id) -> int:
        chat = await self.get_chat(db, user_id, chat_id)
        if chat is None:
            return 0
        messages = await self._chat_messages(db, chat.id)
        media_urls = self._collect_media_urls(messages)
        result = await db.execute(delete(Message).where(Message.chat_id == chat.id))
        await db.delete(chat)
        await db.commit()
        await self._delete_unreferenced_media(db, user_id, media_urls)
        return result.rowcount or 0

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------

    async def save_message(
        self,
        db: AsyncSession,
        user_id,
        role: str,
        content: str,
        *,
        chat_id=None,
        images: list | None = None,
        files: list | None = None,
        video: str | None = None,
    ) -> Message:
        if chat_id is None:
            chat = await self.ensure_default_chat(db, user_id)
        else:
            chat = await self.get_chat(db, user_id, chat_id)
            if chat is None:
                raise ValueError("Chat not found")
        stored_images = list(images) if images else None
        stored_files = list(files) if files else None
        stored_video = video
        if self._media is not None:
            stored_images = await self._media.save_images(user_id, images)
            stored_files = await self._media.save_files(user_id, files)
            stored_video = await self._media.save_video(user_id, video)
        message = Message(
            user_id=user_id,
            chat_id=chat.id,
            role=role,
            content=content[:60000],
            images=stored_images,
            files=stored_files,
            video=stored_video,
        )
        now = datetime.now(timezone.utc)
        chat.updated_at = now
        if role == "user" and (chat.title or "") in _AUTO_TITLES:
            title = _auto_title(content)
            if title:
                chat.title = title
        db.add(message)
        await db.commit()
        return message

    async def get_history(
        self,
        db: AsyncSession,
        user_id,
        limit: int = 50,
        chat_id=None,
    ) -> list[Message]:
        if chat_id is None:
            chat = await self.ensure_default_chat(db, user_id)
        else:
            chat = await self.get_chat(db, user_id, chat_id)
            if chat is None:
                return []
        rows = (
            await db.execute(
                select(Message)
                .where(Message.user_id == user_id, Message.chat_id == chat.id)
                .order_by(Message.created_at.desc())
                .limit(limit)
            )
        ).scalars().all()
        return list(reversed(rows))

    async def clear_history(
        self, db: AsyncSession, user_id, chat_id=None
    ) -> int:
        if chat_id is None:
            result = await db.execute(
                delete(Message).where(Message.user_id == user_id)
            )
            await db.execute(delete(Chat).where(Chat.user_id == user_id))
            await db.commit()
            if self._media is not None:
                await self._media.delete_user_media(user_id)
            return result.rowcount or 0

        chat = await self.get_chat(db, user_id, chat_id)
        if chat is None:
            return 0
        messages = await self._chat_messages(db, chat.id)
        media_urls = self._collect_media_urls(messages)
        result = await db.execute(delete(Message).where(Message.chat_id == chat.id))
        chat.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await self._delete_unreferenced_media(db, user_id, media_urls)
        return result.rowcount or 0

    # ------------------------------------------------------------------
    # Settings / GDPR
    # ------------------------------------------------------------------

    async def set_language(self, db: AsyncSession, user: User, code: str) -> None:
        user.language_code = code[:8]
        await db.commit()

    async def set_instructions(self, db: AsyncSession, user: User, text: str) -> None:
        user.personal_instructions = text[:4000]
        await db.commit()

    async def delete_all_data(self, db: AsyncSession, user: User) -> dict:
        """GDPR right to erasure.

        Removes dialog history, chat threads, usage records and the OpenClaw
        session binding; cancels active subscriptions. Payment records are
        retained for accounting obligations. Returns deletion counts.
        """
        messages_deleted = (
            await db.execute(delete(Message).where(Message.user_id == user.id))
        ).rowcount or 0
        chats_deleted = (
            await db.execute(delete(Chat).where(Chat.user_id == user.id))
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
        knowledge_categories_deleted = (
            await db.execute(
                delete(KnowledgeCategory).where(KnowledgeCategory.user_id == user.id)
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
            "chats_deleted": chats_deleted,
            "usage_records_deleted": usage_deleted,
            "usage_daily_deleted": daily_deleted,
            "reminders_deleted": reminders_deleted,
            "tasks_deleted": tasks_deleted,
            "knowledge_items_deleted": knowledge_items_deleted,
            "knowledge_chunks_deleted": knowledge_chunks_deleted,
            "knowledge_categories_deleted": knowledge_categories_deleted,
            "session_unbound": True,
            "subscriptions_cancelled": True,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _chat_messages(self, db: AsyncSession, chat_id) -> list[Message]:
        rows = (
            await db.execute(
                select(Message).where(Message.chat_id == chat_id)
            )
        ).scalars().all()
        return list(rows)

    @staticmethod
    def _collect_media_urls(messages: list[Message]) -> set[str]:
        urls: set[str] = set()
        for message in messages:
            for image in message.images or []:
                if isinstance(image, str):
                    urls.add(image)
            for item in message.files or []:
                if isinstance(item, dict):
                    data_url = item.get("data_url")
                    if isinstance(data_url, str):
                        urls.add(data_url)
            if isinstance(message.video, str):
                urls.add(message.video)
        return urls

    async def _delete_unreferenced_media(
        self, db: AsyncSession, user_id, candidate_urls: set[str]
    ) -> None:
        if self._media is None or not candidate_urls:
            return
        remaining = (
            await db.execute(
                select(Message).where(Message.user_id == user_id)
            )
        ).scalars().all()
        still_used = self._collect_media_urls(list(remaining))
        to_delete = candidate_urls - still_used
        if to_delete:
            await self._media.delete_urls(user_id, to_delete)
