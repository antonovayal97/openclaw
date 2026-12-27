"""Background scheduler: reminders, subscription expiry notices, digests.

Runs inside the bot process as a single asyncio task. Every tick is
idempotent: one-off reminders move out of ``pending``, repeating reminders
are moved to their next ``due_at`` (status stays ``pending``), subscription
reminders set ``expiry_reminder_sent_at``, and digests set
``last_digest_at``. A restart therefore never re-sends an already delivered
notification.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.models.subscription import Subscription, SubscriptionStatus, _as_utc
from app.models.system_setting import SystemSetting
from app.services.digest_service import DigestService
from app.services.reminder_service import ReminderService
from app.services.subscription_service import SubscriptionService
from app.services.task_service import TaskService
from app.services.usage_service import UsageService
from app.utils.recurrence import describe_recurrence, next_occurrence
from app.utils.timeparse import format_local
from app.utils.webapp import open_app_keyboard

logger = logging.getLogger(__name__)


class SchedulerService:
    def __init__(
        self,
        *,
        bot,
        db_session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        reminders: ReminderService,
        digests: DigestService,
        usage: UsageService,
        subscriptions: SubscriptionService,
        tasks: TaskService | None = None,
    ) -> None:
        self._bot = bot
        self._db_session_factory = db_session_factory
        self._settings = settings
        self._reminders = reminders
        self._digests = digests
        self._usage = usage
        self._subscriptions = subscriptions
        self._tasks = tasks or TaskService()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._last_cleanup_date = None

    def _app_keyboard(self):
        return open_app_keyboard(self._settings)

    async def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="clawsaas-scheduler")
            logger.info(
                "Scheduler started (interval=%ss)",
                self._settings.scheduler_interval_seconds,
            )

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info("Scheduler stopped")

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 — keep the scheduler alive
                logger.exception("Scheduler tick failed")
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    max(1, self._settings.scheduler_interval_seconds),
                )
            except asyncio.TimeoutError:
                pass

    async def run_once(self, now: datetime | None = None) -> None:
        now = _as_utc(now) if now is not None else datetime.now(timezone.utc)
        await self._deliver_reminders(now)
        await self._send_overdue_task_notifications(now)
        await self._send_subscription_reminders(now)
        await self._send_expired_notifications(now)
        await self._send_digests(now)
        await self._cleanup(now)

    # ------------------------------------------------------------------
    # Reminders
    # ------------------------------------------------------------------

    async def _deliver_reminders(self, now: datetime) -> None:
        async with self._db_session_factory() as db:
            due = await self._reminders.due(db, now)
            for reminder in due:
                user = reminder.user
                if user is None or user.is_blocked:
                    await self._reminders.mark_failed(db, reminder)
                    continue
                text = (
                    "⏰ <b>Напоминание</b>\n\n"
                    f"{html.escape(reminder.text)}"
                )
                repeat_label = describe_recurrence(reminder.recurrence)
                if repeat_label:
                    text += f"\n\n🔁 {html.escape(repeat_label)}"
                try:
                    await self._bot.send_message(
                        user.telegram_id,
                        text,
                        parse_mode="HTML",
                        reply_markup=self._app_keyboard(),
                    )
                except Exception as exc:  # noqa: BLE001 — delivery is best-effort
                    logger.warning(
                        "Reminder %s delivery failed: %s",
                        reminder.id,
                        exc.__class__.__name__,
                    )
                    await self._reminders.mark_failed(db, reminder)
                    continue
                next_due = next_occurrence(
                    reminder.due_at,
                    reminder.recurrence,
                    user.timezone,
                    now,
                    anchor_at=reminder.anchor_at,
                )
                if next_due is not None:
                    await self._reminders.reschedule(db, reminder, next_due, now)
                else:
                    await self._reminders.mark_sent(db, reminder, now)

    # ------------------------------------------------------------------
    # Overdue tasks
    # ------------------------------------------------------------------

    async def _send_overdue_task_notifications(self, now: datetime) -> None:
        async with self._db_session_factory() as db:
            tasks = await self._tasks.overdue(db, now)
            if not tasks:
                return
            groups: dict = {}
            for task in tasks:
                user = task.user
                if user is None:
                    continue
                if user.id not in groups:
                    groups[user.id] = (user, [])
                groups[user.id][1].append(task)
            for user, user_tasks in groups.values():
                if user.is_blocked:
                    await self._tasks.mark_overdue_notified(db, user_tasks, now)
                    continue
                lines = ["⚠️ <b>Просроченные задачи</b>\n"]
                shown = user_tasks[:10]
                for task in shown:
                    due_local = format_local(task.due_at, user.timezone)
                    lines.append(
                        f"• <b>{html.escape(task.title)}</b> — срок {due_local}"
                    )
                remaining = len(user_tasks) - len(shown)
                if remaining > 0:
                    lines.append(f"…и ещё {remaining}")
                lines.append("\nОткройте приложение → Задачи")
                text = "\n".join(lines)
                try:
                    await self._bot.send_message(
                        user.telegram_id,
                        text,
                        parse_mode="HTML",
                        reply_markup=self._app_keyboard(),
                    )
                except Exception as exc:  # noqa: BLE001 — delivery is best-effort
                    logger.warning(
                        "Overdue task notification failed for user %s: %s",
                        user.id,
                        exc.__class__.__name__,
                    )
                await self._tasks.mark_overdue_notified(db, user_tasks, now)

    # ------------------------------------------------------------------
    # Subscription expiry reminders
    # ------------------------------------------------------------------

    async def _send_subscription_reminders(self, now: datetime) -> None:
        async with self._db_session_factory() as db:
            days = await self._get_int_setting(
                db,
                "subscription_reminder_days",
                self._settings.subscription_reminder_days,
            )
            if days <= 0:
                return
            horizon = now + timedelta(days=days)
            rows = (
                await db.execute(
                    select(Subscription)
                    .options(selectinload(Subscription.user))
                    .where(
                        Subscription.status == SubscriptionStatus.ACTIVE.value,
                        Subscription.expires_at > now,
                        Subscription.expires_at <= horizon,
                        Subscription.expiry_reminder_sent_at.is_(None),
                    )
                )
            ).scalars().all()
            for subscription in rows:
                user = subscription.user
                if user is None or user.is_blocked:
                    subscription.expiry_reminder_sent_at = now
                    await db.commit()
                    continue
                plan = subscription.plan
                expires_local = format_local(subscription.expires_at, user.timezone)
                days_left = max(0, (_as_utc(subscription.expires_at) - now).days)
                plan_name = html.escape(plan.name) if plan else "—"
                text = (
                    "⏳ <b>Подписка скоро закончится</b>\n\n"
                    f"Тариф: <b>{plan_name}</b>\n"
                    f"Действует до: {expires_local} (осталось {days_left} дн.)\n\n"
                    "Продлите подписку в приложении."
                )
                try:
                    await self._bot.send_message(
                        user.telegram_id,
                        text,
                        parse_mode="HTML",
                        reply_markup=self._app_keyboard(),
                    )
                except Exception as exc:  # noqa: BLE001 — delivery is best-effort
                    logger.warning(
                        "Subscription reminder failed for user %s: %s",
                        user.id,
                        exc.__class__.__name__,
                    )
                subscription.expiry_reminder_sent_at = now
                await db.commit()

    async def _send_expired_notifications(self, now: datetime) -> None:
        """Notify users once when their subscription has expired.

        Only subscriptions that expired within ``expired_notice_window_days``
        are considered, so enabling the feature does not flood users with
        notices for long-expired subscriptions. Users who already renewed are
        skipped (and marked notified to avoid re-checking).
        """
        window = max(0, self._settings.expired_notice_window_days)
        cutoff = now - timedelta(days=window)
        async with self._db_session_factory() as db:
            rows = (
                await db.execute(
                    select(Subscription)
                    .options(selectinload(Subscription.user))
                    .where(
                        Subscription.status == SubscriptionStatus.ACTIVE.value,
                        Subscription.expires_at <= now,
                        Subscription.expires_at >= cutoff,
                        Subscription.expired_notified_at.is_(None),
                    )
                )
            ).scalars().all()
            notified_users: set = set()
            for subscription in rows:
                user = subscription.user
                if user is None or user.is_blocked:
                    subscription.expired_notified_at = now
                    await db.commit()
                    continue
                if user.id in notified_users:
                    subscription.expired_notified_at = now
                    await db.commit()
                    continue
                active = await self._subscriptions.get_active_subscription(db, user)
                if active is not None:
                    subscription.expired_notified_at = now
                    await db.commit()
                    continue
                plan = subscription.plan
                expires_local = format_local(subscription.expires_at, user.timezone)
                plan_name = html.escape(plan.name) if plan else "—"
                text = (
                    "⏰ <b>Подписка истекла</b>\n\n"
                    f"Тариф: <b>{plan_name}</b>\n"
                    f"Срок действия закончился: {expires_local}\n\n"
                    "Продлите подписку в приложении, чтобы продолжить общение с AI."
                )
                try:
                    await self._bot.send_message(
                        user.telegram_id,
                        text,
                        parse_mode="HTML",
                        reply_markup=self._app_keyboard(),
                    )
                except Exception as exc:  # noqa: BLE001 — delivery is best-effort
                    logger.warning(
                        "Expired subscription notice failed for user %s: %s",
                        user.id,
                        exc.__class__.__name__,
                    )
                notified_users.add(user.id)
                subscription.expired_notified_at = now
                await db.commit()

    # ------------------------------------------------------------------
    # Digests
    # ------------------------------------------------------------------

    async def _send_digests(self, now: datetime) -> None:
        async with self._db_session_factory() as db:
            if not await self._get_bool_setting(
                db, "digest_enabled", self._settings.digest_enabled
            ):
                return
            users = await self._digests.users_due(db, now)
            for user in users:
                try:
                    await self._digests.send(
                        self._bot,
                        db,
                        user,
                        self._usage,
                        self._subscriptions,
                        now=now,
                    )
                except Exception:  # noqa: BLE001 — one user must not stop the batch
                    logger.exception("Digest failed for user %s", user.id)

    # ------------------------------------------------------------------
    # Housekeeping
    # ------------------------------------------------------------------

    async def _cleanup(self, now: datetime) -> None:
        today = now.date()
        if self._last_cleanup_date == today:
            return
        async with self._db_session_factory() as db:
            deleted = await self._reminders.cleanup(
                db, self._settings.reminder_retention_days
            )
            if deleted:
                logger.info("Cleaned up %s old reminders", deleted)
            tasks_deleted = await self._tasks.cleanup(
                db, self._settings.task_retention_days
            )
            if tasks_deleted:
                logger.info("Cleaned up %s old tasks", tasks_deleted)
        self._last_cleanup_date = today

    # ------------------------------------------------------------------
    # SystemSetting helpers (admin panel overrides config defaults)
    # ------------------------------------------------------------------

    async def _get_setting(self, db: AsyncSession, key: str, default):
        row = (
            await db.execute(select(SystemSetting).where(SystemSetting.key == key))
        ).scalar_one_or_none()
        return row.value if row is not None else default

    async def _get_bool_setting(
        self, db: AsyncSession, key: str, default: bool
    ) -> bool:
        value = await self._get_setting(db, key, None)
        if value is None:
            return default
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    async def _get_int_setting(
        self, db: AsyncSession, key: str, default: int
    ) -> int:
        value = await self._get_setting(db, key, None)
        if value is None:
            return default
        try:
            return int(str(value).strip())
        except ValueError:
            return default
