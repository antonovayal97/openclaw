"""STT service: transcription through an OpenAI-compatible endpoint.

The HTTP client is swapped for an httpx MockTransport (same pattern as
conftest.make_mock_service), so no network access is needed.
"""

import httpx

from app.config import Settings
from app.services.stt_service import SttService


async def _service(handler, **settings_overrides) -> SttService:
    settings = Settings(stt_api_key="test-key", **settings_overrides)
    service = SttService(settings)
    await service.aclose()
    service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(settings.stt_timeout_seconds, connect=10.0),
        headers={"Authorization": f"Bearer {settings.stt_api_key}"},
    )
    return service


# --- success path ----------------------------------------------------------


async def test_transcribe_success():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json={"text": "привет, как дела?"})

    service = await _service(handler)
    result = await service.transcribe(b"ogg-bytes", "audio/ogg")

    assert result.ok
    assert result.text == "привет, как дела?"

    request = captured["request"]
    assert request.headers["Authorization"] == "Bearer test-key"
    body = request.content
    # multipart/form-data with the OpenAI-style contract
    assert b'name="file"' in body
    assert b'filename="voice.ogg"' in body
    assert b"ogg-bytes" in body
    assert b'name="model"' in body
    assert b"openai/whisper-large-v3" in body


async def test_video_note_uses_webm_filename():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json={"text": "ok"})

    service = await _service(handler)
    result = await service.transcribe(b"webm-bytes", "video/webm")

    assert result.ok
    assert b'filename="voice.webm"' in captured["request"].content


async def test_language_hint_sent_when_configured():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json={"text": "ok"})

    service = await _service(handler, stt_language="ru")
    result = await service.transcribe(b"x", "audio/ogg")

    assert result.ok
    assert b'name="language"' in captured["request"].content


async def test_language_omitted_by_default():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json={"text": "ok"})

    service = await _service(handler)
    await service.transcribe(b"x", "audio/ogg")

    assert b'name="language"' not in captured["request"].content


# --- failure paths ---------------------------------------------------------


async def test_api_error_is_reported_not_raised():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"error": {"message": "Missing Authentication header"}}
        )

    service = await _service(handler)
    result = await service.transcribe(b"x", "audio/ogg")

    assert not result.ok
    assert result.error_code == "http_401"
    assert "Missing Authentication" in result.error


async def test_timeout_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out")

    service = await _service(handler)
    result = await service.transcribe(b"x", "audio/ogg")

    assert not result.ok
    assert result.error_code == "timeout"


async def test_unreachable_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    service = await _service(handler)
    result = await service.transcribe(b"x", "audio/ogg")

    assert not result.ok
    assert result.error_code == "unreachable"


async def test_empty_transcript_is_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "   "})

    service = await _service(handler)
    result = await service.transcribe(b"x", "audio/ogg")

    assert not result.ok
    assert result.error_code == "empty_text"


async def test_non_json_response_is_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway error</html>")

    service = await _service(handler)
    result = await service.transcribe(b"x", "audio/ogg")

    assert not result.ok
    assert result.error_code == "bad_response"


# --- disabled state --------------------------------------------------------


async def test_disabled_without_api_key():
    settings = Settings(stt_api_key="")
    service = SttService(settings)

    assert not service.enabled
    result = await service.transcribe(b"x", "audio/ogg")
    assert not result.ok
    assert result.error_code == "disabled"

    await service.aclose()


async def test_enabled_with_api_key():
    settings = Settings(stt_api_key="sk-test")
    service = SttService(settings)

    assert service.enabled
    await service.aclose()


async def test_empty_audio_is_rejected():
    service = await _service(lambda request: httpx.Response(200, json={"text": "x"}))
    result = await service.transcribe(b"", "audio/ogg")

    assert not result.ok
    assert result.error_code == "empty_audio"