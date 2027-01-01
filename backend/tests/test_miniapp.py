"""Telegram Mini App API tests."""

import base64
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Subscription, SubscriptionStatus, Task, User
from app.security.telegram_webapp import validate_init_data
from app.services.media_service import MediaService
from app.services.memory_service import MemoryService
from tests.helpers import next_telegram_id


def _bot_token() -> str:
    return get_settings().telegram_bot_token


def make_init_data(bot_token, telegram_id, username="mini_user", auth_date=None, **extra):
    if auth_date is None:
        auth_date = int(time.time())
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(
            {
                "id": telegram_id,
                "first_name": "Test",
                "username": username,
                "language_code": "ru",
            },
            separators=(",", ":"),
        ),
    }
    fields.update({k: str(v) for k, v in extra.items()})
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()
    return urlencode(fields)


def auth_headers(telegram_id, username="mini_user"):
    token = _bot_token()
    return {"X-Telegram-Init-Data": make_init_data(token, telegram_id, username)}


def _rewrite(init_data, key, value=None):
    fields = dict(parse_qsl(init_data))
    if value is None:
        fields.pop(key, None)
    else:
        fields[key] = value
    return urlencode(fields)


def _payload_dict(body, *keys):
    if not isinstance(body, dict):
        raise AssertionError(f"expected a JSON object, got: {body!r}")
    for key in keys:
        value = body.get(key)
        if isinstance(value, dict):
            return value
    return body


def _extract_id(body, *keys):
    nested = _payload_dict(body, *keys)
    if nested.get("id"):
        return str(nested["id"])
    if isinstance(body, dict):
        for key in ("id", "task_id", "reminder_id"):
            if body.get(key):
                return str(body[key])
    raise AssertionError(f"no id found in response: {body!r}")


def _extract_list(body, *keys):
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in (*keys, "items", "data", "results"):
            value = body.get(key)
            if isinstance(value, list):
                return value
    raise AssertionError(f"no list found in response: {body!r}")


def _assert_ok(response):
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict), body
    if "ok" in body:
        assert body["ok"] is True, body
    return body


def test_validate_init_data_valid():
    token = _bot_token()
    auth_date = int(time.time())
    init_data = make_init_data(token, 555001, username="valid_user", auth_date=auth_date)

    parsed = validate_init_data(init_data, token)

    assert parsed is not None
    user = parsed["user"]
    if isinstance(user, str):
        user = json.loads(user)
    assert user["id"] == 555001
    assert user["username"] == "valid_user"
    assert int(parsed["auth_date"]) == auth_date


def test_validate_init_data_invalid_hash():
    token = _bot_token()
    init_data = make_init_data(token, 555002)

    assert validate_init_data(_rewrite(init_data, "hash", "0" * 64), token) is None
    tampered_user = json.dumps({"id": 999}, separators=(",", ":"))
    assert validate_init_data(_rewrite(init_data, "user", tampered_user), token) is None


def test_validate_init_data_expired():
    token = _bot_token()
    expired = make_init_data(token, 555003, auth_date=int(time.time()) - 86400 - 300)
    assert validate_init_data(expired, token) is None

    recent = make_init_data(token, 555003, auth_date=int(time.time()) - 120)
    assert validate_init_data(recent, token, max_age_seconds=60) is None
    assert validate_init_data(recent, token) is not None


def test_validate_init_data_missing_hash():
    token = _bot_token()
    init_data = make_init_data(token, 555004)
    assert validate_init_data(_rewrite(init_data, "hash"), token) is None


def test_validate_init_data_empty_bot_token():
    init_data = make_init_data(_bot_token(), 555005)
    assert validate_init_data(init_data, "") is None
    assert validate_init_data(init_data, "999999:OTHER-TOKEN") is None


def test_validate_init_data_future_auth_date():
    token = _bot_token()
    future = make_init_data(token, 555006, auth_date=int(time.time()) + 2 * 86400)
    assert validate_init_data(future, token) is None


async def test_miniapp_me_without_init_data_returns_401(client):
    resp = await client.get("/api/miniapp/me")
    assert resp.status_code == 401


async def test_miniapp_me_invalid_init_data_returns_401(client):
    init_data = make_init_data(_bot_token(), next_telegram_id())
    bad_hash = _rewrite(init_data, "hash", "0" * 64)

    resp = await client.get(
        "/api/miniapp/me", headers={"X-Telegram-Init-Data": bad_hash}
    )
    assert resp.status_code == 401

    resp = await client.get(
        "/api/miniapp/me", headers={"X-Telegram-Init-Data": "not-valid-init-data"}
    )
    assert resp.status_code == 401


async def test_miniapp_me_creates_user_and_returns_profile(client):
    tid = next_telegram_id()
    resp = await client.get("/api/miniapp/me", headers=auth_headers(tid, "mini_user"))
    assert resp.status_code == 200, resp.text
    body = resp.json()

    user = _payload_dict(body, "user")
    assert int(user.get("telegram_id")) == tid
    assert isinstance(body.get("plans"), list)
    assert isinstance(body.get("usage"), dict)
    assert "features" in body
    assert "limits" in body
    timezones = body.get("timezones")
    assert isinstance(timezones, list)
    timezone_values = {
        item.get("value") for item in timezones if isinstance(item, dict)
    }
    assert {"UTC", "Europe/Moscow", "Asia/Tokyo"} <= timezone_values

    async with async_session_factory() as fresh:
        row = (
            await fresh.execute(select(User).where(User.telegram_id == tid))
        ).scalar_one_or_none()
    assert row is not None
    assert row.username == "mini_user"


async def test_miniapp_me_blocked_user_returns_403(client, db):
    tid = next_telegram_id()
    db.add(User(telegram_id=tid, username="blocked_user", is_blocked=True))
    await db.commit()

    resp = await client.get("/api/miniapp/me", headers=auth_headers(tid, "blocked_user"))
    assert resp.status_code == 403


async def test_miniapp_tasks_crud(client):
    tid = next_telegram_id()
    headers = auth_headers(tid)

    resp = await client.post(
        "/api/miniapp/tasks",
        json={
            "title": "Купить хлеб",
            "priority": "high",
            "due_at_local": "2030-01-02T10:30",
            "goal": "Дом",
        },
        headers=headers,
    )
    body = _assert_ok(resp)
    created = _payload_dict(body, "task")
    if "title" in created:
        assert created["title"] == "Купить хлеб"
    task_id = _extract_id(body, "task")

    resp = await client.get("/api/miniapp/tasks?view=all", headers=headers)
    assert resp.status_code == 200, resp.text
    tasks = _extract_list(resp.json(), "tasks")
    listed = [t for t in tasks if isinstance(t, dict) and str(t.get("id")) == task_id]
    assert listed, tasks
    assert listed[0].get("title") == "Купить хлеб"

    resp = await client.patch(
        f"/api/miniapp/tasks/{task_id}",
        json={
            "title": "Купить молоко",
            "priority": "urgent",
            "due_at_local": "2030-01-03T09:15",
        },
        headers=headers,
    )
    _assert_ok(resp)
    updated = _payload_dict(resp.json(), "task")
    if "title" in updated:
        assert updated["title"] == "Купить молоко"
    async with async_session_factory() as fresh:
        row = (
            await fresh.execute(select(Task).where(Task.id == uuid.UUID(task_id)))
        ).scalar_one()
    assert row.title == "Купить молоко"
    assert row.priority == "urgent"
    assert row.due_at is not None

    resp = await client.patch(
        f"/api/miniapp/tasks/{task_id}",
        json={"due_at_local": ""},
        headers=headers,
    )
    _assert_ok(resp)
    async with async_session_factory() as fresh:
        row = (
            await fresh.execute(select(Task).where(Task.id == uuid.UUID(task_id)))
        ).scalar_one()
    assert row.due_at is None

    resp = await client.post(
        f"/api/miniapp/tasks/{task_id}/priority",
        json={"priority": "urgent"},
        headers=headers,
    )
    _assert_ok(resp)
    async with async_session_factory() as fresh:
        row = (
            await fresh.execute(select(Task).where(Task.id == uuid.UUID(task_id)))
        ).scalar_one()
    assert row.priority in {"low", "medium", "high", "urgent"}
    assert row.priority != "high"

    resp = await client.post(f"/api/miniapp/tasks/{task_id}/complete", headers=headers)
    _assert_ok(resp)
    task_view = _payload_dict(resp.json(), "task")
    if "status" in task_view:
        assert task_view["status"] == "done"
    async with async_session_factory() as fresh:
        row = (
            await fresh.execute(select(Task).where(Task.id == uuid.UUID(task_id)))
        ).scalar_one()
    assert row.status == "done"

    resp = await client.get("/api/miniapp/tasks?view=done", headers=headers)
    assert resp.status_code == 200, resp.text
    done_tasks = _extract_list(resp.json(), "tasks")
    assert any(
        isinstance(t, dict) and str(t.get("id")) == task_id
        for t in done_tasks
    )

    resp = await client.get("/api/miniapp/tasks?view=goals", headers=headers)
    assert resp.status_code == 200, resp.text
    goals = _extract_list(resp.json(), "goals")
    by_goal = {g.get("goal"): g for g in goals if isinstance(g, dict)}
    assert "Дом" in by_goal
    assert by_goal["Дом"].get("total") == 1
    assert by_goal["Дом"].get("done") == 1

    resp = await client.delete(f"/api/miniapp/tasks/{task_id}", headers=headers)
    _assert_ok(resp)
    async with async_session_factory() as fresh:
        row = (
            await fresh.execute(select(Task).where(Task.id == uuid.UUID(task_id)))
        ).scalar_one_or_none()
    assert row is None


async def test_miniapp_reminders_crud(client):
    tid = next_telegram_id()
    headers = auth_headers(tid)

    resp = await client.post(
        "/api/miniapp/reminders",
        json={"text": "Позвонить маме", "due_at_local": "2030-01-02T10:30"},
        headers=headers,
    )
    body = _assert_ok(resp)
    reminder = _payload_dict(body, "reminder")
    if "text" in reminder:
        assert reminder["text"] == "Позвонить маме"
    reminder_id = _extract_id(body, "reminder")

    resp = await client.get("/api/miniapp/reminders", headers=headers)
    assert resp.status_code == 200, resp.text
    reminders = _extract_list(resp.json(), "reminders")
    assert any(
        isinstance(r, dict) and str(r.get("id")) == reminder_id for r in reminders
    )

    resp = await client.delete(f"/api/miniapp/reminders/{reminder_id}", headers=headers)
    _assert_ok(resp)
    resp = await client.get("/api/miniapp/reminders", headers=headers)
    reminders = _extract_list(resp.json(), "reminders")
    assert all(
        not (isinstance(r, dict) and str(r.get("id")) == reminder_id) for r in reminders
    )

    resp = await client.post(
        "/api/miniapp/reminders",
        json={"text": "В прошлом", "due_at_local": "2020-01-01T10:00"},
        headers=headers,
    )
    assert resp.status_code == 400, resp.text


async def test_miniapp_repeating_reminder(client):
    tid = next_telegram_id()
    headers = auth_headers(tid)

    resp = await client.post(
        "/api/miniapp/reminders",
        json={
            "text": "Принять витамины",
            "due_at_local": "2030-01-02T10:30",
            "recurrence": "daily",
        },
        headers=headers,
    )
    body = _assert_ok(resp)
    reminder = _payload_dict(body, "reminder")
    assert reminder.get("recurrence") == "daily"
    reminder_id = _extract_id(body, "reminder")

    resp = await client.get("/api/miniapp/reminders", headers=headers)
    reminders = _extract_list(resp.json(), "reminders")
    stored = [r for r in reminders if str(r.get("id")) == reminder_id]
    assert stored and stored[0].get("recurrence") == "daily"

    # Aliases are canonicalized on the way in.
    resp = await client.post(
        "/api/miniapp/reminders",
        json={
            "text": "Через день",
            "due_at_local": "2030-01-02T10:30",
            "recurrence": "через день",
        },
        headers=headers,
    )
    body = _assert_ok(resp)
    assert _payload_dict(body, "reminder").get("recurrence") == "every:2d"

    # Unknown recurrence rules are rejected.
    resp = await client.post(
        "/api/miniapp/reminders",
        json={
            "text": "Каждый час",
            "due_at_local": "2030-01-02T10:30",
            "recurrence": "каждый час",
        },
        headers=headers,
    )
    assert resp.status_code == 400, resp.text


async def test_miniapp_settings_patch_and_validation(client):
    tid = next_telegram_id()
    headers = auth_headers(tid)

    resp = await client.patch(
        "/api/miniapp/settings",
        json={
            "timezone": "Europe/Moscow",
            "language_code": "ru",
            "digest_enabled": True,
            "digest_frequency": "weekly",
            "digest_hour": 10,
            "personal_instructions": "Кратко",
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    user = _payload_dict(body, "user", "settings")

    expected = {
        "timezone": "Europe/Moscow",
        "language_code": "ru",
        "digest_enabled": True,
        "digest_frequency": "weekly",
        "digest_hour": 10,
        "personal_instructions": "Кратко",
    }
    for key, value in expected.items():
        if key in user:
            assert user[key] == value, (key, user)

    async with async_session_factory() as fresh:
        row = (
            await fresh.execute(select(User).where(User.telegram_id == tid))
        ).scalar_one()
    for key, value in expected.items():
        assert getattr(row, key) == value, key

    for payload in (
        {"timezone": "Mars/Olympus"},
        {"language_code": "zzzzzzzzzzzz"},
        {"digest_hour": 25},
    ):
        resp = await client.patch("/api/miniapp/settings", json=payload, headers=headers)
        assert resp.status_code == 400, (payload, resp.text)


async def test_miniapp_history_clear(client, db):
    tid = next_telegram_id()
    user = User(telegram_id=tid, username="history_user")
    db.add(user)
    await db.commit()
    await db.refresh(user)

    memory = MemoryService()
    await memory.save_message(db, user.id, "user", "привет")
    await memory.save_message(db, user.id, "assistant", "здравствуйте")

    headers = auth_headers(tid, "history_user")

    resp = await client.get("/api/miniapp/history?limit=50", headers=headers)
    assert resp.status_code == 200, resp.text
    history = _extract_list(resp.json(), "messages", "history")
    assert len(history) >= 2

    resp = await client.post("/api/miniapp/history/clear", headers=headers)
    body = _assert_ok(resp)
    deleted = body.get("deleted")
    if deleted is None:
        deleted = body.get("messages_deleted")
    assert deleted is not None and deleted >= 1, body

    resp = await client.get("/api/miniapp/history", headers=headers)
    assert resp.status_code == 200, resp.text
    assert _extract_list(resp.json(), "messages", "history") == []


async def test_miniapp_history_restores_media(client, db):
    tid = next_telegram_id()
    user = User(telegram_id=tid, username="media_user")
    db.add(user)
    await db.commit()
    await db.refresh(user)

    settings = get_settings()
    media = MediaService(settings)
    memory = MemoryService(media)

    image_bytes = b"\x89PNG\r\n\x1a\nfake-image"
    image_data_url = "data:image/png;base64," + base64.b64encode(image_bytes).decode()
    video_bytes = b"\x00\x00\x00\x18ftypmp42fake-video"
    video_data_url = "data:video/mp4;base64," + base64.b64encode(video_bytes).decode()
    file_bytes = b"hello"
    file_data_url = "data:text/plain;base64," + base64.b64encode(file_bytes).decode()

    await memory.save_message(db, user.id, "user", "вот фото", images=[image_data_url])
    await memory.save_message(
        db,
        user.id,
        "assistant",
        "готово",
        images=[image_data_url],
        files=[
            {
                "name": "note.txt",
                "mime": "text/plain",
                "data_url": file_data_url,
                "is_image": False,
            }
        ],
        video=video_data_url,
    )

    headers = auth_headers(tid, "media_user")
    resp = await client.get("/api/miniapp/history?limit=50", headers=headers)
    assert resp.status_code == 200, resp.text
    history = _extract_list(resp.json(), "messages", "history")
    user_msg = next(m for m in history if m["role"] == "user")
    assistant_msg = next(m for m in history if m["role"] == "assistant")

    assert user_msg["images"][0].startswith("/api/miniapp/media/")
    assert assistant_msg["images"][0].startswith("/api/miniapp/media/")
    assert assistant_msg["files"][0]["data_url"].startswith("/api/miniapp/media/")
    assert assistant_msg["video"].startswith("/api/miniapp/media/")

    img_resp = await client.get(user_msg["images"][0])
    assert img_resp.status_code == 200
    assert img_resp.content == image_bytes
    assert img_resp.headers["content-type"].startswith("image/png")

    video_resp = await client.get(assistant_msg["video"])
    assert video_resp.status_code == 200
    assert video_resp.content == video_bytes
    assert video_resp.headers["content-type"].startswith("video/mp4")

    file_resp = await client.get(assistant_msg["files"][0]["data_url"])
    assert file_resp.status_code == 200
    assert file_resp.content == file_bytes
    assert "attachment" in file_resp.headers["content-disposition"]

    bad_sig = user_msg["images"][0].replace("sig=", "sig=0")
    bad_resp = await client.get(bad_sig)
    assert bad_resp.status_code == 404

    resp = await client.post("/api/miniapp/history/clear", headers=headers)
    assert resp.status_code == 200, resp.text
    assert not (media.root / str(user.id)).exists()


async def test_miniapp_subscription_checkout(client, plan):
    tid = next_telegram_id()
    resp = await client.post(
        "/api/miniapp/subscription/checkout",
        json={"plan_code": plan.code},
        headers=auth_headers(tid),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("ok") is True, body
    checkout_url = body.get("checkout_url")
    assert isinstance(checkout_url, str) and checkout_url
    assert plan.code in checkout_url


async def test_miniapp_chat_without_subscription(client):
    tid = next_telegram_id()
    resp = await client.post(
        "/api/miniapp/chat",
        json={"text": "привет"},
        headers=auth_headers(tid),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("ok") is False, body
    assert body.get("error_code") == "no_subscription", body


async def test_miniapp_chat_with_subscription_gateway_unreachable(client, db, plan):
    tid = next_telegram_id()
    user = User(telegram_id=tid, username="sub_user")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    db.add(
        Subscription(
            user_id=user.id,
            plan_id=plan.id,
            status=SubscriptionStatus.ACTIVE.value,
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        )
    )
    await db.commit()

    resp = await client.post(
        "/api/miniapp/chat",
        json={"text": "привет"},
        headers=auth_headers(tid, "sub_user"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("ok") is False, body
    assert isinstance(body.get("error"), str) and body["error"], body


async def test_miniapp_video_without_subscription(client):
    tid = next_telegram_id()
    resp = await client.post(
        "/api/miniapp/video",
        json={"prompt": "кот в космосе"},
        headers=auth_headers(tid),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("ok") is False, body
