"""Multiple chat threads per user: API, history isolation, sessions, media."""

import base64
import json
from urllib.parse import urlparse

import httpx

from app.config import get_settings
from app.database import async_session_factory
from app.models import User
from app.services.media_service import MediaService
from app.services.memory_service import MemoryService
from tests.conftest import make_mock_service
from tests.helpers import next_telegram_id
from tests.test_miniapp import _assert_ok, auth_headers


async def test_miniapp_chats_crud_and_history_isolation(client, db):
    tid = next_telegram_id()
    user = User(telegram_id=tid, username="chats_user")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    headers = auth_headers(tid, "chats_user")

    resp = await client.get("/api/miniapp/chats", headers=headers)
    assert resp.status_code == 200, resp.text
    chats = resp.json()["chats"]
    assert len(chats) == 1
    default_id = chats[0]["id"]

    resp = await client.post(
        "/api/miniapp/chats", json={"title": "Работа"}, headers=headers
    )
    body = _assert_ok(resp)
    work = body["chat"]
    assert work["title"] == "Работа"

    async with async_session_factory() as session:
        memory = MemoryService()
        await memory.save_message(
            session, user.id, "user", "в первом", chat_id=default_id
        )
        await memory.save_message(
            session, user.id, "user", "во втором", chat_id=work["id"]
        )

    resp = await client.get(
        f"/api/miniapp/history?chat_id={default_id}", headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert [m["content"] for m in resp.json()["messages"]] == ["в первом"]

    resp = await client.get(
        f"/api/miniapp/history?chat_id={work['id']}", headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert [m["content"] for m in resp.json()["messages"]] == ["во втором"]

    resp = await client.patch(
        f"/api/miniapp/chats/{work['id']}",
        json={"title": "Проект"},
        headers=headers,
    )
    body = _assert_ok(resp)
    assert body["chat"]["title"] == "Проект"

    resp = await client.post(
        f"/api/miniapp/history/clear?chat_id={work['id']}", headers=headers
    )
    body = _assert_ok(resp)
    assert body["deleted"] == 1

    resp = await client.get(
        f"/api/miniapp/history?chat_id={work['id']}", headers=headers
    )
    assert resp.json()["messages"] == []
    resp = await client.get(
        f"/api/miniapp/history?chat_id={default_id}", headers=headers
    )
    assert [m["content"] for m in resp.json()["messages"]] == ["в первом"]

    resp = await client.delete(
        f"/api/miniapp/chats/{work['id']}", headers=headers
    )
    body = _assert_ok(resp)
    assert all(c["id"] != work["id"] for c in body["chats"])

    resp = await client.get(
        "/api/miniapp/history?chat_id=00000000-0000-0000-0000-000000000000",
        headers=headers,
    )
    assert resp.status_code == 404


async def test_miniapp_chat_unknown_chat_returns_404(client):
    tid = next_telegram_id()
    resp = await client.post(
        "/api/miniapp/chat",
        json={
            "text": "привет",
            "chat_id": "00000000-0000-0000-0000-000000000000",
        },
        headers=auth_headers(tid, "unknown_chat"),
    )
    assert resp.status_code == 404, resp.text


async def test_miniapp_history_clear_all_removes_chats(client, db):
    tid = next_telegram_id()
    user = User(telegram_id=tid, username="clear_all_chats")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    headers = auth_headers(tid, "clear_all_chats")

    resp = await client.post(
        "/api/miniapp/chats", json={"title": "Второй"}, headers=headers
    )
    _assert_ok(resp)
    async with async_session_factory() as session:
        memory = MemoryService()
        await memory.save_message(session, user.id, "user", "привет")

    resp = await client.post("/api/miniapp/history/clear", headers=headers)
    _assert_ok(resp)

    resp = await client.get("/api/miniapp/chats", headers=headers)
    chats = resp.json()["chats"]
    assert len(chats) == 1
    resp = await client.get(
        f"/api/miniapp/history?chat_id={chats[0]['id']}", headers=headers
    )
    assert resp.json()["messages"] == []


async def test_chat_sessions_are_isolated_and_rotated(db, user):
    memory = MemoryService()
    chat1 = await memory.create_chat(db, user.id, "Первый")
    chat2 = await memory.create_chat(db, user.id, "Второй")
    captured: list[str] = []

    def handler(request):
        captured.append(json.loads(request.content)["user"])
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    service = await make_mock_service(handler)
    await service.send_message(db, user, "a", chat=chat1)
    await service.send_message(db, user, "b", chat=chat2)

    assert captured[0] != captured[1]
    assert chat1.session_key and chat2.session_key
    assert chat1.session_key.startswith(
        f"clawsaas-u{user.id.hex}-c{chat1.id.hex}-"
    )
    assert chat2.session_key.startswith(
        f"clawsaas-u{user.id.hex}-c{chat2.id.hex}-"
    )

    old_key1 = chat1.session_key
    key2 = chat2.session_key
    new_key1 = await service.reset_chat_session(db, user, chat1)
    assert new_key1 != old_key1
    assert chat2.session_key == key2

    await service.send_message(db, user, "c", chat=chat1)
    assert captured[2] == chat1.session_key
    await service.aclose()


async def test_default_chat_auto_title(db, user):
    memory = MemoryService()
    await memory.save_message(
        db, user.id, "user", "Первое сообщение\nвторая строка"
    )
    chats = await memory.list_chats(db, user.id)
    assert len(chats) == 1
    assert chats[0].title == "Первое сообщение"

    await memory.save_message(db, user.id, "user", "Другое сообщение")
    chats = await memory.list_chats(db, user.id)
    assert len(chats) == 1
    assert chats[0].title == "Первое сообщение"


async def test_delete_chat_removes_only_its_media(db, user):
    settings = get_settings()
    media = MediaService(settings)
    memory = MemoryService(media)
    chat1 = await memory.create_chat(db, user.id, "Первый")
    chat2 = await memory.create_chat(db, user.id, "Второй")
    image_bytes = b"\x89PNG\r\n\x1a\nfake-image"
    data_url = "data:image/png;base64," + base64.b64encode(image_bytes).decode()

    await memory.save_message(
        db, user.id, "user", "фото 1", chat_id=chat1.id, images=[data_url]
    )
    await memory.save_message(
        db, user.id, "user", "фото 2", chat_id=chat2.id, images=[data_url]
    )
    history1 = await memory.get_history(db, user.id, chat_id=chat1.id)
    history2 = await memory.get_history(db, user.id, chat_id=chat2.id)
    filename1 = urlparse(history1[0].images[0]).path.rsplit("/", 1)[-1]
    filename2 = urlparse(history2[0].images[0]).path.rsplit("/", 1)[-1]
    assert filename1 != filename2

    await memory.delete_chat(db, user.id, chat1.id)

    user_dir = media.root / str(user.id)
    assert not (user_dir / filename1).exists()
    assert (user_dir / filename2).exists()
