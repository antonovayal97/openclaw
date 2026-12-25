"""Account, settings, support, history clearing and GDPR account deletion."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.bot.common import get_user_by_telegram, usage_text
from app.bot.context import BotServices
from app.utils.timeparse import format_local_date

router = Router()


class InstructionsState(StatesGroup):
    waiting_text = State()


def settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🌐 Русский", callback_data="setlang:ru"),
                InlineKeyboardButton(text="🌐 English", callback_data="setlang:en"),
            ],
            [InlineKeyboardButton(text="⏰ Напоминания", callback_data="reminders_menu")],
            [InlineKeyboardButton(text="📬 Дайджест", callback_data="digest_menu")],
            [InlineKeyboardButton(text="🕒 Часовой пояс", callback_data="timezone_menu")],
            [InlineKeyboardButton(text="📝 Личные инструкции", callback_data="instructions")],
            [InlineKeyboardButton(text="🧹 Очистить историю", callback_data="clear_history_ask")],
            [InlineKeyboardButton(text="🗑 Удалить аккаунт", callback_data="delete_account_ask")],
        ]
    )


def confirm_keyboard(action: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, подтвердить", callback_data=action),
                InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
            ]
        ]
    )


@router.message(Command("account"))
async def cmd_account(message: Message, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        subscription = await services.subscriptions.get_active_subscription(db, user)
        plan = subscription.plan if subscription else None
        summary = await services.usage.summary(db, user, plan)

        sub_line = (
            f"{subscription.plan.name} до "
            f"{format_local_date(subscription.expires_at, user.timezone)}"
            if subscription and subscription.plan
            else "нет активной подписки"
        )
        await message.answer(
            "👤 <b>Аккаунт</b>\n\n"
            f"Telegram ID: <code>{user.telegram_id}</code>\n"
            f"Зарегистрирован: {format_local_date(user.created_at, user.timezone)}\n"
            f"Подписка: {sub_line}\n\n" + usage_text(summary)
        )


@router.message(Command("settings"))
async def cmd_settings(message: Message, services: BotServices) -> None:
    await message.answer("⚙️ <b>Настройки AI-ассистента</b>", reply_markup=settings_keyboard())


@router.message(Command("support"))
async def cmd_support(message: Message, services: BotServices) -> None:
    await message.answer(
        f"🆘 <b>Поддержка</b>\n\nОпишите проблему одним сообщением.\n"
        f"Email: {services.settings.admin_email}"
    )


@router.callback_query(F.data.startswith("setlang:"))
async def cb_setlang(callback: CallbackQuery, services: BotServices) -> None:
    code = callback.data.split(":", 1)[1]
    if code not in {"ru", "en"}:
        await callback.answer("Неизвестный язык", show_alert=True)
        return
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        await services.memory.set_language(db, user, code)
    label = "Русский" if code == "ru" else "English"
    await callback.answer(f"Язык: {label}")


@router.callback_query(F.data == "instructions")
async def cb_instructions(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(InstructionsState.waiting_text)
    await callback.message.answer(
        "📝 Отправьте текст личных инструкций для AI-ассистента "
        "(например: «всегда отвечай кратко»). Отмена: /cancel"
    )
    await callback.answer()


@router.message(InstructionsState.waiting_text, F.text, StateFilter(InstructionsState.waiting_text))
async def save_instructions(message: Message, services: BotServices, state: FSMContext) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            await state.clear()
            return
        await services.memory.set_instructions(db, user, message.text or "")
    await state.clear()
    await message.answer("✅ Личные инструкции сохранены.")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")


@router.callback_query(F.data == "clear_history_ask")
async def cb_clear_ask(callback: CallbackQuery) -> None:
    await callback.message.answer(
        "🧹 Очистить историю диалогов? Контекст AI будет сброшен.",
        reply_markup=confirm_keyboard("clear_history_yes"),
    )
    await callback.answer()


@router.callback_query(F.data == "clear_history_yes")
async def cb_clear_yes(callback: CallbackQuery, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        deleted = await services.memory.clear_history(db, user.id)
        await services.openclaw.reset_user_session(db, user)
    await callback.message.answer(f"✅ История очищена ({deleted} сообщений удалено).")
    await callback.answer()


@router.callback_query(F.data == "delete_account_ask")
async def cb_delete_ask(callback: CallbackQuery) -> None:
    await callback.message.answer(
        "🗑 <b>Удалить аккаунт и все данные?</b>\n\n"
        "Будут удалены: история диалогов, использования, привязка AI-сессии. "
        "Подписки будут отменены. Действие необратимо.",
        reply_markup=confirm_keyboard("delete_account_yes"),
    )
    await callback.answer()


@router.callback_query(F.data == "delete_account_yes")
async def cb_delete_yes(callback: CallbackQuery, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        await services.openclaw.delete_user_session(db, user)
        result = await services.memory.delete_all_data(db, user)
    await callback.message.answer(
        "✅ Аккаунт и персональные данные удалены.\n"
        f"Удалено сообщений: {result['messages_deleted']}, "
        f"записей использования: {result['usage_records_deleted']}.\n"
        "Для повторного подключения выполните /start."
    )
    await callback.answer()


@router.callback_query(F.data == "cancel")
async def cb_cancel(callback: CallbackQuery) -> None:
    await callback.message.answer("Отменено.")
    await callback.answer()