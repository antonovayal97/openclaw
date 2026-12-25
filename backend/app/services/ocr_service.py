"""OCR for scanned PDF pages.

Uses any OpenAI-compatible chat-completions endpoint with vision support
(OpenRouter by default, reusing the OpenRouter key). The feature is disabled
when ``OCR_API_KEY`` is empty — scanned PDFs without a text layer are then
reported as unsupported instead of failing silently.

The service never raises: network/HTTP/parse failures are returned as
``OcrResult(ok=False, ...)`` so the bot can show a friendly message.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

# The prompt asks for verbatim text so the extracted content can be handed to
# the agent as a normal document. Empty pages legitimately return no text.
OCR_PROMPT = (
    "Extract all text from this image verbatim. Preserve line breaks, "
    "paragraphs and table structure as plain text. Return only the extracted "
    "text without commentary. If the image contains no text, return an empty "
    "response."
)


@dataclass
class OcrResult:
    """Outcome of one OCR request."""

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


def _extract_content(payload: dict) -> str:
    """Read ``choices[0].message.content`` (string or list of parts)."""
    choices = payload.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") in ("text", "output_text") or "text" in part:
                    parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return ""


class OcrService:
    """Client for an OpenAI-compatible vision endpoint used as OCR."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.ocr_timeout_seconds, connect=10.0),
            headers={"Authorization": f"Bearer {settings.ocr_api_key}"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def enabled(self) -> bool:
        return bool(self._settings.ocr_api_key)

    async def ocr_image(
        self, image: bytes, mime_type: str = "image/png"
    ) -> OcrResult:
        """Recognize text in an image; returns OcrResult with text or error."""
        if not self.enabled:
            return OcrResult(
                ok=False, error="OCR is not configured", error_code="disabled"
            )
        if not image:
            return OcrResult(ok=False, error="Empty image", error_code="empty_image")

        data_url = f"data:{mime_type};base64,{base64.b64encode(image).decode()}"
        payload = {
            "model": self._settings.ocr_model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": OCR_PROMPT},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
        }

        try:
            response = await self._client.post(self._settings.ocr_api_url, json=payload)
        except httpx.TimeoutException:
            logger.warning("OCR request timed out")
            return OcrResult(ok=False, error="OCR timed out", error_code="timeout")
        except httpx.HTTPError as exc:
            logger.error("OCR service unreachable: %s", exc.__class__.__name__)
            return OcrResult(
                ok=False,
                error="OCR service unavailable",
                error_code="unreachable",
            )

        if response.status_code != 200:
            error_message = _parse_error(response)
            logger.error(
                "OCR error: status=%s message=%s", response.status_code, error_message
            )
            return OcrResult(
                ok=False,
                error=error_message,
                error_code=f"http_{response.status_code}",
            )

        try:
            data = response.json()
        except ValueError:
            logger.error("OCR returned a non-JSON response")
            return OcrResult(
                ok=False,
                error="invalid response from OCR service",
                error_code="bad_response",
            )

        return OcrResult(ok=True, text=_extract_content(data).strip())
