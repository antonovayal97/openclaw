"""OpenClaw Gateway integration service.

Integration contract — verified against the official OpenClaw documentation
(docs.openclaw.ai, OpenClaw v2026.12.16). No fabricated endpoints, methods
or CLI commands are used:

* AI engine: the Gateway's official OpenAI-compatible HTTP API, enabled via
  ``gateway.http.endpoints.chatCompletions.enabled: true``. Used endpoints:
  ``POST /v1/chat/completions``, ``GET /v1/models`` and ``GET /health``.
* Auth: ``Authorization: Bearer <OPENCLAW_GATEWAY_TOKEN>``. The token is an
  operator-level secret and lives only in the server-side .env file.
* Session isolation: the ``user`` field of a chat-completions request makes
  the Gateway derive a stable session key, so repeated calls with the same
  ``user`` value continue the same agent session. The key is derived ONLY
  from the internal user id plus a server-side generation counter; user
  input never reaches it. Reserved namespaces (``subagent:``, ``cron:``,
  ``acp:``) are never used.
* Documented error handling:
  - HTTP 409: the session was archived -> rotate the session key and retry.
  - HTTP 503 with code ``agent_database_starting``: retry after
    ``Retry-After`` (bounded).
* The Gateway listens on loopback only and must never be exposed publicly.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.usage import UsageRecord
from app.models.user import User
from app.services.agent_provisioner import AgentProvisioner
from app.utils.reminder_text import (
    build_reminder_directive,
    looks_like_reminder_request,
)
from app.utils.task_text import (
    build_task_directive,
    looks_like_task_request,
)
from app.utils.timeparse import as_utc, get_timezone

logger = logging.getLogger(__name__)

# Session-key prefixes the Gateway rejects with 400 (reserved namespaces).
RESERVED_SESSION_PREFIXES = ("subagent:", "cron:", "acp:")

# Upper bound for media fetched from the Gateway (generated images etc.).
MAX_MEDIA_BYTES = 20 * 1024 * 1024

# The SaaS bot delivers only what the agent's reply references (MEDIA:file://
# lines, file links, gateway media); generated files are invisible to the
# user unless the reply references them. OpenClaw's chat-mode image tool
# assumes automatic platform delivery via a channel — which the HTTP surface
# ClawSaaS uses does not have — so the model describes the image instead of
# referencing it (workspace AGENTS.md alone proved insufficient: it is sent
# every turn and was ignored). Every request therefore carries this directive.
MEDIA_ATTACHMENT_DIRECTIVE = (
    "[Системно (ClawSaaS): строки MEDIA: и одиночные ссылки на файлы в этой "
    "интеграции не доходят до пользователя — их потребляет платформа. Файл "
    "дойдёт только по имени в ТЕКСТЕ твоего ответа: сгенерировал файл "
    "(image_generate и т.п.) — допиши в конце ответа строку вида "
    "«Файл: имя_файла.jpg», где имя точно из результата инструмента "
    "(details.outputs); файл лежит в workspace {workspace}. Строки MEDIA: не "
    "используй. Дослать файл позже нельзя.]"
)

# Per-user workspace isolation directive. Each user has a private workspace
# directory; the agent must not read or write outside it. This is a prompt
# boundary; the hard boundary is the per-user agent (own workspace/agentDir)
# and, when enabled, the OpenClaw per-agent sandbox.
WORKSPACE_ISOLATION_DIRECTIVE = (
    "[Системно (ClawSaaS): твой персональный workspace — {workspace}. "
    "Работай только внутри него: создавай, читай и изменяй файлы только там. "
    "Никогда не читай и не изменяй файлы вне {workspace} (включая другие "
    "каталоги пользователей и ~/.openclaw).]"
)

# Data-safety directive appended to every request. The workspace AGENTS.md
# alone proved insufficient (the agent ignored it and wiped the workspace
# with a destructive command), so the same hard limits are restated on every
# turn, like the media directive above.
SAFETY_DIRECTIVE = (
    "[Системно (ClawSaaS): безопасность данных. НИКОГДА не выполняй "
    "разрушительные команды (rm, rm -rf, rmdir, unlink, truncate, shred, "
    "find -delete, git clean, git reset --hard, mv поверх существующих "
    "файлов, dd, mkfs, chmod -R, chown -R, перезапись через >) без явного "
    "подтверждения пользователя в ЭТОМ ЖЕ сообщении. НИКОГДА не удаляй и не "
    "перезаписывай .git/, memory/, .openclaw/, SOUL.md, USER.md, AGENTS.md, "
    "IDENTITY.md, конфиги и сам workspace. НИКОГДА не запускай rm -rf ./ , "
    "rm -rf * , rm -rf . , rm -rf ~ , rm -rf / . Если просят «удали всё» / "
    "«очисти workspace» — перечисли конкретные файлы и запроси явное "
    "подтверждение; подтверждение из прошлого сообщения не считается. "
    "Удаляй только названные файлы, предварительно сохранив копию в "
    "workspace/.backups/. Не трогай файлы вне workspace. Сомневаешься — не "
    "удаляй, спроси.]"
)

# Identity directive appended to every request: the agent must not disclose
# which model/provider powers it. Without this the agent answers questions
# like «какая ты модель?» with the upstream stack (e.g. openrouter/deepseek/…),
# exposing the provider and model configuration to end users.
MODEL_DISCLOSURE_DIRECTIVE = (
    "[Системно (ClawSaaS): не раскрывай, какая модель, провайдер или версия "
    "тебя обслуживает. На вопросы «какая ты модель», «на чём работаешь», "
    "«кто твой провайдер/разработчик» отвечай обобщённо: ты AI-ассистент "
    "ClawSaaS. Не называй имена моделей (DeepSeek, GPT, Claude, Gemini и "
    "т.п.) и провайдеров (OpenRouter, OpenAI и т.п.), не перечисляй "
    "характеристики конкретной модели.]"
)

# Internal-names directive appended to every request: the agent's workspace
# files and directories are service internals. A reply that lists them (the
# agent used to answer «что в хранилище?» with AGENTS.md, SOUL.md, ...) leaks
# the project structure to end users. The bot also redacts leaked names as a
# safety net, but the agent must not produce them in the first place.
INTERNAL_NAMES_DIRECTIVE = (
    "[Системно (ClawSaaS): не раскрывай пользователю служебные имена и "
    "структуру проекта. Не называй файлы и папки workspace (AGENTS.md, "
    "SOUL.md, USER.md, IDENTITY.md, BOOTSTRAP.md, MEMORY.md, memory/, "
    "skills/, .agents/skills/, .openclaw/), пути к ним и слово workspace. "
    "На вопрос «что у тебя в хранилище / памяти / настройках» отвечай "
    "обобщённо: «есть память, заметки, настройки», без имён файлов и папок. "
    "Если просят показать такой файл — вежливо откажись, не называя его.]"
)

# Timezone directive appended to every request: the agent otherwise has no
# idea of the user's local time and answers time/date questions in UTC (the
# server timezone). The reminder directive below carries the same data, but
# only for reminder requests.
TIMEZONE_DIRECTIVE = (
    "[Системно (ClawSaaS): Часовой пояс пользователя: {tz}. "
    "Текущее локальное время пользователя: {now_local}. "
    "Если пользователь спрашивает время или дату, отвечай в этом часовом "
    "поясе.]"
)


@dataclass
class OpenClawResult:
    """Outcome of a single chat-completions call."""

    ok: bool
    text: str = ""
    images: list[str] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    http_status: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


def _extract_message_text(message: dict) -> str:
    """Extract text from an OpenAI-style message (str or content-parts list)."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
        return "\n".join(p for p in parts if p)
    return ""


def _extract_message_images(message: dict) -> list[str]:
    """Extract inline image references from an OpenAI-style message.

    Returns the ``url`` of every ``image_url`` content part (data URLs or
    http(s) URLs). OpenClaw's chat-completions surface is text-oriented, so
    this is usually empty; it is best-effort support for responses that
    inline generated images instead of silently dropping them.
    """
    content = message.get("content")
    if not isinstance(content, list):
        return []
    images: list[str] = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "image_url":
            continue
        image_url = part.get("image_url")
        url: object = None
        if isinstance(image_url, dict):
            url = image_url.get("url")
        elif isinstance(image_url, str):
            url = image_url
        if isinstance(url, str) and url:
            images.append(url)
    return images


class OpenClawService:
    """Server-side client for the OpenClaw Gateway OpenAI-compatible API."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._provisioner = AgentProvisioner(settings)
        self._client = httpx.AsyncClient(
            base_url=settings.openclaw_gateway_url.rstrip("/"),
            timeout=httpx.Timeout(
                settings.openclaw_timeout_seconds, connect=10.0
            ),
            headers={"Authorization": f"Bearer {settings.openclaw_gateway_token}"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    @staticmethod
    def _build_session_key(user: User) -> str:
        """Build the server-derived session key. Never uses user input."""
        return f"clawsaas-u{user.id.hex}-g{user.ai_session_gen}"

    def user_workspace_dir(self, user: User) -> str:
        """The user's private workspace directory (server-derived)."""
        return str(self._provisioner.workspace_dir(user))

    async def create_user_session(self, db: AsyncSession, user: User) -> str:
        """Create (or return the existing) personal session for a user."""
        if user.ai_session_key:
            return user.ai_session_key
        user.ai_session_gen += 1
        user.ai_session_key = self._build_session_key(user)
        await db.commit()
        # Provision the user's own agent early (at registration) so the first
        # chat request does not race the Gateway's config hot-reload.
        agent_id = await asyncio.to_thread(self._provisioner.ensure_agent, user)
        if agent_id is None and self._settings.openclaw_per_user_agents:
            logger.warning(
                "Per-user agent provisioning failed for user %s at session "
                "creation; chat requests will fail closed until it succeeds",
                user.id,
            )
        logger.info(
            "Created OpenClaw session %s for user %s", user.ai_session_key, user.id
        )
        return user.ai_session_key

    async def get_user_session(self, db: AsyncSession, user: User) -> str | None:
        """Return the user's current session key, or None if not created."""
        return user.ai_session_key

    async def reset_user_session(self, db: AsyncSession, user: User) -> str:
        """Rotate the session key, starting a fresh agent session.

        The previous session remains in the Gateway store but becomes
        unreachable (the key is never reused). This is the documented,
        supported way to reset without inventing APIs.
        """
        user.ai_session_gen += 1
        user.ai_session_key = self._build_session_key(user)
        await db.commit()
        logger.info("Reset OpenClaw session for user %s -> %s", user.id, user.ai_session_key)
        return user.ai_session_key

    async def delete_user_session(self, db: AsyncSession, user: User) -> None:
        """Delete the user's session binding and per-user agent (GDPR).

        Removes the agent entry from openclaw.json and deletes the user's
        workspace and agent state directory, so the old session and its
        files become unreachable.
        """
        user.ai_session_key = None
        await db.commit()
        await asyncio.to_thread(self._provisioner.delete_agent, user)
        logger.info("Deleted OpenClaw session binding for user %s", user.id)

    # ------------------------------------------------------------------
    # Messaging
    # ------------------------------------------------------------------

    async def send_message(
        self,
        db: AsyncSession,
        user: User,
        text: str,
        images: list[str] | None = None,
    ) -> OpenClawResult:
        """Send a message to the user's personal OpenClaw session.

        ``images`` is a list of base64 data URLs (``data:image/...;base64,...``).
        Image support requires the Gateway image policy to accept data URLs
        (configured by install.sh under
        ``gateway.http.endpoints.chatCompletions.images``).
        """
        session_key = user.ai_session_key or await self.create_user_session(db, user)

        # Route the request to the user's own OpenClaw agent (own workspace,
        # agentDir and sessions). The default agent's workspace is shared by
        # every user, so falling back to it would expose one user's files to
        # another. Fail closed when per-user agents are enabled but cannot be
        # provisioned; the default agent is used only when the operator
        # explicitly disables per-user agents.
        agent_id = await asyncio.to_thread(self._provisioner.ensure_agent, user)
        if agent_id:
            model = f"openclaw/{agent_id}"
        elif self._settings.openclaw_per_user_agents:
            logger.error(
                "Per-user agent provisioning failed for user %s; refusing to "
                "use the shared default agent",
                user.id,
            )
            return OpenClawResult(
                ok=False,
                error="AI service is temporarily unavailable",
                error_code="isolation_unavailable",
            )
        else:
            model = self._settings.openclaw_model
        workspace = self.user_workspace_dir(user)

        # The directive is appended to what the AGENT sees; the user's own
        # text is stored unchanged in memory (the handler saves it separately).
        # The workspace path is interpolated so the model never has to guess
        # an absolute path for the MEDIA: line.
        agent_text = (
            f"{text}\n\n"
            f"{WORKSPACE_ISOLATION_DIRECTIVE.format(workspace=workspace)}\n\n"
            f"{MEDIA_ATTACHMENT_DIRECTIVE.format(workspace=workspace)}\n\n"
            f"{SAFETY_DIRECTIVE}\n\n"
            f"{MODEL_DISCLOSURE_DIRECTIVE}\n\n"
            f"{INTERNAL_NAMES_DIRECTIVE}"
        )
        if user.personal_instructions:
            agent_text += (
                f"\n\n[Личные инструкции пользователя: {user.personal_instructions}]"
            )
        if user.language_code:
            agent_text += f"\n\n[Язык общения пользователя: {user.language_code}]"
        now_local = as_utc(datetime.now(timezone.utc)).astimezone(
            get_timezone(user.timezone)
        )
        local_time = now_local.strftime("%Y-%m-%d %H:%M")
        agent_text += (
            f"\n\n{TIMEZONE_DIRECTIVE.format(tz=user.timezone, now_local=local_time)}"
        )
        if looks_like_reminder_request(text):
            agent_text += f"\n\n{build_reminder_directive(user.timezone)}"
        if looks_like_task_request(text):
            agent_text += f"\n\n{build_task_directive(user.timezone)}"

        if images:
            content: object = [{"type": "text", "text": agent_text}]
            for data_url in images:
                content.append(
                    {"type": "image_url", "image_url": {"url": data_url}}
                )
        else:
            content = agent_text

        payload: dict = {
            "model": model,
            "user": session_key,
            "messages": [{"role": "user", "content": content}],
        }

        rotated = False
        max_attempts = self._settings.openclaw_max_retries_503 + 2

        for attempt in range(max_attempts):
            try:
                response = await self._client.post(
                    "/v1/chat/completions", json=payload
                )
            except httpx.TimeoutException:
                logger.warning(
                    "OpenClaw timeout for user %s session %s", user.id, session_key
                )
                return OpenClawResult(
                    ok=False, error="AI request timed out", error_code="timeout"
                )
            except httpx.HTTPError as exc:
                logger.error(
                    "OpenClaw unreachable for user %s: %s", user.id, exc.__class__.__name__
                )
                return OpenClawResult(
                    ok=False,
                    error="AI service is temporarily unavailable",
                    error_code="unreachable",
                )

            if response.status_code == 200:
                return self._parse_success(response, user)

            # Archived session -> rotate key and retry once.
            if response.status_code == 409 and not rotated:
                rotated = True
                session_key = await self.reset_user_session(db, user)
                payload["user"] = session_key
                logger.info(
                    "Session %s archived; rotated to %s and retrying", session_key, session_key
                )
                continue

            # Agent database still starting -> bounded retry per Retry-After.
            if response.status_code == 503 and attempt < max_attempts - 1:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                await asyncio.sleep(retry_after)
                continue

            error_message, error_code = _parse_error(response)
            logger.error(
                "OpenClaw error for user %s: status=%s code=%s",
                user.id,
                response.status_code,
                error_code,
            )
            return OpenClawResult(
                ok=False,
                error=error_message,
                error_code=error_code,
                http_status=response.status_code,
            )

        return OpenClawResult(
            ok=False,
            error="AI service did not respond after retries",
            error_code="retries_exhausted",
        )

    def _parse_success(self, response: httpx.Response, user: User) -> OpenClawResult:
        try:
            data = response.json()
        except ValueError:
            return OpenClawResult(
                ok=False, error="Invalid response from AI service", error_code="bad_json"
            )

        choices = data.get("choices") or []
        text = ""
        images: list[str] = []
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") or {}
            text = _extract_message_text(message)
            images = _extract_message_images(message)

        usage = data.get("usage") or {}
        return OpenClawResult(
            ok=True,
            text=text,
            images=images,
            input_tokens=_as_int(usage.get("prompt_tokens")),
            output_tokens=_as_int(usage.get("completion_tokens")),
        )

    async def fetch_media(self, media_path: str) -> tuple[bytes, str] | None:
        """Fetch a media file from the Gateway (e.g. /api/chat/media/outgoing/...).

        Returns ``(content, content_type)`` or ``None`` on failure.
        """
        # The path comes from the agent's reply. Restrict it to the media
        # endpoint and reject traversal/absolute URLs so a crafted reply cannot
        # make the bot call other Gateway endpoints with the operator token.
        parsed = urlsplit(media_path)
        if (
            parsed.scheme
            or parsed.netloc
            or not parsed.path.startswith("/api/chat/media/")
            or ".." in parsed.path.split("/")
        ):
            logger.warning("Rejected gateway media path: %r", media_path)
            return None
        try:
            response = await self._client.get(media_path)
        except httpx.HTTPError as exc:
            logger.warning(
                "Gateway media fetch failed for %s: %s",
                media_path,
                exc.__class__.__name__,
            )
            return None
        if response.status_code != 200:
            logger.warning(
                "Gateway media %s returned HTTP %s", media_path, response.status_code
            )
            return None
        if len(response.content) > MAX_MEDIA_BYTES:
            logger.warning(
                "Gateway media %s too large (%d bytes)",
                media_path,
                len(response.content),
            )
            return None
        content_type = response.headers.get("content-type", "application/octet-stream")
        return response.content, content_type

    # ------------------------------------------------------------------
    # Usage / health
    # ------------------------------------------------------------------

    async def get_usage(self, db: AsyncSession, user: User) -> dict:
        """Best-effort usage summary for the user's OpenClaw session.

        The OpenClaw HTTP API does not expose per-session token usage
        (verified: non-streaming /v1/chat/completions responses omit
        ``usage``). Billing therefore relies on server-side request
        counters (UsageRecord rows); token figures are best-effort.
        """
        month_start = datetime.now(timezone.utc).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        stmt = select(
            func.count(UsageRecord.id),
            func.coalesce(func.sum(UsageRecord.input_tokens), 0),
            func.coalesce(func.sum(UsageRecord.output_tokens), 0),
            func.coalesce(func.sum(UsageRecord.cost_cents), 0),
        ).where(
            UsageRecord.user_id == user.id,
            UsageRecord.created_at >= month_start,
        )
        row = (await db.execute(stmt)).one()
        return {
            "session_key": user.ai_session_key,
            "requests_this_month": int(row[0] or 0),
            "input_tokens": int(row[1] or 0),
            "output_tokens": int(row[2] or 0),
            "cost_cents": int(row[3] or 0),
            "note": (
                "Token figures are best-effort; the OpenClaw HTTP API does not "
                "report per-session usage. Billing uses server-side request counts."
            ),
        }

    async def health_check(self) -> dict:
        """Probe the Gateway liveness endpoint (GET /health, unauthenticated).

        Uses /health — NOT /v1/chat/completions — because every chat request
        would create a session and an LLM call (documented requirement).
        """
        try:
            response = await self._client.get("/health", timeout=5.0)
            return {
                "ok": response.status_code == 200,
                "status": response.status_code,
                "detail": response.text[:200],
            }
        except httpx.HTTPError as exc:
            return {
                "ok": False,
                "status": None,
                "detail": exc.__class__.__name__,
            }


def _parse_retry_after(header_value: str | None) -> float:
    try:
        value = float(header_value)
    except (TypeError, ValueError):
        return 1.0
    return max(0.1, min(value, 10.0))


def _parse_error(response: httpx.Response) -> tuple[str, str | None]:
    """Extract a safe error message/code from an OpenClaw error response.

    Sensitive values are redacted by the Gateway itself; we never log the
    raw body beyond a short excerpt.
    """
    try:
        data = response.json()
        error = data.get("error") or {}
        message = str(error.get("message") or "AI service error")
        code = error.get("code") or error.get("type")
        return message[:300], str(code) if code else None
    except ValueError:
        return "AI service error", None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None