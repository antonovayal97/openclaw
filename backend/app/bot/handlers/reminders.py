"""Reminders, timezone and digest settings.

Commands:
  /remind <when> <text>   create a reminder
  /reminders              list pending reminders with cancel buttons
  /timezone [IANA name]   show or set the user's timezone
  /digest                 toggle/frequency/hour for the usage digest
"""

from __future__ import annotations

import html
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.bot.common import get_user_by_telegram
from app.bot.context import BotServices
from app.utils.recurrence import describe_recurrence, parse_recurrence_from_text
from app.utils.timeparse import (
    format_local,
    is_valid_timezone,
    next_default_time,
    parse_when_prefix,
)

router = Router()

REMIND_USAGE = (
    "⏰ <b>Напоминания</b>\n\n"
    "Создать: <code>/remind &lt;когда&gt; &lt;текст&gt;</code>\n"
    "Примеры:\n"
    "• <code>/remind через 10 минут позвонить маме</code>\n"
    "• <code>/remind завтра 09:00 оплатить счёт</code>\n"
    "• <code>/remind 26.12.2026 18:30 встреча</code>\n"
    "• <code>/remind 2h проверить почту</code>\n"
    "• <code>/remind каждый день 09:00 принять витамины</code>\n"
    "• <code>/remind через день 10:00 вынести мусор</code>\n"
    "• <code>/remind по будням 08:30 зарядка</code>\n\n"
    "Повторы: каждый день, через день, каждые N дней, по будням, "
    "каждую неделю, каждый месяц, ежегодно.\n"
    "Список: /reminders\n"
    "Часовой пояс: /timezone"
)


def _render_reminders(
    reminders: list, tz_name: str
) -> tuple[str, InlineKeyboardMarkup | None]:
    if not reminders:
        return (
            (
                "⏰ У вас нет активных напоминаний.\n\n"
                "Создать: <code>/remind через 10 минут текст</code>"
            ),
            None,
        )
    lines = ["⏰ <b>Ваши напоминания</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    for index, reminder in enumerate(reminders, 1):
        local = format_local(reminder.due_at, tz_name)
        repeat_label = describe_recurrence(reminder.recurrence)
        suffix = f" (🔁 {html.escape(repeat_label)})" if repeat_label else ""
        lines.append(
            f"{index}. <b>{local}</b> — {html.escape(reminder.text)}{suffix}"
        )
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"❌ Отменить №{index}",
                    callback_data=f"remind:cancel:{reminder.id}",
                )
            ]
        )
    lines.append("\nСоздать новое: <code>/remind &lt;когда&gt; &lt;текст&gt;</code>")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _digest_keyboard(user) -> InlineKeyboardMarkup:
    toggle = "🔕 Выключить" if user.digest_enabled else "🔔 Включить"
    daily_mark = "✅ " if user.digest_frequency == "daily" else ""
    weekly_mark = "✅ " if user.digest_frequency == "weekly" else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=toggle, callback_data="digest:toggle")],
            [
                InlineKeyboardButton(
                    text=f"{daily_mark}Ежедневно", callback_data="digest:freq:daily"
                ),
                InlineKeyboardButton(
                    text=f"{weekly_mark}Еженедельно", callback_data="digest:freq:weekly"
                ),
            ],
            [
                InlineKeyboardButton(text="➖ Час", callback_data="digest:hour:-1"),
                InlineKeyboardButton(
                    text=f"🕒 {int(user.digest_hour):02d}:00",
                    callback_data="digest:noop",
                ),
                InlineKeyboardButton(text="Час ➕", callback_data="digest:hour:1"),
            ],
        ]
    )


def _digest_text(user) -> str:
    status = "включён" if user.digest_enabled else "выключен"
    freq = (
        "ежедневно"
        if user.digest_frequency == "daily"
        else "еженедельно (по понедельникам)"
    )
    return (
        "📬 <b>Дайджест</b>\n\n"
        f"Статус: <b>{status}</b>\n"
        f"Частота: <b>{freq}</b>\n"
        f"Время: <b>{int(user.digest_hour):02d}:00</b> "
        f"({html.escape(user.timezone)})\n\n"
        "Дайджест присылает сводку использования и статуса подписки.\n"
        "Часовой пояс: /timezone"
    )


@router.message(Command("remind"))
async def cmd_remind(message: Message, services: BotServices) -> None:
    parts = (message.text or "").split(maxsplit=1)
    args = parts[1].strip() if len(parts) > 1 else ""
    if not args:
        await message.answer(REMIND_USAGE)
        return

    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return

        recurrence, remainder = parse_recurrence_from_text(args)
        parsed = parse_when_prefix(remainder, user.timezone)
        if parsed is None:
            if recurrence and remainder:
                due_at, text = next_default_time(user.timezone), remainder
            else:
                await message.answer(
                    "⚠️ Не понял время. Примеры:\n"
                    "• <code>/remind через 10 минут позвонить</code>\n"
                    "• <code>/remind завтра 09:00 оплатить счёт</code>\n"
                    "• <code>/remind 26.12.2026 18:30 встреча</code>\n"
                    "• <code>/remind каждый день 09:00 принять витамины</code>"
                )
                return
        else:
            due_at, text = parsed
        if not text:
            await message.answer("⚠️ Добавьте текст напоминания после времени.")
            return

        now = datetime.now(timezone.utc)
        if due_at <= now:
            await message.answer("⚠️ Это время уже прошло. Укажите будущее время.")
            return

        pending = await services.reminders.count_pending(db, user)
        if pending >= services.settings.reminder_max_per_user:
            await message.answer(
                f"⚠️ Достигнут лимит активных напоминаний "
                f"({services.settings.reminder_max_per_user}). "
                "Отмените лишние: /reminders"
            )
            return

        reminder = await services.reminders.create(
            db, user, text, due_at, recurrence=recurrence
        )
        local_due = format_local(due_at, user.timezone)
        repeat_label = describe_recurrence(recurrence)
        repeat_suffix = (
            f", 🔁 {html.escape(repeat_label)}" if repeat_label else ""
        )
        await message.answer(
            f"✅ Напоминание создано на <b>{local_due}</b> "
            f"({html.escape(user.timezone)}{repeat_suffix}):\n"
            f"{html.escape(reminder.text)}"
        )


@router.message(Command("reminders"))
async def cmd_reminders(message: Message, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        reminders = await services.reminders.list_pending(db, user)
        text, keyboard = _render_reminders(reminders, user.timezone)
        await message.answer(text, reply_markup=keyboard)


@router.message(F.text == "⏰ Напоминания")
async def menu_reminders(message: Message, services: BotServices) -> None:
    await cmd_reminders(message, services)


@router.callback_query(F.data.startswith("remind:cancel:"))
async def cb_cancel_reminder(callback: CallbackQuery, services: BotServices) -> None:
    reminder_id = callback.data.split(":", 2)[2]
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        cancelled = await services.reminders.cancel(db, user, reminder_id)
        if cancelled is None:
            await callback.answer(
                "Напоминание не найдено или уже отправлено", show_alert=True
            )
            return
        reminders = await services.reminders.list_pending(db, user)
        text, keyboard = _render_reminders(reminders, user.timezone)
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except Exception:  # noqa: BLE001 — message may be too old to edit
            pass
    await callback.answer("Напоминание отменено")


@router.message(Command("timezone"))
async def cmd_timezone(message: Message, services: BotServices) -> None:
    parts = (message.text or "").split(maxsplit=1)
    args = parts[1].strip() if len(parts) > 1 else ""
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        if args:
            if not is_valid_timezone(args):
                await message.answer(
                    "⚠️ Неизвестный часовой пояс. Примеры:\n"
                    "<code>UTC</code>, <code>Europe/Moscow</code>, "
                    "<code>Europe/Berlin</code>, <code>Asia/Almaty</code>"
                )
                return
            user.timezone = args
            await db.commit()
            await message.answer(
                f"✅ Часовой пояс сохранён: <b>{html.escape(args)}</b>\n"
                f"Текущее время: "
                f"{format_local(datetime.now(timezone.utc), args)}"
            )
            return
        await message.answer(
            f"🕒 Ваш часовой пояс: <b>{html.escape(user.timezone)}</b>\n"
            f"Текущее время: "
            f"{format_local(datetime.now(timezone.utc), user.timezone)}\n\n"
            "Изменить: <code>/timezone Europe/Moscow</code>"
        )


@router.message(Command("digest"))
async def cmd_digest(message: Message, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        await message.answer(_digest_text(user), reply_markup=_digest_keyboard(user))


@router.callback_query(F.data.startswith("digest:"))
async def cb_digest(callback: CallbackQuery, services: BotServices) -> None:
    action = callback.data.split(":", 1)[1]
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        if action == "toggle":
            user.digest_enabled = not user.digest_enabled
        elif action.startswith("freq:"):
            freq = action.split(":", 1)[1]
            if freq not in {"daily", "weekly"}:
                await callback.answer("Неизвестная частота", show_alert=True)
                return
            user.digest_frequency = freq
        elif action.startswith("hour:"):
            delta = action.split(":", 1)[1]
            if delta not in {"-1", "1"}:
                await callback.answer()
                return
            user.digest_hour = (int(user.digest_hour) + int(delta)) % 24
        elif action == "noop":
            await callback.answer()
            return
        await db.commit()
        try:
            await callback.message.edit_text(
                _digest_text(user), reply_markup=_digest_keyboard(user)
            )
        except Exception:  # noqa: BLE001 — message may be too old to edit
            pass
    await callback.answer("Сохранено")


@router.callback_query(F.data == "reminders_menu")
async def cb_reminders_menu(callback: CallbackQuery, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        reminders = await services.reminders.list_pending(db, user)
        text, keyboard = _render_reminders(reminders, user.timezone)
        await callback.message.answer(text, reply_markup=keyboard)
    await callback.answer()


@router.callback_query(F.data == "digest_menu")
async def cb_digest_menu(callback: CallbackQuery, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        await callback.message.answer(
            _digest_text(user), reply_markup=_digest_keyboard(user)
        )
    await callback.answer()


@router.callback_query(F.data == "timezone_menu")
async def cb_timezone_menu(callback: CallbackQuery, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        await callback.message.answer(
            f"🕒 Ваш часовой пояс: <b>{html.escape(user.timezone)}</b>\n"
            f"Текущее время: "
            f"{format_local(datetime.now(timezone.utc), user.timezone)}\n\n"
            "Изменить: <code>/timezone Europe/Moscow</code>"
        )
    await callback.answer()
