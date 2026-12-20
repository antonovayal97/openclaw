"""User registration, isolation and GDPR deletion tests."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.bot.common import get_or_create_user
from app.config import get_settings
from app.database import async_session_factory
from app.models import AdminUser, User
from app.services.memory_service import MemoryService
from app.services.openclaw_service import OpenClawService
from tests.helpers import next_telegram_id


async def test_registration_creates_user_and_session():
    service = OpenClawService(get_settings())
    services = SimpleNamespace(openclaw=service)
    async with async_session_factory() as db:
        user = await get_or_create_user(db, services, 999001, "new_user", "ru")
        assert user.id is not None
        assert user.ai_session_key is not None
        assert user.ai_session_key.startswith("clawsaas-u")

        # Idempotent: same telegram id -> same user, no duplicate.
        user_again = await get_or_create_user(db, services, 999001, "new_user", "ru")
        assert user_again.id == user.id
    await service.aclose()


async def test_gdpr_deletion_removes_personal_data(db, user):
    memory = MemoryService()
    await memory.save_message(db, user.id, "user", "my secret")
    await memory.set_instructions(db, user, "always be brief")

    result = await memory.delete_all_data(db, user)

    assert result["messages_deleted"] >= 1
    assert user.ai_session_key is None
    assert user.personal_instructions is None
    assert await memory.get_history(db, user.id) == []


async def test_user_data_isolation():
    memory = MemoryService()
    async with async_session_factory() as db:
        u1 = User(telegram_id=next_telegram_id(), username="u1")
        u2 = User(telegram_id=next_telegram_id(), username="u2")
        db.add_all([u1, u2])
        await db.commit()

        await memory.save_message(db, u1.id, "user", "u1 secret")
        await memory.save_message(db, u2.id, "user", "u2 secret")

        h1 = await memory.get_history(db, u1.id)
        h2 = await memory.get_history(db, u2.id)
        assert len(h1) == 1 and h1[0].content == "u1 secret"
        assert len(h2) == 1 and h2[0].content == "u2 secret"


async def test_admin_bootstrap(client):
    async with async_session_factory() as db:
        admin = (await db.execute(select(AdminUser))).scalars().first()
    assert admin is not None
    assert admin.username == "admin"
    assert admin.is_active is True