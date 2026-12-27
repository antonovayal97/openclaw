"""ClawSaaS FastAPI application entrypoint."""

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI
from sqlalchemy import func, select

from app.api.routes import admin as admin_routes
from app.api.routes import health
from app.api.routes import miniapp as miniapp_routes
from app.api.routes import pay as pay_routes
from app.api.routes import webhooks as webhook_routes
from app.config import Settings, get_settings
from app.database import async_session_factory
from app.models import AdminUser
from app.security import hash_password
from app.services.container import build_core_services
from app.services.openclaw_service import OpenClawService
from app.services.payment_provider import get_payment_provider

logger = logging.getLogger(__name__)


async def _bootstrap_admin(settings: Settings) -> None:
    """Create the initial admin account from env credentials (once)."""
    async with async_session_factory() as db:
        existing = (await db.execute(select(func.count(AdminUser.id)))).scalar() or 0
        if existing:
            return
        if not settings.admin_password:
            logger.warning(
                "ADMIN_PASSWORD is empty; admin account was NOT created. "
                "Set ADMIN_USERNAME/ADMIN_PASSWORD in .env and restart."
            )
            return
        db.add(
            AdminUser(
                username=settings.admin_username,
                password_hash=hash_password(settings.admin_password),
                role="admin",
            )
        )
        await db.commit()
        logger.info("Bootstrap admin account created: %s", settings.admin_username)


@asynccontextmanager
async def lifespan(application: FastAPI):
    settings = get_settings()
    application.state.started_at = datetime.now(timezone.utc)
    application.state.openclaw_service = OpenClawService(settings)

    redis_client = None
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(settings.redis_url)
        await client.ping()
        redis_client = client
        logger.info("Redis connected")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Redis unavailable (%s); continuing without it", exc.__class__.__name__
        )
    application.state.redis = redis_client

    await _bootstrap_admin(settings)

    core = build_core_services(
        settings,
        redis=redis_client,
        openclaw=application.state.openclaw_service,
    )
    application.state.services = core
    application.state.payment_provider = get_payment_provider(settings)
    application.state.subscription_service = core.subscriptions

    logger.info(
        "ClawSaaS backend started (environment=%s, gateway=%s)",
        settings.environment,
        settings.openclaw_gateway_url,
    )
    yield

    if redis_client is not None:
        await redis_client.aclose()
    await application.state.services.aclose()
    logger.info("ClawSaaS backend stopped")


def create_app() -> FastAPI:
    settings = get_settings()
    application = FastAPI(
        title="ClawSaaS API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/api/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )
    application.include_router(health.router)
    application.include_router(admin_routes.router)
    application.include_router(pay_routes.router)
    application.include_router(webhook_routes.router)
    application.include_router(miniapp_routes.router)
    return application


app = create_app()
