"""Shared pytest fixtures.

The environment is configured BEFORE any app import so the async engine and
settings pick up test values: a temporary SQLite file DB, no external
services, and a deliberately unreachable OpenClaw gateway.
"""

import os
import sys
import tempfile

import pytest_asyncio

from tests.helpers import next_plan_code, next_telegram_id  # noqa: F401,E402

_TMP_DIR = tempfile.mkdtemp(prefix="clawsaas-tests-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMP_DIR}/test.db"
os.environ["SECRET_KEY"] = "k" * 64
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "test-admin-pass"
os.environ["PAYMENT_STUB_SECRET"] = "stub-secret"
os.environ["ENVIRONMENT"] = "development"
os.environ["BOT_RATE_LIMIT_PER_MINUTE"] = "100"
os.environ["OPENCLAW_GATEWAY_URL"] = "http://127.0.0.1:1"  # unreachable on purpose
# Telegram Mini App initData is validated against the bot token. Give tests a
# deterministic token unless the host environment already provides one.
if not os.environ.get("TELEGRAM_BOT_TOKEN"):
    os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST-BOT-TOKEN"
# Keep OpenClaw state/workspace inside the temp dir so tests never touch the
# host's ~/.openclaw and per-user agent provisioning is isolated per run.
os.environ["OPENCLAW_STATE_DIR"] = f"{_TMP_DIR}/openclaw"
os.environ["OPENCLAW_CONFIG_PATH"] = f"{_TMP_DIR}/openclaw/openclaw.json"
os.environ["OPENCLAW_WORKSPACE_DIR"] = f"{_TMP_DIR}/openclaw/workspace"
# A minimal OpenClaw config so per-user agent provisioning succeeds by default
# (the service fails closed when per-user agents are enabled but cannot be
# provisioned). Tests that exercise provisioning failure override the path.
os.makedirs(f"{_TMP_DIR}/openclaw", exist_ok=True)
with open(f"{_TMP_DIR}/openclaw/openclaw.json", "w", encoding="utf-8") as _fh:
    _fh.write('{"agents": {"defaults": {}}}\n')

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app.api.routes import admin as admin_routes  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.database import Base, async_session_factory, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Plan, User  # noqa: E402
from app.services.openclaw_service import OpenClawService  # noqa: E402

# Tests log in many times from the same client IP; raise the login rate
# limit so it does not interfere with auth tests.
admin_routes.MAX_LOGIN_ATTEMPTS = 10000
admin_routes._login_attempts.clear()


@pytest_asyncio.fixture(scope="session")
async def tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def db(tables):
    async with async_session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def user(db):
    user = User(telegram_id=next_telegram_id(), username="test_user")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest_asyncio.fixture
async def plan(db):
    plan = Plan(
        code=next_plan_code(),
        name="TEST",
        price_cents=1900,
        currency="EUR",
        requests_per_month=300,
        daily_request_limit=50,
        is_active=True,
    )
    db.add(plan)
    await db.commit()
    await db.refresh(plan)
    return plan


@pytest_asyncio.fixture
async def client(tables):
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


@pytest_asyncio.fixture
async def admin_client(client):
    response = await client.post(
        "/api/admin/login",
        json={"username": "admin", "password": "test-admin-pass"},
    )
    assert response.status_code == 200, response.text
    client.admin_csrf = response.json()["csrf_token"]
    return client


async def make_mock_service(handler, settings=None):
    """An OpenClawService whose HTTP client is an httpx MockTransport."""
    settings = settings or get_settings()
    service = OpenClawService(settings)
    await service.aclose()
    service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url=settings.openclaw_gateway_url,
        headers={"Authorization": f"Bearer {settings.openclaw_gateway_token}"},
    )
    return service