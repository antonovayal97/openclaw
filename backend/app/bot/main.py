"""Telegram bot entrypoint (aiogram 3, long polling).

Run as a separate service: ``python -m app.bot.main``.
Router order matters: specific menu/command handlers first, the catch-all
chat handler last.
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from app.bot.context import build_services
from app.bot.handlers import account, billing, chat, reminders, start, tasks, video
from app.config import get_settings
from app.middleware.services import ServicesMiddleware
from app.services.scheduler_service import SchedulerService

logger = logging.getLogger(__name__)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    settings = get_settings()
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

    services = await build_services(settings)

    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    services.bot = bot

    dp = Dispatcher(storage=MemoryStorage())
    dp.update.middleware(ServicesMiddleware(services))

    dp.include_router(start.router)
    dp.include_router(billing.router)
    dp.include_router(account.router)
    dp.include_router(reminders.router)
    dp.include_router(tasks.router)
    dp.include_router(video.router)
    dp.include_router(chat.router)  # catch-all last

    scheduler = SchedulerService(
        bot=bot,
        db_session_factory=services.db_session_factory,
        settings=settings,
        reminders=services.reminders,
        digests=services.digests,
        usage=services.usage,
        subscriptions=services.subscriptions,
        tasks=services.tasks,
    )
    health = await services.openclaw.health_check()
    logger.info("OpenClaw gateway health at startup: %s", health)

    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Starting Telegram bot polling")
    try:
        if settings.scheduler_enabled:
            await scheduler.start()
        await dp.start_polling(bot)
    finally:
        await scheduler.stop()
        await services.openclaw.aclose()
        await services.stt.aclose()
        await services.ocr.aclose()
        await services.video.aclose()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())