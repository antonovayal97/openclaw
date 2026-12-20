"""Subscription lifecycle tests: checkout, webhook activation, renewal,
cancellation, expiry."""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.config import get_settings
from app.models import Payment
from app.services.payment_provider import StubPaymentProvider
from app.services.subscription_service import SubscriptionService


def _service():
    settings = get_settings()
    return SubscriptionService(settings, StubPaymentProvider(settings))


async def test_checkout_creates_pending_payment(db, user, plan):
    subs = _service()
    result = await subs.start_checkout(db, user, plan)
    assert result.ok
    assert result.payment_id is not None
    assert "/pay/stub/" in result.checkout_url

    payment = (
        await db.execute(select(Payment).where(Payment.id == uuid.UUID(result.payment_id)))
    ).scalar_one()
    assert payment.status == "pending"
    assert payment.amount_cents == plan.price_cents


async def test_webhook_activation_activates_subscription(db, user, plan):
    subs = _service()
    subscription = await subs.activate_from_webhook(
        db, user=user, plan_code=plan.code, external_ref="stub_ext_1"
    )
    assert subscription is not None
    assert subscription.is_effectively_active

    active = await subs.get_active_subscription(db, user)
    assert active is not None and active.id == subscription.id


async def test_renewal_extends_expiry(db, user, plan):
    subs = _service()
    first = await subs.activate_from_webhook(
        db, user=user, plan_code=plan.code, external_ref="ext_1"
    )
    # Capture the value: the second call mutates the same ORM object.
    first_expiry = first.expires_at
    second = await subs.activate_from_webhook(
        db, user=user, plan_code=plan.code, external_ref="ext_2"
    )
    assert second.expires_at > first_expiry


async def test_cancel_subscription(db, user, plan):
    subs = _service()
    await subs.activate_from_webhook(db, user=user, plan_code=plan.code, external_ref="x")
    cancelled = await subs.cancel_subscription(db, user)
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    assert await subs.get_active_subscription(db, user) is None


async def test_expired_subscription_is_not_active(db, user, plan):
    subs = _service()
    subscription = await subs.activate_from_webhook(
        db, user=user, plan_code=plan.code, external_ref="x", period_days=30
    )
    subscription.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    await db.commit()

    assert not subscription.is_effectively_active
    assert await subs.get_active_subscription(db, user) is None


async def test_activation_with_unknown_plan_returns_none(db, user):
    subs = _service()
    result = await subs.activate_from_webhook(
        db, user=user, plan_code="NOPE", external_ref="x"
    )
    assert result is None