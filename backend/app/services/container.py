"""Core service container shared by the FastAPI app and Mini App API."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.config import Settings
from app.services.assistant_service import AssistantService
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
class CoreServices:
    settings: Settings
    openclaw: OpenClawService
    stt: SttService
    ocr: OcrService
    video: VideoService
    documents: DocumentService
    knowledge: KnowledgeService
    usage: UsageService
    media: MediaService
    memory: MemoryService
    subscriptions: SubscriptionService
    reminders: ReminderService
    digests: DigestService
    tasks: TaskService
    assistant: AssistantService

    async def aclose(self) -> None:
        for service in (self.openclaw, self.stt, self.ocr, self.video):
            aclose = getattr(service, "aclose", None)
            if aclose is not None:
                await aclose()


def build_core_services(
    settings: Settings,
    *,
    redis=None,
    openclaw: OpenClawService | None = None,
) -> CoreServices:
    provider = get_payment_provider(settings)
    ocr = OcrService(settings)
    media = MediaService(settings)
    documents = DocumentService(settings, ocr)
    services = CoreServices(
        settings=settings,
        openclaw=openclaw or OpenClawService(settings),
        stt=SttService(settings),
        ocr=ocr,
        video=VideoService(settings),
        documents=documents,
        knowledge=KnowledgeService(settings, documents, ocr),
        usage=UsageService(settings, redis=redis),
        media=media,
        memory=MemoryService(media),
        subscriptions=SubscriptionService(settings, provider),
        reminders=ReminderService(),
        digests=DigestService(settings),
        tasks=TaskService(),
        assistant=None,  # type: ignore[arg-type]
    )
    services.assistant = AssistantService(services)
    return services
