"""Payment provider abstraction.

Concrete providers are pluggable: implement PaymentProvider and register it
in get_payment_provider(). The built-in "stub" provider is a placeholder for
a real payment system (Stripe et al.) and must be replaced before real
commercial use.
"""

from __future__ import annotations

import hashlib
import hmac
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.config import Settings


@dataclass
class CheckoutSession:
    url: str
    external_ref: str


class PaymentProvider(ABC):
    """Interface every payment provider must implement."""

    name: str

    @abstractmethod
    async def create_checkout(
        self,
        *,
        user_id: str,
        payment_id: str,
        plan_code: str,
        amount_cents: int,
        currency: str,
        success_url: str,
        cancel_url: str,
    ) -> CheckoutSession:
        """Create a checkout session and return its URL and external ref."""

    @abstractmethod
    def verify_webhook(self, headers: dict, body: bytes) -> bool:
        """Verify the provider's webhook signature. Must be constant-time."""

    @abstractmethod
    def parse_event(self, payload: dict) -> dict | None:
        """Normalize a provider webhook payload to
        {event_id, type, data}. Return None if unparseable."""


class StubPaymentProvider(PaymentProvider):
    """Placeholder provider for development and staging.

    Webhook verification uses HMAC-SHA256 over the raw body with the
    shared secret PAYMENT_STUB_SECRET (header X-Stub-Signature).
    """

    name = "stub"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._secret = settings.payment_stub_secret.encode()

    async def create_checkout(
        self,
        *,
        user_id: str,
        payment_id: str,
        plan_code: str,
        amount_cents: int,
        currency: str,
        success_url: str,
        cancel_url: str,
    ) -> CheckoutSession:
        base = f"https://{self._settings.domain}"
        return CheckoutSession(
            url=f"{base}/pay/stub/{payment_id}?plan={plan_code}",
            external_ref=f"stub_{payment_id}",
        )

    def verify_webhook(self, headers: dict, body: bytes) -> bool:
        provided = headers.get("X-Stub-Signature") or headers.get("x-stub-signature")
        if not provided:
            return False
        expected = hmac.new(self._secret, body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, provided)

    def parse_event(self, payload: dict) -> dict | None:
        event_id = payload.get("event_id")
        event_type = payload.get("type")
        data = payload.get("data")
        if not event_id or not event_type or not isinstance(data, dict):
            return None
        return {"event_id": str(event_id), "type": str(event_type), "data": data}


def get_payment_provider(settings: Settings) -> PaymentProvider:
    if settings.payment_provider == "stub":
        return StubPaymentProvider(settings)
    raise ValueError(
        f"Unknown payment provider: {settings.payment_provider!r}. "
        "Implement PaymentProvider and register it here."
    )