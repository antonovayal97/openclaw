"""Synchronous image generation through the Gateway tool API.

OpenClaw's ``image_generate`` tool is asynchronous inside chat sessions and
delivers media through a channel that ClawSaaS does not have, so explicit
image requests go through ``POST /tools/invoke`` instead. These tests cover
the request shape, output parsing, workspace confinement, and the fallback
signal for Gateways without the tool endpoint.
"""

import base64
import json
from pathlib import Path

import httpx

from app.config import get_settings
from app.models import User
from app.services.agent_provisioner import AgentProvisioner
from app.services.image_service import ImageService
from tests.conftest import make_mock_service
from tests.helpers import next_telegram_id
from app.utils.image_text import extract_image_prompt, looks_like_image_request

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-png-data"


def _settings(tmp_path: Path):
    return get_settings().model_copy(
        update={
            "openclaw_state_dir": str(tmp_path / "state"),
            "openclaw_config_path": str(tmp_path / "state" / "openclaw.json"),
            "openclaw_workspace_dir": str(tmp_path / "state" / "workspace"),
            "image_api_key": "",
            "video_api_key": "",
            "ocr_api_key": "",
            "stt_api_key": "",
            "image_model": "google/gemini-3.1-flash-image",
        }
    )


def _write_config(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_image_request_detection():
    assert looks_like_image_request("Сгенерируй картинку: кот-астронавт")
    assert looks_like_image_request("нарисуй кота")
    assert looks_like_image_request("можешь нарисовать замок?")
    assert looks_like_image_request("generate an image of a cat")
    assert not looks_like_image_request("какие бывают картинки?")
    assert not looks_like_image_request("как сгенерировать картинку в нейросети?")
    assert not looks_like_image_request("расскажи про генерацию изображений")
    assert not looks_like_image_request("сделай план на день")


def test_extract_image_prompt_strips_trigger():
    assert (
        extract_image_prompt("Сгенерируй картинку: кот-астронавт на Луне")
        == "кот-астронавт на Луне"
    )
    assert extract_image_prompt("нарисуй кота") == "кота"
    assert extract_image_prompt("Нарисуй мне замок в горах") == "замок в горах"
    assert extract_image_prompt("можешь нарисовать кота?") == "кота?"
    assert extract_image_prompt("generate an image of a cat") == "a cat"


async def test_generate_image_invokes_tool_and_loads_workspace_output(db, tmp_path):
    settings = _settings(tmp_path)
    provisioner = AgentProvisioner(settings)
    _write_config(Path(settings.openclaw_config_file), {"agents": {"defaults": {}}})
    user = User(telegram_id=next_telegram_id(), username="drawer")
    db.add(user)
    await db.commit()

    captured = {}
    workspace = provisioner.workspace_dir(user)

    def handler(request):
        body = json.loads(request.content)
        captured["path"] = request.url.path
        captured["body"] = body
        workspace.mkdir(parents=True, exist_ok=True)
        image_path = workspace / "generated.png"
        image_path.write_bytes(PNG_BYTES)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "content": [{"type": "text", "text": "saved"}],
                    "details": {
                        "outputs": [
                            {
                                "path": str(image_path),
                                "mimeType": "image/png",
                                "size": len(PNG_BYTES),
                            }
                        ]
                    },
                },
            },
        )

    service = await make_mock_service(handler, settings=settings)
    result = await service.generate_image(user, prompt="кот на Луне")

    assert result.ok
    assert len(result.images) == 1
    image = result.images[0]
    assert image.mime == "image/png"
    assert image.data == PNG_BYTES
    assert image.to_data_url().startswith("data:image/png;base64,")
    assert captured["path"] == "/tools/invoke"
    assert captured["body"]["tool"] == "image_generate"
    assert captured["body"]["args"] == {
        "action": "generate",
        "prompt": "кот на Луне",
    }
    assert captured["body"]["agentId"] == provisioner.agent_id(user)
    await service.aclose()


async def test_generate_image_refuses_file_outside_workspace(db, tmp_path):
    settings = _settings(tmp_path)
    _write_config(Path(settings.openclaw_config_file), {"agents": {"defaults": {}}})
    user = User(telegram_id=next_telegram_id(), username="outside")
    db.add(user)
    await db.commit()

    outside = tmp_path / "secret.png"
    outside.write_bytes(PNG_BYTES)

    def handler(request):
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "details": {
                        "outputs": [{"path": str(outside), "mimeType": "image/png"}]
                    }
                },
            },
        )

    service = await make_mock_service(handler, settings=settings)
    result = await service.generate_image(user, prompt="кот")

    assert not result.ok
    assert result.images == []
    assert result.error_code == "generation_failed"
    await service.aclose()


async def test_generate_image_reports_tool_unavailable(db, tmp_path):
    settings = _settings(tmp_path)
    _write_config(Path(settings.openclaw_config_file), {"agents": {"defaults": {}}})
    user = User(telegram_id=next_telegram_id(), username="legacy")
    db.add(user)
    await db.commit()

    def handler(request):
        return httpx.Response(404, json={"error": {"message": "Tool not found"}})

    service = await make_mock_service(handler, settings=settings)
    result = await service.generate_image(user, prompt="кот")

    assert not result.ok
    assert result.error_code == "tool_unavailable"
    await service.aclose()


async def test_image_service_generates_from_b64(tmp_path):
    settings = _settings(tmp_path).model_copy(
        update={"image_api_key": "sk-or-test-key"}
    )
    captured = {}

    def handler(request):
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "created": 1,
                "data": [
                    {
                        "b64_json": base64.b64encode(PNG_BYTES).decode(),
                        "media_type": "image/png",
                    }
                ],
            },
        )

    service = ImageService(settings)
    await service.aclose()
    service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    result = await service.generate("кот на Луне")

    assert result.ok
    assert len(result.images) == 1
    image = result.images[0]
    assert image.mime == "image/png"
    assert image.data == PNG_BYTES
    assert image.to_data_url().startswith("data:image/png;base64,")
    assert captured["auth"] == "Bearer sk-or-test-key"
    assert captured["body"]["prompt"] == "кот на Луне"
    assert captured["body"]["model"] == "google/gemini-3.1-flash-image"
    assert "response_format" not in captured["body"]
    await service.aclose()


async def test_image_service_normalizes_provider_prefix(tmp_path):
    settings = _settings(tmp_path).model_copy(
        update={
            "image_api_key": "sk-or-test-key",
            "image_model": "openrouter/google/gemini-3-pro-image",
        }
    )
    service = ImageService(settings)
    await service.aclose()
    assert service.candidate_models()[0] == "google/gemini-3-pro-image"


async def test_image_service_retries_next_model_on_400(tmp_path):
    settings = _settings(tmp_path).model_copy(
        update={"image_api_key": "sk-or-test-key"}
    )
    seen_models = []

    def handler(request):
        body = json.loads(request.content)
        seen_models.append(body["model"])
        if body["model"] == "google/gemini-3.1-flash-image":
            return httpx.Response(
                400, json={"error": {"message": "model not supported"}}
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": base64.b64encode(PNG_BYTES).decode(),
                        "media_type": "image/png",
                    }
                ]
            },
        )

    service = ImageService(settings)
    await service.aclose()
    service._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await service.generate("кот")

    assert result.ok
    assert seen_models == [
        "google/gemini-3.1-flash-image",
        "google/gemini-3-pro-image",
    ]
    await service.aclose()


async def test_image_service_stops_on_billing_error(tmp_path):
    settings = _settings(tmp_path).model_copy(
        update={"image_api_key": "sk-or-test-key"}
    )
    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        return httpx.Response(402, json={"error": {"message": "no credits"}})

    service = ImageService(settings)
    await service.aclose()
    service._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await service.generate("кот")

    assert not result.ok
    assert result.error_code == "billing"
    assert calls["count"] == 1
    await service.aclose()


async def test_generate_image_falls_back_to_openrouter(db, tmp_path):
    settings = _settings(tmp_path).model_copy(
        update={"image_api_key": "sk-or-test-key"}
    )
    _write_config(Path(settings.openclaw_config_file), {"agents": {"defaults": {}}})
    user = User(telegram_id=next_telegram_id(), username="fallback")
    db.add(user)
    await db.commit()

    called = {"gateway": 0, "openrouter": 0}

    def gateway_handler(request):
        called["gateway"] += 1
        return httpx.Response(404, json={"error": {"message": "Tool not found"}})

    def image_handler(request):
        called["openrouter"] += 1
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": base64.b64encode(PNG_BYTES).decode(),
                        "media_type": "image/png",
                    }
                ]
            },
        )

    service = await make_mock_service(gateway_handler, settings=settings)
    fallback = ImageService(settings)
    await fallback.aclose()
    fallback._client = httpx.AsyncClient(
        transport=httpx.MockTransport(image_handler)
    )
    await service._image_fallback.aclose()
    service._image_fallback = fallback

    result = await service.generate_image(user, prompt="кот")

    assert result.ok
    assert len(result.images) == 1
    assert result.images[0].data == PNG_BYTES
    assert called == {"gateway": 1, "openrouter": 1}
    await service.aclose()