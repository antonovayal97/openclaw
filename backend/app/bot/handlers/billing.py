"""Billing: plans, checkout, usage command."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from app.bot.common import get_user_by_telegram, send_plans, usage_text
from app.bot.context import BotServices
from app.models import Plan

router = Router()


@router.message(Command("plan", "subscribe"))
async def cmd_plan(message: Message, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        await send_plans(message, services, db)


@router.callback_query(F.data.startswith("plan:"))
async def cb_plan(callback: CallbackQuery, services: BotServices) -> None:
    code = callback.data.split(":", 1)[1]
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return

        plan = (
            await db.execute(select(Plan).where(Plan.code == code, Plan.is_active.is_(True)))
        ).scalar_one_or_none()
        if plan is None:
            await callback.answer("Тариф не найден", show_alert=True)
            return

        result = await services.subscriptions.start_checkout(db, user, plan)
        if result.ok:
            await callback.message.answer(
                f"💳 <b>Тариф {plan.name}</b> — {plan.price_cents // 100} {plan.currency}/мес\n\n"
                f"Ссылка на оплату (stub-режим):\n{result.checkout_url}\n\n"
                "Подписка активируется только после подтверждения платежа "
                "через webhook платёжной системы."
            )
        else:
            await callback.message.answer(
                f"⚠️ Не удалось создать сессию оплаты: {result.error}"
            )
    await callback.answer()


@router.message(Command("usage"))
async def cmd_usage(message: Message, services: BotServices) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        subscription = await services.subscriptions.get_active_subscription(db, user)
        plan = subscription.plan if subscription else None
        summary = await services.usage.summary(db, user, plan)
        await message.answer(usage_text(summary))