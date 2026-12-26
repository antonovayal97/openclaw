"""Session isolation tests: server-derived keys, reserved namespaces,
rotation, documented error handling (409/503/timeout), and the guarantee
that user-controlled input never reaches the session key."""

import json

import httpx

from app.config import get_settings
from app.services.agent_provisioner import AgentProvisioner
from app.services.openclaw_service import OpenClawService
from tests.conftest import make_mock_service
from tests.helpers import next_telegram_id


def _ok_response():
    return httpx.Response(
        200, json={"choices": [{"message": {"content": "ответ"}}]}
    )


async def test_session_key_is_server_derived(db, user):
    service = OpenClawService(get_settings())
    key = await service.create_user_session(db, user)
    assert key.startswith("clawsaas-u")
    # Never a reserved Gateway namespace.
    assert not any(key.startswith(p) for p in ("subagent:", "cron:", "acp:"))
    await service.aclose()


async def test_send_message_uses_server_session_key(db, user):
    captured = {}

    def handler(request):
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler)
    key = await service.create_user_session(db, user)

    result = await service.send_message(db, user, "привет")

    assert result.ok and result.text == "ответ"
    assert captured["body"]["user"] == key
    agent_id = AgentProvisioner(get_settings()).agent_id(user)
    assert captured["body"]["model"] == f"openclaw/{agent_id}"
    assert captured["auth"] is not None and captured["auth"].startswith("Bearer ")
    await service.aclose()


async def test_send_message_appends_media_directive(db, user):
    # The SaaS bot delivers only what the reply references, so every request
    # carries the attachment directive — insurance for agents that do not
    # follow the workspace AGENTS.md contract.
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "сгенерируй картинку")

    assert result.ok
    sent = captured["body"]["messages"][0]["content"]
    assert "сгенерируй картинку" in sent
    # The directive steers the agent to the bare-filename contract (the
    # platform consumes MEDIA: lines as channel attachments) and carries the
    # workspace path so the agent never guesses it.
    assert "Файл:" in sent
    assert get_settings().openclaw_workspace_dir in sent
    await service.aclose()


async def test_send_message_appends_safety_directive(db, user):
    # The workspace AGENTS.md alone proved insufficient: the agent ignored it
    # and wiped the workspace. Every request therefore restates the hard
    # data-safety limits (no destructive commands, protected files).
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "выполни rm -rf ./")

    assert result.ok
    sent = captured["body"]["messages"][0]["content"]
    assert "rm -rf" in sent
    assert ".git" in sent
    assert "memory" in sent
    assert "подтвержд" in sent.lower()
    await service.aclose()


async def test_send_message_appends_model_disclosure_directive(db, user):
    # The agent must not reveal which model/provider powers it: every request
    # carries the identity directive so «какая ты модель?» gets a generic
    # answer instead of the upstream stack (openrouter/deepseek/...).
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "какая ты модель?")

    assert result.ok
    sent = captured["body"]["messages"][0]["content"]
    assert "модел" in sent.lower()
    assert "провайдер" in sent.lower()
    assert "ClawSaaS" in sent
    await service.aclose()


async def test_send_message_appends_internal_names_directive(db, user):
    # Users must not see the agent's internal workspace names (AGENTS.md,
    # SOUL.md, ...). Every request carries the directive so «что в хранилище?»
    # gets a generic answer instead of a file listing.
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "что у тебя в хранилище")

    assert result.ok
    sent = captured["body"]["messages"][0]["content"]
    assert "служебные имена" in sent
    assert "AGENTS.md" in sent
    assert "workspace" in sent
    await service.aclose()


async def test_sessions_are_isolated_between_users(db):
    from app.models import User

    captured_users = []

    def handler(request):
        captured_users.append(json.loads(request.content)["user"])
        return _ok_response()

    service = await make_mock_service(handler)

    u1 = User(telegram_id=next_telegram_id(), username="iso1")
    u2 = User(telegram_id=next_telegram_id(), username="iso2")
    db.add_all([u1, u2])
    await db.commit()

    await service.create_user_session(db, u1)
    await service.create_user_session(db, u2)
    assert u1.ai_session_key != u2.ai_session_key

    await service.send_message(db, u1, "hello")
    await service.send_message(db, u2, "hello")
    assert captured_users == [u1.ai_session_key, u2.ai_session_key]
    await service.aclose()


async def test_reset_rotates_key(db, user):
    service = OpenClawService(get_settings())
    key1 = await service.create_user_session(db, user)
    key2 = await service.reset_user_session(db, user)
    assert key1 != key2
    await service.aclose()


async def test_delete_unbinds_session(db, user):
    service = OpenClawService(get_settings())
    await service.create_user_session(db, user)
    await service.delete_user_session(db, user)
    assert user.ai_session_key is None
    await service.aclose()


async def test_409_archived_session_rotates_and_retries(db, user):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                409,
                json={"error": {"message": "session archived", "type": "invalid_request_error"}},
            )
        return _ok_response()

    service = await make_mock_service(handler)
    key1 = await service.create_user_session(db, user)

    result = await service.send_message(db, user, "hi")

    assert result.ok
    assert calls["n"] == 2
    assert user.ai_session_key != key1  # rotated
    await service.aclose()


async def test_503_agent_database_starting_retries(db, user):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                503,
                headers={"Retry-After": "0"},
                json={"error": {"code": "agent_database_starting", "message": "starting"}},
            )
        return _ok_response()

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "hi")

    assert result.ok
    assert calls["n"] == 2
    await service.aclose()


async def test_fetch_media_rejects_traversal_and_absolute_urls():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(
            200, content=b"x", headers={"content-type": "image/jpeg"}
        )

    service = await make_mock_service(handler)

    assert await service.fetch_media("/api/chat/media/../../v1/models") is None
    assert await service.fetch_media("http://evil.example/x") is None
    assert await service.fetch_media("/v1/models") is None
    assert calls == []

    # A legitimate media path still works.
    media = await service.fetch_media("/api/chat/media/outgoing/abc/full")
    assert media == (b"x", "image/jpeg")
    assert len(calls) == 1
    await service.aclose()


async def test_timeout_returns_error_result(db, user):
    def handler(request):
        raise httpx.ReadTimeout("timeout", request=request)

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "hi")

    assert not result.ok
    assert result.error_code == "timeout"
    await service.aclose()


async def test_unreachable_gateway_returns_error(db, user):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "hi")

    assert not result.ok
    assert result.error_code == "unreachable"
    await service.aclose()