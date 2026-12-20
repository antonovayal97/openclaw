"""FastAPI dependency injection helpers."""

from collections.abc import AsyncGenerator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import async_session_factory
from app.services.openclaw_service import OpenClawService


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield a database session per request."""
    async with async_session_factory() as session:
        yield session


def get_openclaw_service(request: Request) -> OpenClawService:
    """Return the shared OpenClaw service instance created at startup."""
    return request.app.state.openclaw_service


def get_app_settings() -> Settings:
    return get_settings()