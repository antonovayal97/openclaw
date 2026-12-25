"""Per-user data isolation: private workspaces, per-user agents, delivery scope."""

import json
from pathlib import Path

import httpx

from app.config import get_settings
from app.models import User
from app.services.agent_provisioner import AgentProvisioner
from tests.conftest import make_mock_service
from tests.helpers import next_telegram_id


def _settings(tmp_path: Path):
    return get_settings().model_copy(
        update={
            "openclaw_state_dir": str(tmp_path / "state"),
            "openclaw_config_path": str(tmp_path / "state" / "openclaw.json"),
            "openclaw_workspace_dir": str(tmp_path / "state" / "workspace"),
        }
    )


def _write_config(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _ok_response():
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


async def test_user_workspaces_are_separate(db, tmp_path):
    settings = _settings(tmp_path)
    provisioner = AgentProvisioner(settings)
    u1 = User(telegram_id=next_telegram_id(), username="w1")
    u2 = User(telegram_id=next_telegram_id(), username="w2")
    db.add_all([u1, u2])
    await db.commit()

    w1 = provisioner.workspace_dir(u1)
    w2 = provisioner.workspace_dir(u2)
    assert w1 != w2
    assert w1.parent == w2.parent == Path(settings.openclaw_workspace_dir) / "users"
    assert provisioner.agent_id(u1) != provisioner.agent_id(u2)


async def test_provisioner_adds_and_removes_agent(db, tmp_path):
    settings = _settings(tmp_path)
    config_path = Path(settings.openclaw_config_file)
    _write_config(config_path, {"agents": {"defaults": {}}})
    provisioner = AgentProvisioner(settings)
    user = User(telegram_id=next_telegram_id(), username="prov")
    db.add(user)
    await db.commit()

    agent_id = provisioner.ensure_agent(user)
    assert agent_id == provisioner.agent_id(user)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    entry = config["agents"]["entries"][agent_id]
    assert entry["workspace"] == str(provisioner.workspace_dir(user))
    assert entry["agentDir"] == str(provisioner.agent_dir(user))
    assert provisioner.workspace_dir(user).is_dir()

    # Idempotent: a second call does not duplicate or rewrite the entry.
    assert provisioner.ensure_agent(user) == agent_id
    assert set(config["agents"]["entries"]) == {"main", agent_id}

    # Deleting removes the config entry and the private workspace.
    (provisioner.workspace_dir(user) / "file.txt").write_text("x")
    assert provisioner.delete_agent(user) is True
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert agent_id not in config["agents"]["entries"]
    assert not provisioner.workspace_dir(user).exists()


async def test_provisioner_sets_multi_agent_ownership(db, tmp_path):
    settings = _settings(tmp_path)
    config_path = Path(settings.openclaw_config_file)
    _write_config(config_path, {"agents": {"defaults": {}}})
    provisioner = AgentProvisioner(settings)
    user = User(telegram_id=next_telegram_id(), username="ownership")
    db.add(user)
    await db.commit()

    assert provisioner.ensure_agent(user) == provisioner.agent_id(user)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    # OpenClaw rejects the hot-reload of a multi-agent roster without
    # agents.ownership="explicit"; the default agent owns ambient work.
    assert config["agents"]["ownership"] == "explicit"
    assert config["agents"]["defaults"]["systemAgent"]["agentId"] == "main"
    assert "main" in config["agents"]["entries"]


async def test_provisioner_preserves_existing_system_agent(db, tmp_path):
    settings = _settings(tmp_path)
    config_path = Path(settings.openclaw_config_file)
    _write_config(
        config_path,
        {"agents": {"defaults": {"systemAgent": {"agentId": "ops"}}}},
    )
    provisioner = AgentProvisioner(settings)
    user = User(telegram_id=next_telegram_id(), username="ops-owner")
    db.add(user)
    await db.commit()

    assert provisioner.ensure_agent(user) == provisioner.agent_id(user)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["agents"]["ownership"] == "explicit"
    assert config["agents"]["defaults"]["systemAgent"]["agentId"] == "ops"
    assert "main" not in config["agents"]["entries"]


async def test_provisioner_handles_json5_config(db, tmp_path):
    settings = _settings(tmp_path)
    config_path = Path(settings.openclaw_config_file)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    # OpenClaw config is JSON5: comments and trailing commas are valid.
    config_path.write_text(
        '{\n  // comment\n  "agents": { "defaults": {}, },\n}\n', encoding="utf-8"
    )
    provisioner = AgentProvisioner(settings)
    user = User(telegram_id=next_telegram_id(), username="json5")
    db.add(user)
    await db.commit()

    assert provisioner.ensure_agent(user) == provisioner.agent_id(user)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert provisioner.agent_id(user) in config["agents"]["entries"]


async def test_provisioner_reconciles_sandbox_flag(db, tmp_path):
    settings = _settings(tmp_path)
    config_path = Path(settings.openclaw_config_file)
    _write_config(config_path, {"agents": {"defaults": {}}})
    user = User(telegram_id=next_telegram_id(), username="sandbox")
    db.add(user)
    await db.commit()

    provisioner = AgentProvisioner(settings)
    agent_id = provisioner.ensure_agent(user)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert "sandbox" not in config["agents"]["entries"][agent_id]

    sandbox_provisioner = AgentProvisioner(
        settings.model_copy(update={"openclaw_agent_sandbox": True})
    )
    assert sandbox_provisioner.ensure_agent(user) == agent_id
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["agents"]["entries"][agent_id]["sandbox"] == {
        "mode": "all",
        "scope": "agent",
        "workspaceAccess": "rw",
    }

    # Turning the flag off removes the managed block again.
    assert provisioner.ensure_agent(user) == agent_id
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert "sandbox" not in config["agents"]["entries"][agent_id]


async def test_send_message_targets_user_agent_and_workspace(db, tmp_path):
    settings = _settings(tmp_path)
    _write_config(Path(settings.openclaw_config_file), {"agents": {"defaults": {}}})
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler, settings=settings)
    user = User(telegram_id=next_telegram_id(), username="agent-user")
    db.add(user)
    await db.commit()
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "привет")

    assert result.ok
    provisioner = AgentProvisioner(settings)
    assert captured["body"]["model"] == f"openclaw/{provisioner.agent_id(user)}"
    sent = captured["body"]["messages"][0]["content"]
    assert str(provisioner.workspace_dir(user)) in sent
    await service.aclose()


async def test_send_message_includes_personal_instructions(db, tmp_path):
    settings = _settings(tmp_path)
    _write_config(Path(settings.openclaw_config_file), {"agents": {"defaults": {}}})
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler, settings=settings)
    user = User(
        telegram_id=next_telegram_id(),
        username="instr",
        personal_instructions="отвечай кратко",
        language_code="ru",
    )
    db.add(user)
    await db.commit()
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "привет")

    assert result.ok
    sent = captured["body"]["messages"][0]["content"]
    assert "отвечай кратко" in sent
    assert "ru" in sent
    await service.aclose()


async def test_send_message_fails_closed_when_provisioning_fails(db, tmp_path):
    settings = _settings(tmp_path)
    # No openclaw.json -> ensure_agent returns None. The shared default agent
    # must NOT be used: its workspace contains every user's files.
    calls = []

    def handler(request):
        calls.append(request)
        return _ok_response()

    service = await make_mock_service(handler, settings=settings)
    user = User(telegram_id=next_telegram_id(), username="fail-closed")
    db.add(user)
    await db.commit()
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "привет")

    assert not result.ok
    assert result.error_code == "isolation_unavailable"
    assert calls == []
    await service.aclose()


async def test_send_message_uses_default_agent_when_per_user_disabled(db, tmp_path):
    settings = _settings(tmp_path).model_copy(
        update={"openclaw_per_user_agents": False}
    )
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _ok_response()

    service = await make_mock_service(handler, settings=settings)
    user = User(telegram_id=next_telegram_id(), username="single-tenant")
    db.add(user)
    await db.commit()
    await service.create_user_session(db, user)

    result = await service.send_message(db, user, "привет")

    assert result.ok
    assert captured["body"]["model"] == settings.openclaw_model
    await service.aclose()


async def test_provisioner_seeds_agents_md(db, tmp_path):
    settings = _settings(tmp_path)
    config_path = Path(settings.openclaw_config_file)
    _write_config(config_path, {"agents": {"defaults": {}}})
    seed_dir = Path(settings.openclaw_workspace_dir)
    seed_dir.mkdir(parents=True, exist_ok=True)
    seed = seed_dir / "AGENTS.md"
    seed.write_text("v1 contract", encoding="utf-8")
    provisioner = AgentProvisioner(settings)
    user = User(telegram_id=next_telegram_id(), username="seed")
    db.add(user)
    await db.commit()

    assert provisioner.ensure_agent(user) == provisioner.agent_id(user)
    target = provisioner.workspace_dir(user) / "AGENTS.md"
    assert target.read_text(encoding="utf-8") == "v1 contract"

    # A repo update is reconciled on the next ensure_agent call.
    seed.write_text("v2 contract", encoding="utf-8")
    assert provisioner.ensure_agent(user) == provisioner.agent_id(user)
    assert target.read_text(encoding="utf-8") == "v2 contract"


async def test_delivery_does_not_cross_user_workspaces(tmp_path):
    from app.bot.handlers.chat import _deliver_referenced_files
    from tests.test_chat_media import _FakeMessage

    user_a = tmp_path / "users" / "a"
    user_b = tmp_path / "users" / "b"
    user_a.mkdir(parents=True)
    user_b.mkdir(parents=True)
    (user_b / "secret.jpg").write_bytes(b"\xff\xd8secret")
    message = _FakeMessage()

    await _deliver_referenced_files(
        message, f"file://{user_b / 'secret.jpg'}", str(user_a), set()
    )

    assert message.photos == []
    assert message.documents == []
