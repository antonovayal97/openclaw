"""Telegram bot entrypoint (aiogram 3, long polling).

The bot is notification-only: interactive features live in the Telegram
Mini App served at ``/app/``.
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from app.bot.context import build_services
from app.bot.handlers import miniapp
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

    dp.include_router(miniapp.router)

    from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo
    from app.utils.webapp import webapp_url

    url = webapp_url(settings)
    if url:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Открыть приложение",
                    web_app=WebAppInfo(url=url),
                )
            )
            await bot.set_my_commands([
                BotCommand(command="start", description="Открыть приложение"),
                BotCommand(command="help", description="Помощь"),
            ])
        except Exception:
            logger.warning("Failed to configure bot menu button", exc_info=True)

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
