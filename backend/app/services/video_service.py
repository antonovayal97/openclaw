"""Video generation through OpenRouter's asynchronous Videos API.

Uses the dedicated OpenRouter Video Generation API (``POST /api/v1/videos``,
poll the returned ``polling_url``, download ``unsigned_urls[0]``) with the
``heygen/heygen-video-1`` model by default. The feature is disabled when
``VIDEO_API_KEY`` is empty — the bot then reports video generation as
unavailable instead of failing silently.

The service never raises: network/HTTP/parse failures are returned as
``VideoResult(ok=False, ...)`` so the bot can show a friendly message.

Contract verified against the OpenRouter Video Generation API docs:
https://openrouter.ai/docs/api-reference/video-generation
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

# Job statuses that end polling without a video.
TERMINAL_FAILURE_STATUSES = frozenset({"failed", "cancelled", "expired"})


@dataclass
class VideoResult:
    """Outcome of one video generation request."""

    ok: bool
    data: bytes = b""
    mime_type: str = "video/mp4"
    error: str | None = None
    error_code: str | None = None
    cost: float | None = None
    job_id: str | None = None


def _parse_error(response: httpx.Response) -> str:
    """Extract a human-readable message from an OpenRouter error body."""
    try:
        payload = response.json()
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "unknown error")
        if isinstance(error, str):
            return error
    except ValueError:
        pass
    return f"HTTP {response.status_code}"


def _is_video_api_url(url: str, api_url: str) -> bool:
    """True when ``url`` points at the configured OpenRouter Videos API.

    The API returns absolute polling and download URLs. Only URLs on the
    configured origin under ``/api/v1/videos/`` are followed, so a malformed
    or unexpected response cannot redirect the bearer token elsewhere.
    """
    try:
        target = urlsplit(url)
        base = urlsplit(api_url)
    except ValueError:
        return False
    if target.scheme != base.scheme or target.netloc != base.netloc:
        return False
    prefix = base.path.rstrip("/") + "/"
    return target.path.startswith(prefix)


def duration_bounds(settings: Settings) -> tuple[int, int]:
    """Return the allowed (min, max) clip length in seconds."""
    min_duration = max(1, settings.video_min_duration)
    max_duration = max(min_duration, settings.video_max_duration)
    return min_duration, max_duration


class VideoService:
    """Client for OpenRouter's asynchronous Video Generation API."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.video_timeout_seconds, connect=10.0),
            headers={"Authorization": f"Bearer {settings.video_api_key}"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def enabled(self) -> bool:
        return bool(self._settings.video_api_key)

    async def generate(
        self,
        prompt: str,
        *,
        duration: int | None = None,
        resolution: str | None = None,
        aspect_ratio: str | None = None,
        seed: int | None = None,
        first_frame_url: str | None = None,
    ) -> VideoResult:
        """Generate a video from ``prompt``; returns VideoResult.

        Submits the job, polls until it reaches a terminal status and downloads
        the first output. Never raises: failures are reported via ``ok=False``.
        """
        if not self.enabled:
            return VideoResult(
                ok=False, error="Video generation is not configured", error_code="disabled"
            )
        prompt = (prompt or "").strip()
        if not prompt:
            return VideoResult(
                ok=False, error="Empty prompt", error_code="empty_prompt"
            )

        min_duration, max_duration = duration_bounds(self._settings)
        if duration is None:
            effective_duration = min(
                max(self._settings.video_duration, min_duration), max_duration
            )
        else:
            if duration < min_duration:
                return VideoResult(
                    ok=False,
                    error=(
                        f"Video duration {duration}s is below the minimum of "
                        f"{min_duration}s"
                    ),
                    error_code="invalid_duration",
                )
            if duration > max_duration:
                return VideoResult(
                    ok=False,
                    error=(
                        f"Video duration {duration}s exceeds the limit of "
                        f"{max_duration}s"
                    ),
                    error_code="duration_exceeded",
                )
            effective_duration = duration

        payload: dict = {
            "model": self._settings.video_model,
            "prompt": prompt,
            "duration": effective_duration,
            "resolution": resolution or self._settings.video_resolution,
            "aspect_ratio": aspect_ratio or self._settings.video_aspect_ratio,
        }
        if seed is not None:
            payload["seed"] = seed
        if first_frame_url:
            payload["frame_images"] = [
                {
                    "type": "image_url",
                    "image_url": {"url": first_frame_url},
                    "frame_type": "first_frame",
                }
            ]

        # Step 1: submit the job.
        try:
            response = await self._client.post(
                self._settings.video_api_url, json=payload, follow_redirects=False
            )
        except httpx.TimeoutException:
            logger.warning("Video submission timed out")
            return VideoResult(
                ok=False, error="video submission timed out", error_code="timeout"
            )
        except httpx.HTTPError as exc:
            logger.error("Video service unreachable: %s", exc.__class__.__name__)
            return VideoResult(
                ok=False,
                error="video service unavailable",
                error_code="unreachable",
            )

        if response.status_code not in (200, 201, 202):
            error_message = _parse_error(response)
            logger.error(
                "Video submit error: status=%s message=%s",
                response.status_code,
                error_message,
            )
            return VideoResult(
                ok=False,
                error=error_message,
                error_code=f"http_{response.status_code}",
            )

        try:
            job = response.json()
        except ValueError:
            logger.error("Video service returned a non-JSON submit response")
            return VideoResult(
                ok=False,
                error="invalid response from video service",
                error_code="bad_response",
            )

        job_id = str(job.get("id") or "")
        polling_url = str(job.get("polling_url") or "")
        if not job_id or not polling_url:
            logger.error("Video submit response is missing id/polling_url")
            return VideoResult(
                ok=False,
                error="invalid response from video service",
                error_code="bad_response",
            )
        if not _is_video_api_url(polling_url, self._settings.video_api_url):
            logger.error("Video service returned an unexpected polling URL")
            return VideoResult(
                ok=False,
                error="invalid response from video service",
                error_code="bad_response",
                job_id=job_id,
            )

        # Step 2: poll until the job reaches a terminal status.
        deadline = time.monotonic() + self._settings.video_max_poll_seconds
        status_payload: dict = {}
        while True:
            if time.monotonic() >= deadline:
                logger.warning("Video job %s timed out while polling", job_id)
                return VideoResult(
                    ok=False,
                    error="video generation timed out",
                    error_code="timeout",
                    job_id=job_id,
                )
            await asyncio.sleep(self._settings.video_poll_interval_seconds)
            try:
                poll_response = await self._client.get(
                    polling_url, follow_redirects=False
                )
            except httpx.TimeoutException:
                logger.warning("Video poll for job %s timed out", job_id)
                continue
            except httpx.HTTPError as exc:
                logger.error(
                    "Video service unreachable while polling: %s",
                    exc.__class__.__name__,
                )
                return VideoResult(
                    ok=False,
                    error="video service unavailable",
                    error_code="unreachable",
                    job_id=job_id,
                )

            if poll_response.status_code == 429:
                # Rate limited: back off and retry until the deadline.
                continue
            if poll_response.status_code != 200:
                error_message = _parse_error(poll_response)
                logger.error(
                    "Video poll error: status=%s message=%s",
                    poll_response.status_code,
                    error_message,
                )
                return VideoResult(
                    ok=False,
                    error=error_message,
                    error_code=f"http_{poll_response.status_code}",
                    job_id=job_id,
                )

            try:
                status_payload = poll_response.json()
            except ValueError:
                logger.error("Video service returned a non-JSON poll response")
                return VideoResult(
                    ok=False,
                    error="invalid response from video service",
                    error_code="bad_response",
                    job_id=job_id,
                )

            status = str(status_payload.get("status") or "")
            if status == "completed":
                break
            if status in TERMINAL_FAILURE_STATUSES:
                error_message = str(
                    status_payload.get("error") or f"generation {status}"
                )
                logger.error(
                    "Video job %s ended with status %s: %s",
                    job_id,
                    status,
                    error_message,
                )
                return VideoResult(
                    ok=False,
                    error=error_message,
                    error_code=status,
                    job_id=job_id,
                )
            # pending / in_progress: keep polling.

        # Step 3: download the first output.
        urls = status_payload.get("unsigned_urls") or []
        content_url = str(urls[0]) if urls else ""
        if not content_url or not _is_video_api_url(
            content_url, self._settings.video_api_url
        ):
            logger.error("Video job %s completed without a usable output URL", job_id)
            return VideoResult(
                ok=False,
                error="video URL missing from response",
                error_code="bad_response",
                job_id=job_id,
            )

        try:
            download = await self._client.get(content_url, follow_redirects=False)
        except httpx.TimeoutException:
            logger.warning("Video download for job %s timed out", job_id)
            return VideoResult(
                ok=False,
                error="video download timed out",
                error_code="timeout",
                job_id=job_id,
            )
        except httpx.HTTPError as exc:
            logger.error(
                "Video service unreachable while downloading: %s",
                exc.__class__.__name__,
            )
            return VideoResult(
                ok=False,
                error="video service unavailable",
                error_code="unreachable",
                job_id=job_id,
            )

        if download.status_code != 200:
            error_message = _parse_error(download)
            logger.error(
                "Video download error: status=%s message=%s",
                download.status_code,
                error_message,
            )
            return VideoResult(
                ok=False,
                error=error_message,
                error_code=f"http_{download.status_code}",
                job_id=job_id,
            )
        if not download.content:
            return VideoResult(
                ok=False,
                error="empty video",
                error_code="empty_video",
                job_id=job_id,
            )

        cost: float | None = None
        usage = status_payload.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("cost"), (int, float)):
            cost = float(usage["cost"])

        mime_type = (
            download.headers.get("content-type", "video/mp4").split(";", 1)[0].strip()
            or "video/mp4"
        )
        return VideoResult(
            ok=True,
            data=download.content,
            mime_type=mime_type,
            cost=cost,
            job_id=job_id,
        )
