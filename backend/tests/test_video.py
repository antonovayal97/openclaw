"""Video generation service: OpenRouter Videos API (submit -> poll -> download).

The HTTP client is swapped for an httpx MockTransport (same pattern as
test_stt.py), so no network access is needed.
"""

import json
from types import SimpleNamespace

import httpx

from app.bot.handlers.video import _source_photo, _video_prompt
from app.config import Settings
from app.services.video_service import VideoService

SUBMIT_URL = "https://openrouter.ai/api/v1/videos"
POLL_URL = "https://openrouter.ai/api/v1/videos/job-1"
CONTENT_URL = "https://openrouter.ai/api/v1/videos/job-1/content?index=0"


async def _service(handler, **settings_overrides) -> VideoService:
    settings = Settings(
        video_api_key="test-key",
        video_poll_interval_seconds=0,
        **settings_overrides,
    )
    service = VideoService(settings)
    await service.aclose()
    service._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(settings.video_timeout_seconds, connect=10.0),
        headers={"Authorization": f"Bearer {settings.video_api_key}"},
    )
    return service


def _completed_handler(captured: dict | None = None):
    """Handler for a successful submit -> poll -> download sequence."""

    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.setdefault("requests", []).append(request)
        if request.method == "POST" and request.url.path == "/api/v1/videos":
            return httpx.Response(
                202,
                json={
                    "id": "job-1",
                    "polling_url": POLL_URL,
                    "status": "pending",
                },
            )
        if request.method == "GET" and request.url.path == "/api/v1/videos/job-1":
            return httpx.Response(
                200,
                json={
                    "id": "job-1",
                    "status": "completed",
                    "unsigned_urls": [CONTENT_URL],
                    "usage": {"cost": 0.25},
                },
            )
        if request.method == "GET" and request.url.path == "/api/v1/videos/job-1/content":
            return httpx.Response(
                200,
                content=b"mp4-bytes",
                headers={"content-type": "video/mp4"},
            )
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return handler


# --- success path ----------------------------------------------------------


async def test_generate_success():
    captured: dict = {}
    service = await _service(_completed_handler(captured))
    result = await service.generate("кот-астронавт идёт по Луне")

    assert result.ok
    assert result.data == b"mp4-bytes"
    assert result.mime_type == "video/mp4"
    assert result.cost == 0.25
    assert result.job_id == "job-1"

    submit = captured["requests"][0]
    assert submit.headers["Authorization"] == "Bearer test-key"
    payload = json.loads(submit.content)
    assert payload["model"] == "heygen/heygen-video-1"
    assert payload["prompt"] == "кот-астронавт идёт по Луне"
    assert payload["duration"] == 5
    assert payload["resolution"] == "768p"
    assert payload["aspect_ratio"] == "16:9"


async def test_generate_polls_until_completed():
    polls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                202, json={"id": "job-1", "polling_url": POLL_URL}
            )
        if request.url.path == "/api/v1/videos/job-1":
            polls["count"] += 1
            if polls["count"] < 2:
                return httpx.Response(
                    200, json={"id": "job-1", "status": "in_progress"}
                )
            return httpx.Response(
                200,
                json={
                    "id": "job-1",
                    "status": "completed",
                    "unsigned_urls": [CONTENT_URL],
                },
            )
        return httpx.Response(200, content=b"video", headers={"content-type": "video/mp4"})

    service = await _service(handler)
    result = await service.generate("prompt")

    assert result.ok
    assert polls["count"] == 2


async def test_overrides_and_first_frame_are_sent():
    captured: dict = {}
    service = await _service(_completed_handler(captured))
    result = await service.generate(
        "prompt",
        duration=10,
        resolution="1080p",
        aspect_ratio="9:16",
        seed=42,
        first_frame_url="https://example.com/frame.png",
    )

    assert result.ok
    payload = json.loads(captured["requests"][0].content)
    assert payload["duration"] == 10
    assert payload["resolution"] == "1080p"
    assert payload["aspect_ratio"] == "9:16"
    assert payload["seed"] == 42
    assert payload["frame_images"] == [
        {
            "type": "image_url",
            "image_url": {"url": "https://example.com/frame.png"},
            "frame_type": "first_frame",
        }
    ]


# --- failure paths ---------------------------------------------------------


async def test_failed_job_is_reported_not_raised():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                202, json={"id": "job-1", "polling_url": POLL_URL}
            )
        return httpx.Response(
            200,
            json={
                "id": "job-1",
                "status": "failed",
                "error": "Content policy violation",
            },
        )

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "failed"
    assert "Content policy violation" in result.error


async def test_poll_timeout_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                202, json={"id": "job-1", "polling_url": POLL_URL}
            )
        return httpx.Response(200, json={"id": "job-1", "status": "in_progress"})

    service = await _service(handler, video_max_poll_seconds=0)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "timeout"


async def test_submit_http_error_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            402, json={"error": {"message": "Insufficient credits"}}
        )

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "http_402"
    assert "Insufficient credits" in result.error


async def test_submit_timeout_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out")

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "timeout"


async def test_submit_unreachable_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "unreachable"


async def test_unexpected_polling_url_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            202,
            json={
                "id": "job-1",
                "polling_url": "https://evil.example/api/v1/videos/job-1",
            },
        )

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "bad_response"


async def test_missing_output_url_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                202, json={"id": "job-1", "polling_url": POLL_URL}
            )
        return httpx.Response(200, json={"id": "job-1", "status": "completed"})

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "bad_response"


async def test_download_error_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                202, json={"id": "job-1", "polling_url": POLL_URL}
            )
        if request.url.path == "/api/v1/videos/job-1":
            return httpx.Response(
                200,
                json={
                    "id": "job-1",
                    "status": "completed",
                    "unsigned_urls": [CONTENT_URL],
                },
            )
        return httpx.Response(410, json={"error": {"message": "video deleted"}})

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "http_410"


async def test_non_json_submit_response_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, text="<html>gateway error</html>")

    service = await _service(handler)
    result = await service.generate("prompt")

    assert not result.ok
    assert result.error_code == "bad_response"


# --- disabled / input validation -------------------------------------------


async def test_disabled_without_api_key():
    settings = Settings(video_api_key="")
    service = VideoService(settings)

    assert not service.enabled
    result = await service.generate("prompt")
    assert not result.ok
    assert result.error_code == "disabled"

    await service.aclose()


async def test_enabled_with_api_key():
    settings = Settings(video_api_key="sk-test")
    service = VideoService(settings)

    assert service.enabled
    await service.aclose()


async def test_empty_prompt_is_rejected():
    service = await _service(_completed_handler())
    result = await service.generate("   ")

    assert not result.ok
    assert result.error_code == "empty_prompt"


# --- duration limit --------------------------------------------------------


async def test_duration_above_limit_is_rejected():
    captured: dict = {}
    service = await _service(_completed_handler(captured), video_max_duration=10)
    result = await service.generate("prompt", duration=11)

    assert not result.ok
    assert result.error_code == "duration_exceeded"
    assert "10" in result.error
    # Rejected before any HTTP request is made.
    assert "requests" not in captured


async def test_duration_at_limit_is_allowed():
    captured: dict = {}
    service = await _service(_completed_handler(captured), video_max_duration=10)
    result = await service.generate("prompt", duration=10)

    assert result.ok
    payload = json.loads(captured["requests"][0].content)
    assert payload["duration"] == 10


async def test_default_duration_is_clamped_to_max():
    captured: dict = {}
    service = await _service(
        _completed_handler(captured), video_duration=30, video_max_duration=10
    )
    result = await service.generate("prompt")

    assert result.ok
    payload = json.loads(captured["requests"][0].content)
    assert payload["duration"] == 10


async def test_invalid_duration_is_rejected():
    service = await _service(_completed_handler())
    result = await service.generate("prompt", duration=0)

    assert not result.ok
    assert result.error_code == "invalid_duration"


async def test_duration_below_min_is_rejected():
    captured: dict = {}
    service = await _service(_completed_handler(captured), video_min_duration=3)
    result = await service.generate("prompt", duration=2)

    assert not result.ok
    assert result.error_code == "invalid_duration"
    assert "3" in result.error
    # Rejected before any HTTP request is made.
    assert "requests" not in captured


async def test_default_min_duration_matches_heygen_model():
    # heygen/heygen-video-1 supports durations 5-30; a 4 s request would be
    # rejected by OpenRouter with HTTP 400.
    captured: dict = {}
    service = await _service(_completed_handler(captured))
    result = await service.generate("prompt", duration=4)

    assert not result.ok
    assert result.error_code == "invalid_duration"
    assert "5" in result.error
    assert "requests" not in captured


async def test_default_duration_is_clamped_to_min():
    captured: dict = {}
    service = await _service(
        _completed_handler(captured), video_duration=1, video_min_duration=3
    )
    result = await service.generate("prompt")

    assert result.ok
    payload = json.loads(captured["requests"][0].content)
    assert payload["duration"] == 3


# --- /video handler helpers ------------------------------------------------


def test_video_prompt_from_text_and_caption():
    assert _video_prompt(SimpleNamespace(text="/video кот", caption=None)) == "кот"
    assert (
        _video_prompt(SimpleNamespace(text=None, caption="/video@bot кот"))
        == "кот"
    )
    assert _video_prompt(SimpleNamespace(text="/video", caption=None)) == ""
    assert _video_prompt(SimpleNamespace(text=None, caption=None)) == ""


def test_source_photo_prefers_attached_then_reply():
    attached = [SimpleNamespace(file_id="small"), SimpleNamespace(file_id="large")]
    replied = [SimpleNamespace(file_id="reply")]

    assert (
        _source_photo(
            SimpleNamespace(
                photo=attached,
                reply_to_message=SimpleNamespace(photo=replied),
            )
        ).file_id
        == "large"
    )
    assert (
        _source_photo(
            SimpleNamespace(
                photo=[],
                reply_to_message=SimpleNamespace(photo=replied),
            )
        ).file_id
        == "reply"
    )
    assert (
        _source_photo(
            SimpleNamespace(photo=[], reply_to_message=SimpleNamespace(photo=[]))
        )
        is None
    )
    assert _source_photo(SimpleNamespace(photo=[], reply_to_message=None)) is None
