"""Speech-to-text for voice messages.

Uses any OpenAI-compatible ``/audio/transcriptions`` endpoint (OpenRouter,
OpenAI, Groq, self-hosted faster-whisper). The feature is disabled when
``STT_API_KEY`` is empty — the bot then reports voice messages as
unsupported instead of failing.

Telegram delivers voice notes as OGG/Opus and video notes as WebM/Opus;
Whisper-family models accept both, so the bytes are forwarded as-is via
multipart/form-data — the upload format every compatible provider accepts.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

# Upload filename per MIME type. Whisper detects the format from content,
# but some providers sanity-check the extension.
_EXTENSION_BY_MIME = {
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "video/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/webm": "webm",
    "video/webm": "webm",
}


@dataclass
class SttResult:
    """Outcome of one transcription request."""

    ok: bool
    text: str = ""
    error: str | None = None
    error_code: str | None = None


def _parse_error(response: httpx.Response) -> str:
    """Extract a human-readable message from an OpenAI-style error body."""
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


class SttService:
    """Client for an OpenAI-compatible audio transcription endpoint."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.stt_timeout_seconds, connect=10.0),
            headers={"Authorization": f"Bearer {settings.stt_api_key}"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def enabled(self) -> bool:
        return bool(self._settings.stt_api_key)

    async def transcribe(self, audio: bytes, mime_type: str) -> SttResult:
        """Transcribe audio bytes; returns SttResult with text or error.

        Never raises: network/HTTP/parse failures are reported via
        ``ok=False`` so the caller can show a friendly message.
        """
        if not self.enabled:
            return SttResult(
                ok=False, error="STT is not configured", error_code="disabled"
            )
        if not audio:
            return SttResult(ok=False, error="Empty audio", error_code="empty_audio")

        extension = _EXTENSION_BY_MIME.get(mime_type, "ogg")
        form_data: dict[str, str] = {"model": self._settings.stt_model}
        if self._settings.stt_language:
            form_data["language"] = self._settings.stt_language

        try:
            response = await self._client.post(
                self._settings.stt_api_url,
                files={"file": (f"voice.{extension}", audio, mime_type)},
                data=form_data,
            )
        except httpx.TimeoutException:
            logger.warning("STT transcription timed out")
            return SttResult(
                ok=False, error="transcription timed out", error_code="timeout"
            )
        except httpx.HTTPError as exc:
            logger.error(
                "STT service unreachable: %s", exc.__class__.__name__
            )
            return SttResult(
                ok=False,
                error="transcription service unavailable",
                error_code="unreachable",
            )

        if response.status_code != 200:
            error_message = _parse_error(response)
            logger.error(
                "STT error: status=%s message=%s", response.status_code, error_message
            )
            return SttResult(
                ok=False,
                error=error_message,
                error_code=f"http_{response.status_code}",
            )

        try:
            payload = response.json()
        except ValueError:
            logger.error("STT returned a non-JSON response")
            return SttResult(
                ok=False,
                error="invalid response from transcription service",
                error_code="bad_response",
            )

        text = (payload.get("text") or "").strip()
        if not text:
            # Silence, unrecognizable audio, or an empty transcript.
            return SttResult(
                ok=False, error="could not recognize speech", error_code="empty_text"
            )
        return SttResult(ok=True, text=text)