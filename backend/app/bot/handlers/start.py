"""/start, /help and the main menu."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

from app.bot.common import get_or_create_user, send_plans, usage_text
from app.bot.context import BotServices
from app.utils.timeparse import format_local_date

router = Router()

MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🤖 Мой AI-ассистент")],
        [KeyboardButton(text="📋 Задачи")],
        [KeyboardButton(text="💳 Подписка")],
        [KeyboardButton(text="📊 Использование")],
        [KeyboardButton(text="⏰ Напоминания")],
        [KeyboardButton(text="⚙️ Настройки")],
        [KeyboardButton(text="🆘 Поддержка")],
    ],
    resize_keyboard=True,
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
                "⛔ Ваш доступ заблокирован. Обратитесь в поддержку: /support"
            )
            return

        subscription = await services.subscriptions.get_active_subscription(db, user)
        if subscription is not None and subscription.plan is not None:
            await message.answer(
                f"👋 С возвращением! Подписка <b>{subscription.plan.name}</b> "
                f"активна до "
                f"{format_local_date(subscription.expires_at, user.timezone)}.\n\n"
                "Отправьте сообщение — и общайтесь с вашим персональным AI-ассистентом.",
                reply_markup=MAIN_MENU,
            )
        else:
            await message.answer(
                "👋 Добро пожаловать в <b>ClawSaaS</b>!\n\n"
                "Ваш персональный AI-ассистент в Telegram. Для общения нужна "
                "активная подписка — выберите тариф:",
                reply_markup=MAIN_MENU,
            )
            await send_plans(message, services, db)


@router.message(Command("help"))
async def cmd_help(message: Message, services: BotServices) -> None:
    await message.answer(
        "ℹ️ <b>Команды</b>\n\n"
        "/start — главное меню\n"
        "/plan — тарифы\n"
        "/subscribe — оформить подписку\n"
        "/usage — использование\n"
        "/account — мой аккаунт\n"
        "/settings — настройки AI\n"
        "/video — сгенерировать видео (можно с фото)\n"
        "/remind — создать напоминание\n"
        "/reminders — мои напоминания\n"
        "/task — создать задачу\n"
        "/tasks — мои задачи\n"
        "/today — план на сегодня\n"
        "/week — план на неделю\n"
        "/goals — мои цели\n"
        "/digest — дайджест использования\n"
        "/timezone — часовой пояс\n"
        "/support — поддержка\n\n"
        "Просто отправьте сообщение, чтобы пообщаться с AI. "
        "Поддерживаются текст, изображения и голосовые сообщения.",
        reply_markup=MAIN_MENU,
    )


@router.message(F.text == "💳 Подписка")
async def menu_subscription(message: Message, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        await send_plans(message, services, db)


@router.message(F.text == "📊 Использование")
async def menu_usage(message: Message, services: BotServices) -> None:
    from app.bot.common import get_user_by_telegram

    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        subscription = await services.subscriptions.get_active_subscription(db, user)
        plan = subscription.plan if subscription else None
        summary = await services.usage.summary(db, user, plan)
        await message.answer(usage_text(summary))


@router.message(F.text == "⚙️ Настройки")
async def menu_settings(message: Message, services: BotServices) -> None:
    from app.bot.handlers.account import settings_keyboard

    await message.answer("⚙️ <b>Настройки</b>", reply_markup=settings_keyboard())


@router.message(F.text == "🆘 Поддержка")
async def menu_support(message: Message, services: BotServices) -> None:
    await message.answer(
        f"🆘 <b>Поддержка</b>\n\n"
        f"Опишите проблему — мы поможем.\n"
        f"Email: {services.settings.admin_email}"
    )


@router.message(F.text == "🤖 Мой AI-ассистент")
async def menu_ai(message: Message, services: BotServices) -> None:
    await message.answer(
        "🤖 Просто отправьте сообщение — и ваш персональный AI-ассистент ответит.\n"
        "Можно отправлять текст, изображения и голосовые сообщения."
    )