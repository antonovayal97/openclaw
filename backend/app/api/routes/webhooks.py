"""Payment provider webhook endpoints.

Implements the webhook route described in the README:
- verifies the provider signature (HMAC-SHA256 for stub);
- stores the event in WebhookEvent (unique provider+event_id gives
  idempotency — duplicate deliveries are ignored);
- calls SubscriptionService.activate_from_webhook only for confirmed
  payments (payment.succeeded);
- handles payment.failed / refund (marks payment, cancels subscription).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dependencies import get_db
from app.models import Payment, PaymentStatus, Plan, User, WebhookEvent
from app.services.payment_provider import get_payment_provider
from app.services.subscription_service import SubscriptionService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


async def process_webhook_event(
    db: AsyncSession,
    provider_name: str,
    event: dict,
    subs: SubscriptionService,
) -> bool:
    """Idempotently process a parsed webhook event.

    Returns True if the event was newly processed, False if it was a
    duplicate (already stored) and therefore ignored.
    """
    event_id = event["event_id"]
    event_type = event["type"]
    data = event["data"]

    # Idempotency: skip if this exact event was already stored.
    existing = (
        await db.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider == provider_name,
                WebhookEvent.event_id == event_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        logger.info("Webhook event %s/%s already processed, ignoring", provider_name, event_id)
        return False

    db.add(
        WebhookEvent(
            provider=provider_name,
            event_id=event_id,
            event_type=event_type,
            payload=event,
            processed_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()

    if event_type == "payment.succeeded":
        await _handle_payment_succeeded(db, data, subs)
    elif event_type == "payment.failed":
        await _handle_payment_failed(db, data)
    elif event_type == "refund":
        await _handle_refund(db, data, subs)
    else:
        logger.warning("Unknown webhook event type: %s", event_type)

    return True


async def _handle_payment_succeeded(
    db: AsyncSession, data: dict, subs: SubscriptionService
) -> None:
    payment_id = data.get("payment_id")
    plan_code = data.get("plan_code")
    external_ref = data.get("external_ref") or ""

    if not payment_id or not plan_code:
        logger.warning("payment.succeeded event missing payment_id/plan_code: %s", data)
        return

    try:
        pid = uuid.UUID(payment_id)
    except ValueError:
        logger.warning("Invalid payment_id in webhook event: %s", payment_id)
        return

    payment = (
        await db.execute(select(Payment).where(Payment.id == pid))
    ).scalar_one_or_none()
    if payment is None:
        logger.warning("Payment %s not found for webhook event", payment_id)
        return

    # A payment is activated at most once. Ignore duplicate success events
    # (new event_id, same payment) and never reactivate a refunded payment.
    if payment.status in (
        PaymentStatus.SUCCEEDED.value,
        PaymentStatus.REFUNDED.value,
    ):
        logger.info(
            "Payment %s already %s; ignoring success event",
            payment_id,
            payment.status,
        )
        return

    user = (
        await db.execute(select(User).where(User.id == payment.user_id))
    ).scalar_one_or_none()
    if user is None:
        logger.warning("User %s not found for payment %s", payment.user_id, payment_id)
        return

    # The plan is bound to the payment at checkout. Never trust plan_code from
    # the webhook payload over the server-side binding (a tampered or buggy
    # event must not upgrade a cheap payment to an expensive plan).
    effective_plan_code = payment.plan_code
    if effective_plan_code is None:
        # Legacy payments (created before plan_code was stored): bind by the
        # paid amount/currency when it maps to exactly one plan.
        matching = (
            await db.execute(
                select(Plan).where(
                    Plan.price_cents == payment.amount_cents,
                    Plan.currency == payment.currency,
                )
            )
        ).scalars().all()
        if len(matching) == 1:
            effective_plan_code = matching[0].code
        else:
            effective_plan_code = plan_code
    if payment.plan_code and plan_code and payment.plan_code != plan_code:
        logger.warning(
            "Webhook plan_code %r differs from payment %s plan_code %r; "
            "using the payment binding",
            plan_code,
            payment_id,
            payment.plan_code,
        )

    subscription = await subs.activate_from_webhook(
        db, user=user, plan_code=effective_plan_code, external_ref=external_ref
    )

    payment.status = PaymentStatus.SUCCEEDED.value
    if subscription is not None:
        payment.subscription_id = subscription.id
    await db.commit()
    logger.info("Payment %s succeeded, subscription activated", payment_id)


async def _handle_payment_failed(db: AsyncSession, data: dict) -> None:
    payment_id = data.get("payment_id")
    if not payment_id:
        return

    try:
        pid = uuid.UUID(payment_id)
    except ValueError:
        return

    payment = (
        await db.execute(select(Payment).where(Payment.id == pid))
    ).scalar_one_or_none()
    if payment is not None:
        payment.status = PaymentStatus.FAILED.value
        await db.commit()
        logger.info("Payment %s marked as failed", payment_id)


async def _handle_refund(
    db: AsyncSession, data: dict, subs: SubscriptionService
) -> None:
    payment_id = data.get("payment_id")
    if not payment_id:
        return

    try:
        pid = uuid.UUID(payment_id)
    except ValueError:
        return

    payment = (
        await db.execute(select(Payment).where(Payment.id == pid))
    ).scalar_one_or_none()
    if payment is None:
        return

    payment.status = PaymentStatus.REFUNDED.value
    await db.commit()

    user = (
        await db.execute(select(User).where(User.id == payment.user_id))
    ).scalar_one_or_none()
    if user is not None:
        await subs.cancel_subscription(db, user)
    logger.info("Payment %s refunded, subscription cancelled", payment_id)


@router.post("/stub")
async def stub_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Receive a webhook from the stub payment provider.

    Verifies the HMAC-SHA256 signature (X-Stub-Signature header), parses
    the event, and processes it idempotently.
    """
    settings = get_settings()
    provider = get_payment_provider(settings)

    body = await request.body()
    # Pass headers as-is; verify_webhook checks both casings.
    headers = dict(request.headers)

    if not provider.verify_webhook(headers, body):
        raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event = provider.parse_event(payload)
    if event is None:
        raise HTTPException(status_code=400, detail="Invalid event format")

    subs: SubscriptionService = request.app.state.subscription_service
    await process_webhook_event(db, provider.name, event, subs)

    return {"status": "ok"}