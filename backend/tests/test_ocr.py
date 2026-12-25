"""OCR service: vision-model text recognition through an OpenAI-compatible API.

The HTTP client is swapped for an httpx MockTransport (same pattern as
test_stt.py), so no network access is needed.
"""

import json

import httpx

from app.config import Settings
from app.services.ocr_service import OcrService


async def _service(handler, **settings_overrides) -> OcrService:
    settings = Settings(ocr_api_key="test-key", **settings_overrides)
    service = OcrService(settings)
    await service.aclose()
    service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(settings.ocr_timeout_seconds, connect=10.0),
        headers={"Authorization": f"Bearer {settings.ocr_api_key}"},
    )
    return service


# --- success path ----------------------------------------------------------


async def test_ocr_success():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "распознанный текст"}}]}
        )

    service = await _service(handler)
    result = await service.ocr_image(b"png-bytes", "image/png")

    assert result.ok
    assert result.text == "распознанный текст"

    request = captured["request"]
    assert request.headers["Authorization"] == "Bearer test-key"
    payload = json.loads(request.content)
    assert payload["model"] == "openai/gpt-4o-mini"
    content = payload["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_ocr_content_parts_are_joined():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "строка 1\n"},
                                {"type": "text", "text": "строка 2"},
                            ]
                        }
                    }
                ]
            },
        )

    service = await _service(handler)
    result = await service.ocr_image(b"x", "image/png")

    assert result.ok
    assert result.text == "строка 1\nстрока 2"


async def test_empty_page_is_ok_with_empty_text():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "  "}}]})

    service = await _service(handler)
    result = await service.ocr_image(b"x", "image/png")

    assert result.ok
    assert result.text == ""


# --- failure paths ---------------------------------------------------------


async def test_api_error_is_reported_not_raised():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"error": {"message": "Missing Authentication header"}}
        )

    service = await _service(handler)
    result = await service.ocr_image(b"x", "image/png")

    assert not result.ok
    assert result.error_code == "http_401"
    assert "Missing Authentication" in result.error


async def test_timeout_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out")

    service = await _service(handler)
    result = await service.ocr_image(b"x", "image/png")

    assert not result.ok
    assert result.error_code == "timeout"


async def test_unreachable_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    service = await _service(handler)
    result = await service.ocr_image(b"x", "image/png")

    assert not result.ok
    assert result.error_code == "unreachable"


async def test_non_json_response_is_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway error</html>")

    service = await _service(handler)
    result = await service.ocr_image(b"x", "image/png")

    assert not result.ok
    assert result.error_code == "bad_response"


# --- disabled state --------------------------------------------------------


async def test_disabled_without_api_key():
    settings = Settings(ocr_api_key="")
    service = OcrService(settings)

    assert not service.enabled
    result = await service.ocr_image(b"x", "image/png")
    assert not result.ok
    assert result.error_code == "disabled"

    await service.aclose()


async def test_enabled_with_api_key():
    settings = Settings(ocr_api_key="sk-test")
    service = OcrService(settings)

    assert service.enabled
    await service.aclose()


async def test_empty_image_is_rejected():
    service = await _service(
        lambda request: httpx.Response(
            200, json={"choices": [{"message": {"content": "x"}}]}
        )
    )
    result = await service.ocr_image(b"", "image/png")

    assert not result.ok
    assert result.error_code == "empty_image"
