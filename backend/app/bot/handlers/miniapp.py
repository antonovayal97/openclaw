"""/start, /help and catch-all: the bot is notification-only."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from app.bot.common import get_or_create_user
from app.bot.context import BotServices
from app.utils.webapp import open_app_keyboard

router = Router()

WELCOME_TEXT = (
    "👋 Добро пожаловать в ClawSaaS!\n\n"
    "AI-ассистент, задачи, напоминания, подписка и настройки — в приложении. "
    "Здесь бот присылает только уведомления."
)

REDIRECT_TEXT = (
    "🤖 Общение с AI-ассистентом, задачи и напоминания доступны в приложении."
)


@router.message(CommandStart())
async def cmd_start(message: Message, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_or_create_user(
            db,
            services,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            language_code=message.from_user.language_code,
        )
        if user.is_blocked:
            await message.answer(
                "⛔ Ваш доступ заблокирован. Обратитесь в поддержку."
            )
            return
    await message.answer(
        WELCOME_TEXT,
        reply_markup=open_app_keyboard(services.settings),
    )


@router.message(Command("help"))
async def cmd_help(message: Message, services: BotServices) -> None:
    await message.answer(
        WELCOME_TEXT,
        reply_markup=open_app_keyboard(services.settings),
    )


@router.message()
async def fallback(message: Message, services: BotServices) -> None:
    await message.answer(
        REDIRECT_TEXT,
        reply_markup=open_app_keyboard(services.settings),
    )
