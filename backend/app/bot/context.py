"""Bot service container: builds and wires all services for the bot."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.database import async_session_factory
from app.services.digest_service import DigestService
from app.services.document_service import DocumentService
from app.services.knowledge_service import KnowledgeService
from app.services.media_service import MediaService
from app.services.memory_service import MemoryService
from app.services.ocr_service import OcrService
from app.services.openclaw_service import OpenClawService
from app.services.payment_provider import get_payment_provider
from app.services.reminder_service import ReminderService
from app.services.stt_service import SttService
from app.services.subscription_service import SubscriptionService
from app.services.task_service import TaskService
from app.services.usage_service import UsageService
from app.services.video_service import VideoService

logger = logging.getLogger(__name__)


@dataclass
class BotServices:
    settings: Settings
    bot: Bot
    db_session_factory: async_sessionmaker[AsyncSession]
    openclaw: OpenClawService
    stt: SttService
    ocr: OcrService
    video: VideoService
    documents: DocumentService
    knowledge: KnowledgeService
    usage: UsageService
    memory: MemoryService
    subscriptions: SubscriptionService
    reminders: ReminderService
    digests: DigestService
    tasks: TaskService


async def build_services(settings: Settings | None = None) -> BotServices:
    settings = settings or get_settings()

    redis = None
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(settings.redis_url, decode_responses=True)
        await client.ping()
        redis = client
        logger.info("Redis connected for rate limiting")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Redis unavailable (%s); falling back to in-memory rate limiting",
            exc.__class__.__name__,
        )

    provider = get_payment_provider(settings)
    ocr = OcrService(settings)
    media = MediaService(settings)
    documents = DocumentService(settings, ocr)

    return BotServices(
        settings=settings,
        bot=None,  # set by main() after Bot construction
        db_session_factory=async_session_factory,
        openclaw=OpenClawService(settings),
        stt=SttService(settings),
        ocr=ocr,
        video=VideoService(settings),
        documents=documents,
        knowledge=KnowledgeService(settings, documents, ocr),
        usage=UsageService(settings, redis=redis),
        memory=MemoryService(media),
        subscriptions=SubscriptionService(settings, provider),
        reminders=ReminderService(),
        digests=DigestService(settings),
        tasks=TaskService(),
    )