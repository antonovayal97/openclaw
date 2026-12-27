"""Periodic usage/account digests.

A digest is a deterministic summary (no LLM call): usage counters, remaining
quota and subscription status. It is sent by the scheduler at the user's
chosen local hour, daily or weekly (Mondays). ``last_digest_at`` makes the
delivery idempotent across scheduler restarts.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.subscription import _as_utc
from app.models.user import User
from app.services.subscription_service import SubscriptionService
from app.services.usage_service import UsageService
from app.utils.timeparse import format_local, get_timezone
from app.utils.webapp import open_app_keyboard

logger = logging.getLogger(__name__)


class DigestService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def is_due(self, user: User, now_utc: datetime) -> bool:
        """Whether a digest should be sent to ``user`` at ``now_utc``."""
        if not user.digest_enabled:
            return False
        tz = get_timezone(user.timezone)
        local = _as_utc(now_utc).astimezone(tz)
        if local.hour != int(user.digest_hour):
            return False

        last = _as_utc(user.last_digest_at) if user.last_digest_at else None
        if user.digest_frequency == "weekly":
            if local.weekday() != 0:  # Monday
                return False
            if last is not None:
                last_local = last.astimezone(tz)
                if last_local.isocalendar()[:2] == local.isocalendar()[:2]:
                    return False
        else:
            if last is not None and last.astimezone(tz).date() == local.date():
                return False
        return True

    async def users_due(
        self, db: AsyncSession, now_utc: datetime
    ) -> list[User]:
        rows = (
            await db.execute(
                select(User).where(
                    User.digest_enabled.is_(True),
                    User.is_blocked.is_(False),
                )
            )
        ).scalars().all()
        return [user for user in rows if self.is_due(user, now_utc)]

    async def build(
        self,
        db: AsyncSession,
        user: User,
        usage: UsageService,
        subscriptions: SubscriptionService,
        now: datetime | None = None,
    ) -> str:
        now = _as_utc(now) if now is not None else datetime.now(timezone.utc)
        subscription = await subscriptions.get_active_subscription(db, user)
        plan = subscription.plan if subscription else None
        summary = await usage.summary(db, user, plan)

        weekly = user.digest_frequency == "weekly"
        period = "за неделю" if weekly else "за сегодня"
        if weekly:
            period_requests = await usage.requests_since(
                db, user.id, now - timedelta(days=7)
            )
        else:
            period_requests = summary["requests_today"]

        lines = [
            "📬 <b>Дайджест ClawSaaS</b>",
            f"<i>Сводка {period}</i>",
            "",
            "📊 <b>Использование</b>",
            f"• Запросов {period}: {period_requests}",
            f"• Сегодня: {summary['requests_today']} / {summary['daily_limit']}",
            f"• В этом месяце: {summary['requests_this_month']} / {summary['requests_limit']}",
        ]
        if summary["requests_limit"]:
            remaining = max(
                0, summary["requests_limit"] - summary["requests_this_month"]
            )
            lines.append(f"• Осталось в месяце: {remaining}")
        lines.append("")

        lines.append("💳 <b>Подписка</b>")
        if subscription and plan:
            expires_local = format_local(subscription.expires_at, user.timezone)
            days_left = max(
                0, (_as_utc(subscription.expires_at) - now).days
            )
            lines.append(f"• Тариф: <b>{html.escape(plan.name)}</b>")
            lines.append(
                f"• Действует до: {expires_local} (осталось {days_left} дн.)"
            )
        else:
            lines.append("• Нет активной подписки — оформите в приложении")

        lines.append("")
        lines.append("Настройте дайджест и посмотрите использование в приложении.")
        return "\n".join(lines)

    async def send(
        self,
        bot,
        db: AsyncSession,
        user: User,
        usage: UsageService,
        subscriptions: SubscriptionService,
        now: datetime | None = None,
    ) -> bool:
        now = _as_utc(now) if now is not None else datetime.now(timezone.utc)
        text = await self.build(db, user, usage, subscriptions, now=now)
        try:
            await bot.send_message(
                user.telegram_id,
                text,
                parse_mode="HTML",
                reply_markup=open_app_keyboard(self._settings),
            )
        except Exception as exc:  # noqa: BLE001 — delivery is best-effort
            logger.warning(
                "Digest delivery failed for user %s: %s",
                user.id,
                exc.__class__.__name__,
            )
            # Avoid a tight retry loop every scheduler tick; the next period
            # will try again.
            user.last_digest_at = now
            await db.commit()
            return False
        user.last_digest_at = now
        await db.commit()
        return True
