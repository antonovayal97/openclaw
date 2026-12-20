"""Shared bot helpers: user lookup/creation, plans display, usage text."""

from __future__ import annotations

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select

from app.bot.context import BotServices
from app.models import Plan, User


async def get_or_create_user(
    db, services: BotServices, telegram_id: int, username: str | None, language_code: str | None
) -> User:
    user = (
        await db.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one_or_none()
    if user is None:
        user = User(
            telegram_id=telegram_id,
            username=username,
            language_code=(language_code or "en")[:8],
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        await services.openclaw.create_user_session(db, user)
    return user


async def get_user_by_telegram(db, telegram_id: int) -> User | None:
    return (
        await db.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one_or_none()


def plans_keyboard(plans: list[Plan]) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                text=f"{p.name} — {p.price_cents // 100} {p.currency} / мес "
                f"({p.requests_per_month} запросов)",
                callback_data=f"plan:{p.code}",
            )
        ]
        for p in plans
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def plans_text(plans: list[Plan]) -> str:
    lines = ["💳 <b>Тарифы ClawSaaS</b>\n"]
    for p in plans:
        lines.append(
            f"<b>{p.name}</b> — {p.price_cents // 100} {p.currency}/мес\n"
            f"  • {p.requests_per_month} AI-запросов в месяц\n"
            f"  • до {p.daily_request_limit} запросов в день\n"
        )
    lines.append("Выберите тариф кнопкой ниже 👇")
    return "\n".join(lines)


async def send_plans(message: Message, services: BotServices, db) -> None:
    plans = await services.subscriptions.list_plans(db)
    await message.answer(plans_text(plans), reply_markup=plans_keyboard(plans))


def usage_text(summary: dict) -> str:
    return (
        "📊 <b>Использование</b>\n\n"
        f"Запросов в этом месяце: {summary['requests_this_month']}"
        f" / {summary['requests_limit']}\n"
        f"Запросов сегодня: {summary['requests_today']}"
        f" / {summary['daily_limit']}\n"
        f"Input tokens: {summary['input_tokens']}\n"
        f"Output tokens: {summary['output_tokens']}\n"
        f"Стоимость AI API: {summary['cost_cents'] / 100:.2f} €"
    )