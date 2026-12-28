"""Image generation through OpenRouter's Images API.

Fallback for when OpenClaw's built-in ``image_generate`` tool is not available
in the agent session (the tool is hidden when no media provider is resolved,
and in chat sessions it is asynchronous: it returns a task id and delivers the
image through a channel ClawSaaS does not have).

Uses the documented OpenRouter Images endpoint (``POST /api/v1/images``):
https://openrouter.ai/docs/api-reference/images/generate-an-image.
The key comes from ``IMAGE_API_KEY`` (install.sh fills it with the OpenRouter
key), falling back to the existing OpenRouter-backed STT/OCR/video keys so
already-deployed installations keep working without a new env variable.
"""

from __future__ import annotations

import base64
import binascii
import logging
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

# Upper bound for one generated image (matches the chat media limit).
MAX_GENERATED_IMAGE_BYTES = 20 * 1024 * 1024

DEFAULT_IMAGE_MODEL = "google/gemini-3.1-flash-image"
DEFAULT_IMAGE_API_URL = "https://openrouter.ai/api/v1/images"
# Tried after the configured primary when the primary is rejected (400/404)
# or the provider fails (5xx). Mirrors the OpenClaw mediaModels fallbacks.
DEFAULT_IMAGE_FALLBACK_MODELS = (
    "google/gemini-3-pro-image",
    "google/gemini-nano-banana-3",
    "openai/gpt-5.4-image-2",
)

# Signed OpenRouter output URLs live on Google storage (or OpenRouter's own
# domain). Remote downloads are allowed only for these hosts.
_REMOTE_OUTPUT_HOSTS = ("storage.googleapis.com",)
_REMOTE_OUTPUT_SUFFIXES = (".openrouter.ai",)

# HTTP statuses that are worth trying with another model.
_RETRYABLE_MODEL_STATUSES = frozenset({400, 404, 409, 422, 500, 502, 529})


@dataclass
class GeneratedImage:
    """One image produced by the image generator."""

    name: str
    mime: str
    data: bytes

    def to_data_url(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode()}"


@dataclass
class ImageResult:
    """Outcome of a synchronous image generation request."""

    ok: bool
    images: list[GeneratedImage] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    task_id: str | None = None


def _sniff_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def _image_tuple(
    data: bytes, mime: str | None, name: str | None = None
) -> tuple[bytes, str, str]:
    resolved_mime = (mime or "").strip().lower()
    if not resolved_mime or resolved_mime == "application/octet-stream":
        resolved_mime = _sniff_image_mime(data) or "image/png"
    if not resolved_mime.startswith("image/"):
        resolved_mime = _sniff_image_mime(data) or "image/png"
    final_name = name or ""
    if not final_name:
        ext = mimetypes.guess_extension(resolved_mime) or ".png"
        final_name = f"image{ext}"
    return data, resolved_mime, final_name


def _parse_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "unknown error")
        if isinstance(error, str):
            return error
    except ValueError:
        pass
    return f"HTTP {response.status_code}"


def _normalize_model_id(model: str | None) -> str:
    """Normalize a configured image model id for the OpenRouter Images API.

    ``IMAGE_MODEL`` is often copied from the OpenClaw config where refs carry
    the provider prefix (``openrouter/google/...``); the OpenRouter Images API
    expects the bare catalog slug (``google/...``).
    """
    value = (model or "").strip()
    for prefix in ("openrouter/", "openrouter:"):
        if value.startswith(prefix):
            value = value[len(prefix):]
    return value.strip() or DEFAULT_IMAGE_MODEL


def _user_error_for_status(status: int) -> tuple[str, str]:
    if status == 401:
        return "Ключ генерации картинок недействителен.", "config_error"
    if status == 402:
        return "Недостаточно средств на счёте генерации картинок.", "billing"
    if status == 403:
        return "Генерация картинок запрещена для этого ключа.", "forbidden"
    if status == 429:
        return "Слишком много запросов на генерацию. Попробуйте позже.", "rate_limit"
    return "Не удалось сгенерировать картинку. Попробуйте ещё раз позже.", f"http_{status}"


class ImageService:
    """Client for OpenRouter's text-to-image Images API."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.image_timeout_seconds, connect=10.0),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def api_key(self) -> str:
        s = self._settings
        return (
            s.image_api_key
            or s.video_api_key
            or s.ocr_api_key
            or s.stt_api_key
            or ""
        ).strip()

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    @property
    def api_url(self) -> str:
        return (self._settings.image_api_url or "").strip() or DEFAULT_IMAGE_API_URL

    def candidate_models(self) -> list[str]:
        primary = _normalize_model_id(self._settings.image_model)
        models = [primary]
        for fallback in DEFAULT_IMAGE_FALLBACK_MODELS:
            if fallback not in models:
                models.append(fallback)
        return models

    async def generate(self, prompt: str) -> ImageResult:
        """Generate an image from ``prompt``. Never raises."""
        if not self.enabled:
            return ImageResult(
                ok=False,
                error="Генерация картинок не настроена (нет ключа OpenRouter).",
                error_code="disabled",
            )
        prompt = (prompt or "").strip()
        if not prompt:
            return ImageResult(
                ok=False, error="Пустое описание картинки.", error_code="empty_prompt"
            )

        last_result: ImageResult | None = None
        for model in self.candidate_models():
            result = await self._generate_with_model(model, prompt)
            if result.ok:
                return result
            last_result = result
            # Account/key failures affect every model: stop immediately.
            if result.error_code in {
                "config_error",
                "billing",
                "forbidden",
                "rate_limit",
                "timeout",
                "unreachable",
                "bad_json",
            }:
                return result
        return last_result or ImageResult(
            ok=False,
            error="Не удалось сгенерировать картинку. Попробуйте ещё раз позже.",
            error_code="generation_failed",
        )

    async def _generate_with_model(
        self, model: str, prompt: str
    ) -> ImageResult:
        payload: dict = {"model": model, "prompt": prompt}
        if self._settings.image_aspect_ratio:
            payload["aspect_ratio"] = self._settings.image_aspect_ratio.strip()
        if self._settings.image_resolution:
            payload["resolution"] = self._settings.image_resolution.strip()

        try:
            response = await self._client.post(
                self.api_url,
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            logger.warning("Image generation request for %s timed out", model)
            return ImageResult(
                ok=False,
                error="Генерация картинки заняла слишком много времени.",
                error_code="timeout",
            )
        except httpx.HTTPError as exc:
            logger.error(
                "Image service unreachable (%s): %s", model, exc.__class__.__name__
            )
            return ImageResult(
                ok=False,
                error="Сервис генерации картинок недоступен. Попробуйте позже.",
                error_code="unreachable",
            )

        if response.status_code != 200:
            message = _parse_error(response)
            logger.error(
                "Image API error: model=%s status=%s message=%s",
                model,
                response.status_code,
                message,
            )
            error_text, error_code = _user_error_for_status(response.status_code)
            result = ImageResult(ok=False, error=error_text, error_code=error_code)
            if response.status_code in _RETRYABLE_MODEL_STATUSES:
                # Let generate() try the next candidate model and keep this
                # failure as the final answer if all models fail.
                logger.info(
                    "Image model %s failed with HTTP %s; trying fallback models",
                    model,
                    response.status_code,
                )
            return result

        try:
            data = response.json()
        except ValueError:
            logger.warning(
                "Image API returned non-JSON for model %s: %s",
                model,
                response.text[:300],
            )
            return ImageResult(
                ok=False,
                error="Не удалось сгенерировать картинку. Попробуйте ещё раз позже.",
                error_code="bad_json",
            )

        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            logger.warning(
                "Image API returned no outputs for model %s: %s",
                model,
                str(data)[:500],
            )
            return ImageResult(
                ok=False,
                error="Не удалось сгенерировать картинку. Попробуйте ещё раз позже.",
                error_code="no_output",
            )

        images: list[GeneratedImage] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            loaded = await self._load_image_item(item)
            if loaded is None:
                continue
            raw, mime, name = loaded
            data_bytes, final_mime, final_name = _image_tuple(raw, mime, name)
            images.append(
                GeneratedImage(name=final_name, mime=final_mime, data=data_bytes)
            )
        if not images:
            logger.warning(
                "Image API outputs could not be decoded for model %s: %s",
                model,
                str(data)[:300],
            )
            return ImageResult(
                ok=False,
                error="Не удалось сгенерировать картинку. Попробуйте ещё раз позже.",
                error_code="bad_output",
            )
        return ImageResult(ok=True, images=images)

    async def _load_image_item(
        self, item: dict
    ) -> tuple[bytes, str, str] | None:
        mime = ""
        for key in ("media_type", "mime_type", "mime", "content_type"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                mime = value.split(";", 1)[0].strip().lower()
                break
        name = ""
        for key in ("filename", "name", "file_name"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                name = Path(value).name
                break

        encoded = item.get("b64_json") or item.get("base64")
        if isinstance(encoded, str) and encoded.strip():
            raw = encoded.strip()
            if raw.startswith("data:"):
                header, _, payload = raw.partition(",")
                mime = mime or header[len("data:"):].split(";", 1)[0]
                raw = payload
            try:
                data = base64.b64decode(raw)
            except (binascii.Error, ValueError):
                logger.warning("Image API returned invalid base64 image data")
                return None
            if not data or len(data) > MAX_GENERATED_IMAGE_BYTES:
                return None
            return data, mime, name

        url = item.get("url")
        if isinstance(url, str) and url.startswith("https://"):
            return await self._download_image(url, mime, name)
        return None

    async def _download_image(
        self, url: str, mime: str, name: str
    ) -> tuple[bytes, str, str] | None:
        parsed = httpx.URL(url)
        host = parsed.host.lower()
        allowed = host in _REMOTE_OUTPUT_HOSTS or any(
            host.endswith(suffix) for suffix in _REMOTE_OUTPUT_SUFFIXES
        )
        if parsed.scheme != "https" or not allowed:
            logger.warning("Refusing untrusted generated image URL: %s", url[:200])
            return None
        try:
            response = await self._client.get(url, follow_redirects=False)
        except httpx.HTTPError as exc:
            logger.warning(
                "Generated image download failed: %s", exc.__class__.__name__
            )
            return None
        if response.status_code != 200:
            logger.warning(
                "Generated image download returned HTTP %s", response.status_code
            )
            return None
        data = response.content
        if not data or len(data) > MAX_GENERATED_IMAGE_BYTES:
            return None
        content_type = (
            response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        )
        return data, mime or content_type, name