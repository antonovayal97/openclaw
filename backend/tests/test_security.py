"""Security tests: admin auth, CSRF enforcement, webhook signatures,
rate limiting, password hashing, session token expiry."""

import hashlib
import hmac

from app.config import get_settings
from app.security import SessionSigner, hash_password, verify_password
from app.services.payment_provider import StubPaymentProvider
from app.services.usage_service import UsageService


# --- Admin authentication ---


async def test_login_wrong_password_returns_401(client):
    response = await client.post(
        "/api/admin/login", json={"username": "admin", "password": "wrong"}
    )
    assert response.status_code == 401


async def test_login_success_sets_cookies(client):
    response = await client.post(
        "/api/admin/login",
        json={"username": "admin", "password": "test-admin-pass"},
    )
    assert response.status_code == 200
    assert "csrf_token" in response.json()
    assert "clawsaas_admin_session" in client.cookies
    assert "clawsaas_admin_csrf" in client.cookies


async def test_me_requires_authentication(client):
    response = await client.get("/api/admin/me")
    assert response.status_code == 401


async def test_logout_invalidates_session(admin_client):
    response = await admin_client.post(
        "/api/admin/logout",
        headers={"X-CSRF-Token": admin_client.admin_csrf},
    )
    assert response.status_code == 200
    response = await admin_client.get("/api/admin/dashboard")
    assert response.status_code == 401


# --- CSRF ---


async def test_mutation_without_csrf_is_rejected(admin_client, user):
    response = await admin_client.post(f"/api/admin/users/{user.id}/block")
    assert response.status_code == 403


async def test_mutation_with_tampered_csrf_is_rejected(admin_client, user):
    response = await admin_client.post(
        f"/api/admin/users/{user.id}/block",
        headers={"X-CSRF-Token": "tampered-token"},
    )
    assert response.status_code == 403


async def test_mutation_with_valid_csrf_succeeds(admin_client, user):
    response = await admin_client.post(
        f"/api/admin/users/{user.id}/block",
        headers={"X-CSRF-Token": admin_client.admin_csrf},
    )
    assert response.status_code == 200
    assert response.json()["is_blocked"] is True


# --- Webhook signature (stub provider) ---


def test_webhook_signature_valid():
    provider = StubPaymentProvider(get_settings())
    body = b'{"event_id": "e1"}'
    signature = hmac.new(b"stub-secret", body, hashlib.sha256).hexdigest()
    assert provider.verify_webhook({"X-Stub-Signature": signature}, body) is True


def test_webhook_signature_invalid_or_missing():
    provider = StubPaymentProvider(get_settings())
    body = b'{"event_id": "e1"}'
    assert provider.verify_webhook({"X-Stub-Signature": "bad"}, body) is False
    assert provider.verify_webhook({}, body) is False


# --- Rate limiting ---


async def test_rate_limit_blocks_excess_requests():
    settings = get_settings()
    original = settings.bot_rate_limit_per_minute
    settings.bot_rate_limit_per_minute = 3
    try:
        usage = UsageService(settings)
        results = [await usage.check_rate_limit(42) for _ in range(5)]
        assert results == [True, True, True, False, False]
    finally:
        settings.bot_rate_limit_per_minute = original


# --- Passwords and tokens ---


def test_password_hashing():
    hashed = hash_password("s3cret-pass")
    assert hashed != "s3cret-pass"
    assert verify_password(hashed, "s3cret-pass") is True
    assert verify_password(hashed, "wrong") is False


def test_session_token_expiry():
    import time

    signer = SessionSigner("k" * 64, ttl_hours=0)
    token = signer.sign({"admin_id": "abc"})
    time.sleep(1.1)
    assert signer.unsign(token) is None


def test_session_token_tampering():
    signer = SessionSigner("k" * 64, ttl_hours=1)
    token = signer.sign({"admin_id": "abc"})
    assert signer.unsign(token + "x") is None
    assert signer.unsign("garbage") is None