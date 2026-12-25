"""Subscription lifecycle management.

A subscription becomes active ONLY through a verified, idempotent payment
webhook event — never through a success-URL redirect.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.payment import Payment, PaymentStatus
from app.models.subscription import Plan, Subscription, SubscriptionStatus
from app.models.user import User
from app.models.subscription import _as_utc
from app.services.payment_provider import PaymentProvider


@dataclass
class CheckoutResult:
    ok: bool
    checkout_url: str | None = None
    payment_id: str | None = None
    error: str | None = None


class SubscriptionService:
    def __init__(self, settings: Settings, provider: PaymentProvider) -> None:
        self._settings = settings
        self._provider = provider

    async def list_plans(self, db: AsyncSession) -> list[Plan]:
        rows = (
            await db.execute(
                select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price_cents)
            )
        ).scalars().all()
        return list(rows)

    async def get_active_subscription(
        self, db: AsyncSession, user: User
    ) -> Subscription | None:
        now = datetime.now(timezone.utc)
        row = (
            await db.execute(
                select(Subscription)
                .where(
                    Subscription.user_id == user.id,
                    Subscription.status == SubscriptionStatus.ACTIVE.value,
                    Subscription.expires_at > now,
                )
                .order_by(Subscription.expires_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return row

    async def start_checkout(
        self, db: AsyncSession, user: User, plan: Plan
    ) -> CheckoutResult:
        """Create a pending payment and a provider checkout session."""
        payment = Payment(
            user_id=user.id,
            provider=self._provider.name,
            plan_code=plan.code,
            amount_cents=plan.price_cents,
            currency=plan.currency,
            status=PaymentStatus.PENDING.value,
        )
        db.add(payment)
        await db.commit()
        await db.refresh(payment)

        base = f"https://{self._settings.domain}"
        try:
            session = await self._provider.create_checkout(
                user_id=str(user.id),
                payment_id=str(payment.id),
                plan_code=plan.code,
                amount_cents=plan.price_cents,
                currency=plan.currency,
                success_url=f"{base}/pay/success",
                cancel_url=f"{base}/pay/cancel",
            )
        except Exception as exc:  # noqa: BLE001
            payment.status = PaymentStatus.FAILED.value
            await db.commit()
            return CheckoutResult(
                ok=False, error=f"Checkout error: {exc.__class__.__name__}"
            )

        payment.external_id = session.external_ref
        await db.commit()
        return CheckoutResult(
            ok=True, checkout_url=session.url, payment_id=str(payment.id)
        )

    async def cancel_subscription(
        self, db: AsyncSession, user: User
    ) -> Subscription | None:
        subscription = await self.get_active_subscription(db, user)
        if subscription is None:
            return None
        subscription.status = SubscriptionStatus.CANCELLED.value
        subscription.cancelled_at = datetime.now(timezone.utc)
        await db.commit()
        return subscription

    async def activate_from_webhook(
        self,
        db: AsyncSession,
        *,
        user: User,
        plan_code: str,
        external_ref: str,
        period_days: int = 30,
    ) -> Subscription | None:
        """Activate or extend a subscription from a verified webhook event.

        Called only after signature verification and idempotency check.
        """
        plan = (
            await db.execute(select(Plan).where(Plan.code == plan_code))
        ).scalar_one_or_none()
        if plan is None:
            return None

        now = datetime.now(timezone.utc)
        subscription = await self.get_active_subscription(db, user)
        if subscription is None:
            subscription = Subscription(
                user_id=user.id,
                plan_id=plan.id,
                status=SubscriptionStatus.ACTIVE.value,
                provider=self._provider.name,
                external_ref=external_ref,
                started_at=now,
                expires_at=now + timedelta(days=period_days),
            )
            db.add(subscription)
        else:
            # Renewal: extend from the current expiry date.
            subscription.plan_id = plan.id
            subscription.status = SubscriptionStatus.ACTIVE.value
            subscription.external_ref = external_ref
            subscription.expires_at = max(
                _as_utc(subscription.expires_at), now
            ) + timedelta(days=period_days)
            # New period -> allow fresh pre-expiry and expiry notifications.
            subscription.expiry_reminder_sent_at = None
            subscription.expired_notified_at = None
        await db.commit()
        await db.refresh(subscription)
        return subscription
