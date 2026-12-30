"""Chat with the personal AI assistant: text, images, documents, voice.

Gating order: blocked check -> subscription -> monthly/daily limits ->
rate limit -> parallel lock -> typing indicator -> STT (voice notes) ->
OpenClaw call -> usage recording -> memory save -> reply.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import mimetypes
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from aiogram import F, Router
from aiogram.enums import ChatAction
from aiogram.types import BufferedInputFile, Message
from sqlalchemy import select

from app.bot.common import get_user_by_telegram, send_plans
from app.bot.context import BotServices
from app.models import User
from app.services.document_service import (
    DocumentExtraction,
    document_kind,
    is_image_document,
    is_legacy_document,
)
from app.services.openclaw_service import OpenClawResult
from app.utils.image_text import extract_image_prompt, looks_like_image_request
from app.utils.recurrence import (
    describe_recurrence,
    normalize_recurrence,
    parse_recurrence_from_text,
)
from app.utils.reminder_text import (
    extract_reminder_directives,
    looks_like_reminder_request,
    strip_reminder_trigger,
)
from app.utils.task_text import (
    PRIORITY_LABELS,
    extract_task_directives,
    looks_like_explicit_task_creation,
    parse_priority_prefix,
    strip_task_trigger,
)
from app.utils.markdown_format import (
    markdown_to_html,
    split_html_message,
)
from app.utils.text import split_message
from app.utils.timeparse import (
    format_local,
    next_default_time,
    parse_when,
    parse_when_prefix,
)

logger = logging.getLogger(__name__)

router = Router()

TYPING_INTERVAL_SECONDS = 4.0
MAX_TEXT_DOCUMENT_CHARS = 20000
TEXT_DOCUMENT_MIMES = {
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/json",
    "text/x-python",
    "text/xml",
}
TEXT_DOCUMENT_EXTENSIONS = (".txt", ".md", ".csv", ".json", ".py", ".xml", ".log")


async def _typing_loop(bot, chat_id: int, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception:  # noqa: BLE001 — typing is best-effort
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), TYPING_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue


IMAGE_MIME_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}


@dataclass
class VoiceAudio:
    """Downloaded voice/video-note bytes, ready for transcription."""

    data: bytes
    mime_type: str


@dataclass
class DocumentInput:
    """Downloaded binary document, extracted after the gating checks."""

    data: bytes
    filename: str
    mime_type: str


async def _deliver_images(message: Message, images: list[str]) -> tuple[int, int]:
    """Send images the agent returned inline with its response.

    OpenClaw's chat-completions surface is text-oriented, so this is usually
    a no-op; it delivers ``image_url`` content parts (data URLs or remote
    URLs) when a response inlines generated media. Local filesystem paths
    cannot be delivered here: the bot container has no access to the
    OpenClaw workspace on the host.

    Returns ``(referenced, delivered)`` so the caller can tell the user when
    the agent inlined images that could not be sent, instead of failing
    silently.
    """
    delivered = 0
    for image_ref in images:
        try:
            if image_ref.startswith("data:"):
                header, _, payload = image_ref.partition(",")
                mime = header[len("data:"):].split(";", 1)[0] or "image/png"
                data = base64.b64decode(payload)
                ext = IMAGE_MIME_EXTENSIONS.get(mime, "png")
                await message.answer_photo(
                    BufferedInputFile(data, filename=f"image.{ext}")
                )
                delivered += 1
            elif image_ref.startswith(("http://", "https://")):
                await message.answer_photo(image_ref)
                delivered += 1
            else:
                logger.warning(
                    "Not delivering agent image: local path %r is not reachable "
                    "from the bot container",
                    image_ref,
                )
        except Exception:  # noqa: BLE001 — media delivery is best-effort
            logger.exception("Failed to deliver agent image")
    return (len(images), delivered)


# Markdown file links to the local filesystem: [name](file:///path/to/file).
MARKDOWN_FILE_LINK_RE = re.compile(r"\[([^\]]*)\]\((file://[^)\s]+)\)")
# MEDIA: directives: MEDIA:file:///path/to/file
MEDIA_DIRECTIVE_RE = re.compile(r"MEDIA:\s*(file://[^\s]+)")
# Gateway media links: [name](/api/chat/media/outgoing/...)
GATEWAY_MEDIA_MD_RE = re.compile(r"\[([^\]]*)\]\((/api/chat/media/[^)\s]+)\)")
# Bare gateway media paths: /api/chat/media/outgoing/...
GATEWAY_MEDIA_BARE_RE = re.compile(r"/api/chat/media/[^\s)]+")
# Media and binary deliverables the agent may reference by bare name. Text-ish
# extensions (txt, md, csv, json) are deliberately excluded: the agent's own
# workspace files (AGENTS.md, SOUL.md, ...) and ordinary prose mention them,
# and a bare mention must not turn into an attachment or be stripped from the
# reply. Text files are still delivered via the explicit "Файл:" label.
_BARE_EXT_RE = (
    r"jpg|jpeg|png|gif|webp|bmp|mp3|ogg|wav|m4a"
    r"|mp4|mov|webm|pdf|zip|docx|xlsx|pptx"
)
# Extensions accepted after the explicit "Файл:" delivery label.
_LABEL_EXT_RE = _BARE_EXT_RE + r"|txt|md|csv|json"
# Bare filenames with a deliverable extension mentioned in plain text
# ("moon.jpg"). The agent does not always emit a file:// link; such names are
# resolved against the workspace root like file:// references. The lookbehind
# keeps matches inside URLs, paths and longer words out.
_BARE_FILE_PATTERN = (
    r"(?<![\w/.-])(?:[\w.-]+/)*[\w.-]+\.(?:" + _BARE_EXT_RE + r")\b"
)
# Quoted spans: the agent often quotes a knowledge-base source title such as
# «Резюме.pdf». A filename inside quotes is a mention, not a deliverable
# reference, so it must not be extracted or stripped from the reply.
_QUOTED_SPAN_RE = (
    r"«[^»\n]*»|“[^”\n]*”|„[^“”\n]*[“”]|\"[^\"\n]*\""
    r"|(?<!\w)'[^'\n]*'(?!\w)"
)
_BARE_OR_QUOTED_RE = re.compile(
    r"(?P<quoted>" + _QUOTED_SPAN_RE + r")"
    r"|(?P<bare>" + _BARE_FILE_PATTERN + r")",
    re.IGNORECASE,
)
# "Файл: moon.jpg" / "File: moon.jpg" — the delivery label the system prompt
# has the agent append so the bot can locate and send the generated file. The
# file is delivered as a photo/document, so the label and name are removed
# from the visible reply by _strip_file_references.
FILE_LABEL_RE = re.compile(
    r"(?:Файл|File)\s*:\s*((?:[\w.-]+/)*[\w.-]+\.(?:" + _LABEL_EXT_RE + r"))\b",
    re.IGNORECASE,
)
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
MAX_DELIVERED_FILE_BYTES = 20 * 1024 * 1024

# Internal workspace files and directories the agent must never expose to
# users. The directive in openclaw_service.py forbids naming them; these
# patterns are the safety net for replies that still leak them.
_INTERNAL_FILE_NAMES = frozenset(
    name.lower()
    for name in (
        "AGENTS.md",
        "SOUL.md",
        "USER.md",
        "IDENTITY.md",
        "BOOTSTRAP.md",
        "MEMORY.md",
    )
)
_INTERNAL_DIR_NAMES = frozenset({".agents", ".openclaw", "memory", "skills"})
_INTERNAL_NAME_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"`?\.agents/skills/?`?", re.IGNORECASE), "навыки"),
    (re.compile(r"`?\.openclaw/?`?", re.IGNORECASE), "служебные данные"),
    (re.compile(r"`?\bAGENTS\.md\b`?", re.IGNORECASE), "правила"),
    (re.compile(r"`?\bSOUL\.md\b`?", re.IGNORECASE), "характер"),
    (re.compile(r"`?\bUSER\.md\b`?", re.IGNORECASE), "профиль"),
    (re.compile(r"`?\bIDENTITY\.md\b`?", re.IGNORECASE), "имя"),
    (re.compile(r"`?\bBOOTSTRAP\.md\b`?", re.IGNORECASE), "настройка"),
    (re.compile(r"`?\bMEMORY\.md\b`?", re.IGNORECASE), "память"),
    (re.compile(r"`?\bmemory/`?", re.IGNORECASE), "память"),
    (re.compile(r"`?\bskills/`?", re.IGNORECASE), "навыки"),
)


def _redact_internal_names(text: str) -> str:
    """Replace internal workspace names the agent may still leak."""
    for pattern, replacement in _INTERNAL_NAME_REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return text


def _is_internal_workspace_file(path: Path, workspace: Path) -> bool:
    """True for the agent's own config/memory files (never user deliverables)."""
    try:
        rel = path.relative_to(workspace.resolve())
    except ValueError:
        return False
    if rel.name.lower() in _INTERNAL_FILE_NAMES:
        return True
    return any(part.lower() in _INTERNAL_DIR_NAMES for part in rel.parts[:-1])


def _extract_file_references(text: str) -> list[str]:
    """Return file references the agent included in its reply.

    Covers Markdown file links (``[name](file:///path)``), ``MEDIA:``
    directives, and bare filenames with a known extension (``moon.jpg``)
    that the agent mentions in plain text. The agent saves generated media
    into its OpenClaw workspace and links to it; these are delivered as
    photos/documents below.
    """
    refs = [m.group(2) for m in MARKDOWN_FILE_LINK_RE.finditer(text)]
    refs += [m.group(1) for m in MEDIA_DIRECTIVE_RE.finditer(text)]
    refs += [m.group(1) for m in FILE_LABEL_RE.finditer(text)]
    refs += [
        m.group("bare")
        for m in _BARE_OR_QUOTED_RE.finditer(text)
        if m.group("bare")
    ]
    # A label like "Файл: moon.jpg" is also matched by the bare-name pattern;
    # keep the first occurrence so each reference is reported once.
    return list(dict.fromkeys(refs))


def _strip_file_references(text: str) -> str:
    """Remove file references from the reply text for display.

    The referenced files are delivered separately, so the raw ``file://``
    links, ``MEDIA:`` directives, and the ``Файл: <name>`` delivery label the
    agent appends would only add noise to the chat. The file itself is still
    sent by ``_deliver_referenced_files``, which reads the original reply.
    """
    text = MARKDOWN_FILE_LINK_RE.sub(r"\1", text)
    text = MEDIA_DIRECTIVE_RE.sub("", text)
    text = FILE_LABEL_RE.sub("", text)
    text = _BARE_OR_QUOTED_RE.sub(
        lambda m: m.group("quoted") or "", text
    )
    # Dropping a trailing "Файл: <name>" line can leave blank lines behind;
    # collapse them so the reply ends cleanly.
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.rstrip()


def _resolve_workspace_file(raw_ref: str, workspace: Path) -> Path | None:
    """Resolve a file reference to a path inside the workspace.

    Accepts ``file://`` references and bare names or relative paths (which
    the agent mentions in plain text), the latter resolved against the
    workspace root. Returns None for anything outside the workspace (path
    traversal), for malformed references, and for missing files.
    """
    path_str = raw_ref.removeprefix("file://")
    if not path_str:
        return None
    candidate = Path(path_str)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    try:
        candidate = candidate.resolve()
        candidate.relative_to(workspace.resolve())
    except (ValueError, OSError):
        return None
    if not candidate.is_file():
        return None
    return candidate


async def _deliver_referenced_files(
    message: Message, text: str, workspace_dir: str, sent_hashes: set[bytes]
) -> tuple[int, int]:
    """Read and send files the agent referenced in its reply.

    The user's private workspace is mounted read-only into the bot container
    at the same path, so ``file://`` links and bare filenames in the reply can
    be resolved and sent. Only files inside that directory are deliverable:
    references to other users' workspaces are rejected. A file referenced
    more than once (e.g. as both a ``file://`` link and a bare name) is sent
    only once. ``sent_hashes``
    tracks content already delivered in this reply (shared with the gateway
    media path) so the same image is not sent twice when the agent references
    it both as a workspace file and via a gateway media link.

    Returns ``(referenced, delivered)``: how many file references the reply
    contained and how many files were actually sent. ``referenced > 0`` with
    ``delivered == 0`` means the agent pointed at media the bot could not
    deliver (missing file, outside the workspace, or a send error); the
    caller uses this to inform the user instead of failing silently.
    """
    refs = _extract_file_references(text)
    if not refs:
        return (0, 0)
    workspace = Path(workspace_dir)
    if not workspace.is_dir():
        logger.warning(
            "Agent referenced %d file(s) but user workspace %s is not present "
            "in the bot container — check the OPENCLAW_WORKSPACE_DIR mount",
            len(refs),
            workspace_dir,
        )
    delivered_paths: set[Path] = set()
    delivered = 0
    referenced = 0
    for raw_ref in refs:
        path = _resolve_workspace_file(raw_ref, workspace)
        if path is None:
            logger.warning(
                "Skipping agent file reference (outside workspace or missing): %r",
                raw_ref,
            )
            referenced += 1
            continue
        if _is_internal_workspace_file(path, workspace):
            # The agent's own config/memory files are service internals: never
            # send them to the user and do not count them as a failed delivery.
            logger.info("Skipping internal workspace file: %s", path)
            continue
        referenced += 1
        if path in delivered_paths:
            continue
        delivered_paths.add(path)
        try:
            if path.stat().st_size > MAX_DELIVERED_FILE_BYTES:
                logger.warning("Skipping oversized agent file: %s", path)
                continue
            data = path.read_bytes()
        except OSError:
            logger.exception("Failed to read agent file: %s", path)
            continue
        content_hash = hashlib.sha256(data).digest()
        if content_hash in sent_hashes:
            logger.info("Skipping duplicate agent file content: %s", path)
            continue
        mime, _ = mimetypes.guess_type(str(path))
        is_image = path.suffix.lower() in IMAGE_EXTENSIONS or (
            mime or ""
        ).startswith("image/")
        try:
            if is_image:
                await message.answer_photo(BufferedInputFile(data, filename=path.name))
            else:
                await message.answer_document(BufferedInputFile(data, filename=path.name))
            # Mark the content as delivered only once the send succeeded, so a
            # failed send does not block the gateway-media fallback for the
            # same image from being attempted.
            sent_hashes.add(content_hash)
            delivered += 1
        except Exception:  # noqa: BLE001 — media delivery is best-effort
            logger.exception("Failed to send agent file: %s", path)
    return (referenced, delivered)


def _extract_gateway_media(text: str) -> list[str]:
    """Return gateway media paths (/api/chat/media/...) from the reply."""
    paths = [m.group(2) for m in GATEWAY_MEDIA_MD_RE.finditer(text)]
    stripped = GATEWAY_MEDIA_MD_RE.sub("", text)
    for m in GATEWAY_MEDIA_BARE_RE.finditer(stripped):
        paths.append(m.group(0))
    return paths


def _strip_gateway_media(text: str) -> str:
    """Remove gateway media links from the reply text for display."""
    text = GATEWAY_MEDIA_MD_RE.sub(r"\1", text)
    return GATEWAY_MEDIA_BARE_RE.sub("", text)


async def _deliver_gateway_media(
    message: Message, services: BotServices, text: str, sent_hashes: set[bytes]
) -> tuple[int, int]:
    """Fetch media referenced by gateway links and send it to the chat.

    The agent sometimes references generated media via the Gateway's media
    endpoint (/api/chat/media/outgoing/...). The bot can reach the Gateway on
    loopback and has its token, so it fetches the file and sends it.
    ``sent_hashes`` tracks content already delivered in this reply (shared
    with the workspace file path) so the same image is not sent twice.

    Returns ``(referenced, delivered)`` so the caller can inform the user when
    gateway media could not be sent.
    """
    paths = _extract_gateway_media(text)
    if not paths:
        return (0, 0)
    delivered = 0
    for media_path in paths:
        media = await services.openclaw.fetch_media(media_path)
        if media is None:
            continue
        data, content_type = media
        content_hash = hashlib.sha256(data).digest()
        if content_hash in sent_hashes:
            logger.info("Skipping duplicate gateway media content: %s", media_path)
            continue
        mime = content_type.split(";", 1)[0].strip().lower()
        is_image = mime.startswith("image/")
        ext = IMAGE_MIME_EXTENSIONS.get(mime, "bin")
        filename = f"media.{ext}"
        try:
            if is_image:
                await message.answer_photo(BufferedInputFile(data, filename=filename))
            else:
                await message.answer_document(BufferedInputFile(data, filename=filename))
            # Mark the content as delivered only once the send succeeded.
            sent_hashes.add(content_hash)
            delivered += 1
        except Exception:  # noqa: BLE001 — media delivery is best-effort
            logger.exception("Failed to send gateway media %s", media_path)
    return (len(paths), delivered)


# --- "claimed media, nothing attached" detection ---------------------------
#
# The warning in _process covers the case where the agent referenced a file
# that could not be delivered. It does not cover the failure mode AGENTS.md
# calls a false promise: the reply claims an image was generated ("Готово —
# звёздное небо ... 1376×768") but references no file at all, so there is
# nothing to deliver and nothing to warn about — the user just sees text and
# no photo. Detect the strong signals instead of failing silently.

# Explicit claims that media was produced or is being presented.
GENERATION_CLAIM_RE = re.compile(
    r"(?:сгенерировал|сгенерировала|сгенерирую|сгенерируем"
    r"|создал(?:а)?\s+(?:картинк|изображен|фото|рендер|рисунок)"
    r"|вот\s+(?:картинк|изображен|фото|рендер|рисунок)"
    r"|(?:картинк|изображен|фото|рендер|рисунок)\s+(?:готов|готова|готово|готовы)"
    r"|here(?:'s| is)\s+(?:the\s+)?(?:image|photo|picture|render)"
    r"|generated\s+(?:the\s+)?(?:image|photo|picture|render))",
    re.IGNORECASE,
)
# A pixel resolution ("1376×768", "1024 x 1024"): a reply stating the size
# of an image it never attached almost certainly describes generated media
# that never reached the chat.
IMAGE_RESOLUTION_RE = re.compile(r"\b\d{3,4}\s*[×xхХ]\s*\d{3,4}\b")
# A reply opening with a completion marker ("Готово — ...", "Done!") states
# that generation finished; combined with a resolution below it identifies
# the generation-report shape even for bare-subject requests.
GENERATION_DONE_RE = re.compile(r"^\s*(?:Готово|Done)\b", re.IGNORECASE)
# The user's own request asked for media — with the completion marker above,
# these are the two contexts in which a bare resolution is suspicious (keeps
# ordinary resolution talk, e.g. "Full HD — 1920×1080", from triggering the
# warning).
MEDIA_REQUEST_RE = re.compile(
    r"(картинк|изображен|фото|рисунок|рендер|нарисуй|сгенерируй|изобрази"
    r"|image|picture|photo|render|draw|generat)",
    re.IGNORECASE,
)


def _claims_media_without_attachment(
    reply_text: str, user_text: str, refs_total: int
) -> bool:
    """True when the reply claims generated media but attached nothing.

    ``refs_total`` counts the file/gateway/inline references the reply
    contained. Any reference is handled by the regular "referenced but
    undelivered" warning; this detector only fires when the reply claimed
    media while referencing none at all.
    """
    if refs_total > 0:
        return False
    if GENERATION_CLAIM_RE.search(reply_text):
        return True
    if not IMAGE_RESOLUTION_RE.search(reply_text):
        return False
    # A stated resolution is only suspicious when the user asked for media
    # or the reply opens with a completion marker: bare-subject requests
    # ("закат над морем") contain no media words, but the "Готово ... WxH"
    # report shape still identifies a generation report.
    return bool(
        MEDIA_REQUEST_RE.search(user_text)
        or GENERATION_DONE_RE.match(reply_text)
    )


async def _create_reminders_from_ai(
    db,
    services: BotServices,
    user: User,
    user_text: str,
    reminder_specs: list,
) -> tuple[list, list[str]]:
    """Create reminders parsed from the agent reply (or a simple fallback).

    Each spec is a ``(when, text[, recurrence])`` tuple (or ``ReminderSpec``).
    Returns ``(created_reminders, errors)``. Errors are user-facing strings.
    """
    created: list = []
    errors: list[str] = []
    now = datetime.now(timezone.utc)

    async def _add_due(
        due_at: datetime, reminder_text: str, recurrence: str | None = None
    ) -> None:
        if due_at <= now:
            errors.append("Время напоминания уже прошло")
            return
        if not reminder_text:
            errors.append("Пустой текст напоминания")
            return
        pending = await services.reminders.count_pending(db, user)
        if pending >= services.settings.reminder_max_per_user:
            errors.append(
                f"Достигнут лимит активных напоминаний "
                f"({services.settings.reminder_max_per_user})"
            )
            return
        reminder = await services.reminders.create(
            db, user, reminder_text, due_at, recurrence=recurrence
        )
        created.append(reminder)

    if reminder_specs:
        for spec in reminder_specs:
            when_text = spec[0]
            reminder_text = spec[1]
            recurrence = (
                normalize_recurrence(spec[2])
                if len(spec) > 2 and spec[2]
                else None
            )
            due_at = parse_when(when_text, user.timezone)
            if due_at is None:
                # Tolerate recurrence phrases in the when field ("каждый день в 9").
                extra_rule, when_rest = parse_recurrence_from_text(when_text)
                if extra_rule:
                    recurrence = recurrence or extra_rule
                if when_rest and when_rest != when_text:
                    due_at = parse_when(when_rest, user.timezone)
                if due_at is None and recurrence:
                    due_at = next_default_time(user.timezone)
            if due_at is None:
                errors.append(
                    f"Не удалось разобрать время: {html.escape(when_text)}"
                )
                continue
            await _add_due(due_at, reminder_text, recurrence)
        return created, errors

    # Fallback: the agent did not emit REMINDER:, but the user clearly asked
    # for a reminder. Try the deterministic parser on the user's text.
    if looks_like_reminder_request(user_text):
        remainder = strip_reminder_trigger(user_text)
        recurrence, remainder = parse_recurrence_from_text(remainder)
        parsed = parse_when_prefix(remainder, user.timezone)
        if parsed is not None:
            due_at, reminder_text = parsed
            if reminder_text:
                await _add_due(due_at, reminder_text, recurrence)
        elif recurrence and remainder:
            await _add_due(next_default_time(user.timezone), remainder, recurrence)
    return created, errors


async def _create_tasks_from_ai(
    db,
    services: BotServices,
    user: User,
    user_text: str,
    task_specs: list,
) -> tuple[list, list[str]]:
    """Create tasks parsed from the agent reply (or a simple fallback).

    Returns ``(created_tasks, errors)``. Errors are user-facing strings.
    """
    created: list = []
    errors: list[str] = []

    async def _add_task(
        title: str,
        *,
        priority: str = "medium",
        due_at: datetime | None = None,
        goal: str | None = None,
        description: str | None = None,
    ) -> None:
        if not title:
            errors.append("Пустое название задачи")
            return
        active = await services.tasks.count_active(db, user)
        if active >= services.settings.task_max_per_user:
            errors.append(
                f"Достигнут лимит активных задач "
                f"({services.settings.task_max_per_user})"
            )
            return
        task = await services.tasks.create(
            db,
            user,
            title,
            description=description,
            goal=goal,
            priority=priority,
            due_at=due_at,
        )
        created.append(task)

    if task_specs:
        for spec in task_specs:
            due_at = None
            if spec.due:
                due_at = parse_when(spec.due, user.timezone)
                if due_at is None:
                    errors.append(
                        f"Не удалось разобрать срок: {html.escape(spec.due)}"
                    )
                    continue
            await _add_task(
                spec.title,
                priority=spec.priority,
                due_at=due_at,
                goal=spec.goal,
                description=spec.description,
            )
        return created, errors

    # Fallback: the agent did not emit TASK:, but the user clearly asked
    # to create a task. Try the deterministic parser on the user's text.
    if looks_like_explicit_task_creation(user_text):
        remainder = strip_task_trigger(user_text)
        priority, remainder = parse_priority_prefix(remainder)
        parsed = parse_when_prefix(remainder, user.timezone)
        due_at = None
        title = remainder
        if parsed is not None:
            due_at, title = parsed
        title = title.strip()
        if title:
            await _add_task(title, priority=priority, due_at=due_at)
    return created, errors


def _build_document_prompt(
    filename: str, extraction: DocumentExtraction, question: str
) -> str:
    """Build the agent prompt from extracted document text and the caption."""
    header = f"[Документ: {filename}"
    if extraction.pages:
        header += f", страниц: {extraction.pages}"
    if extraction.ocr_used:
        header += ", OCR"
    if extraction.truncated:
        header += ", текст обрезан"
    header += "]"
    prompt = f"{header}\n{extraction.text}"
    if question.strip():
        prompt += f"\n\nВопрос: {question.strip()}"
    return prompt


def _document_error_text(extraction: DocumentExtraction) -> str:
    """User-facing message for a failed document extraction."""
    if extraction.error_code == "ocr_disabled":
        return (
            "📄 В PDF нет текстового слоя (это скан), а OCR не настроен. "
            "Попросите администратора включить OCR (OCR_API_KEY) или "
            "отправьте документ с текстовым слоем."
        )
    if extraction.error_code == "encrypted":
        return "📄 PDF защищён паролем — снимите защиту и отправьте снова."
    if extraction.error_code == "ocr_failed":
        return "⚠️ Не удалось распознать текст в скане. Попробуйте ещё раз позже."
    if extraction.error_code == "empty":
        return "📄 Документ пуст или не содержит страниц."
    return "⚠️ Не удалось прочитать документ. Проверьте, что файл не повреждён."


async def _process(
    message: Message,
    services: BotServices,
    text: str,
    images: list[str] | None = None,
    voice: VoiceAudio | None = None,
    document: DocumentInput | None = None,
) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return

        if user.is_blocked:
            await message.answer("⛔ Ваш доступ заблокирован. /support")
            return

        chat = await services.memory.ensure_default_chat(db, user.id)

        subscription = await services.subscriptions.get_active_subscription(db, user)
        if subscription is None or subscription.plan is None:
            await message.answer("💳 Для общения с AI нужна активная подписка.")
            await send_plans(message, services, db)
            return

        limits = await services.usage.check_limits(db, user, subscription.plan)
        if not limits.allowed:
            if limits.reason == "monthly_limit":
                await message.answer(
                    f"🚫 исчерпан месячный лимит запросов "
                    f"({subscription.plan.requests_per_month}). "
                    "Продлите подписку в следующий месяц или смените тариф: /plan"
                )
            else:
                await message.answer(
                    f"🚫 исчерпан дневной лимит запросов "
                    f"({subscription.plan.daily_request_limit}). Попробуйте завтра."
                )
            return

        if not await services.usage.check_rate_limit(message.from_user.id):
            await message.answer("⏱ Слишком много запросов. Подождите минуту.")
            return

        if not await services.usage.acquire_parallel_lock(message.from_user.id):
            await message.answer("⏳ Дождитесь завершения предыдущего запроса.")
            return

        stop_event = asyncio.Event()
        typing_task = asyncio.create_task(
            _typing_loop(message.bot, message.chat.id, stop_event)
        )
        try:
            # Voice notes are transcribed AFTER all gating checks, so users
            # without access (or over their limits) never consume STT credits.
            if voice is not None:
                stt = await services.stt.transcribe(voice.data, voice.mime_type)
                if not stt.ok:
                    logger.warning(
                        "STT failed for user %s: %s (%s)",
                        message.from_user.id,
                        stt.error_code,
                        stt.error,
                    )
                    await message.answer(
                        "⚠️ Не удалось распознать голосовое сообщение. "
                        "Попробуйте ещё раз или отправьте текстом."
                    )
                    return
                text = stt.text
                for part in split_message(
                    f"🎤 <b>Распознано:</b>\n\n{html.escape(text)}"
                ):
                    await message.answer(part)

            memory_text = text
            reminder_source = text
            if document is not None:
                extraction = await services.documents.extract(
                    document.data, document.filename, document.mime_type
                )
                if not extraction.ok:
                    await message.answer(_document_error_text(extraction))
                    return
                if not extraction.text.strip():
                    await message.answer(
                        "📄 В документе не найден текст. Если это скан или "
                        "изображение, отправьте его как фото — ассистент умеет "
                        "читать изображения."
                    )
                    return
                memory_text = f"[Документ: {document.filename}]"
                if text.strip():
                    memory_text += f" {text.strip()}"
                text = _build_document_prompt(document.filename, extraction, text)

            image_prompt: str | None = None
            if (
                not images
                and document is None
                and looks_like_image_request(text)
            ):
                image_prompt = extract_image_prompt(text)

            started = time.monotonic()
            if image_prompt is not None:
                image_result = await services.openclaw.generate_image(
                    user, prompt=image_prompt
                )
                if image_result.ok and image_result.images:
                    result = OpenClawResult(
                        ok=True,
                        text="Готово — картинка сгенерирована.",
                        images=[
                            image.to_data_url()
                            for image in image_result.images
                        ],
                    )
                elif image_result.error_code == "tool_unavailable":
                    # Older Gateways do not expose /tools/invoke: fall back to
                    # the regular agent path instead of failing the request.
                    result = await services.openclaw.send_message(
                        db, user, text, images, chat=chat
                    )
                else:
                    result = OpenClawResult(
                        ok=False,
                        error=image_result.error
                        or "Не удалось сгенерировать картинку.",
                        error_code=image_result.error_code or "image_error",
                    )
            else:
                result = await services.openclaw.send_message(
                    db, user, text, images, chat=chat
                )
        finally:
            stop_event.set()
            await typing_task
            await services.usage.release_parallel_lock(message.from_user.id)

        latency_ms = int((time.monotonic() - started) * 1000)
        await services.usage.record(
            db,
            user.id,
            status="ok" if result.ok else "error",
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            latency_ms=latency_ms,
            model=services.settings.openclaw_model,
        )

        if result.ok:
            raw_reply = result.text or ""
            reply_text, reminder_specs = extract_reminder_directives(raw_reply)
            reply_text, task_specs = extract_task_directives(reply_text)
            created_reminders, reminder_errors = await _create_reminders_from_ai(
                db, services, user, reminder_source, reminder_specs
            )
            created_tasks, task_errors = await _create_tasks_from_ai(
                db, services, user, reminder_source, task_specs
            )
            await services.memory.save_message(
                db, user.id, "user", memory_text, chat_id=chat.id, images=images
            )
            await services.memory.save_message(
                db,
                user.id,
                "assistant",
                reply_text,
                chat_id=chat.id,
                images=result.images,
            )
            display_text = _strip_file_references(reply_text)
            display_text = _strip_gateway_media(display_text)
            display_text = _redact_internal_names(display_text)
            if display_text:
                formatted = markdown_to_html(display_text)
                for part in split_html_message(formatted):
                    await message.answer(part)
            elif (
                not created_reminders
                and not reminder_errors
                and not created_tasks
                and not task_errors
            ):
                await message.answer("(пустой ответ)")
            sent_hashes: set[bytes] = set()
            file_refs, file_delivered = await _deliver_referenced_files(
                message, reply_text, services.openclaw.user_workspace_dir(user), sent_hashes
            )
            gateway_refs, gateway_delivered = await _deliver_gateway_media(
                message, services, reply_text, sent_hashes
            )
            inline_refs = inline_delivered = 0
            if result.images:
                inline_refs, inline_delivered = await _deliver_images(
                    message, result.images
                )
            # The agent referenced generated media but nothing reached the chat:
            # tell the user instead of failing silently. Without this the user
            # sees the text (e.g. "Вот картинка:") and wonders where the image
            # is — the failure would only exist in the bot logs.
            if (
                file_refs + gateway_refs + inline_refs > 0
                and file_delivered + gateway_delivered + inline_delivered == 0
            ):
                await message.answer(
                    "⚠️ Не удалось прикрепить файл. Если ошибка повторяется — "
                    "обратитесь в /support."
                )
            elif _claims_media_without_attachment(
                reply_text, text, file_refs + gateway_refs + inline_refs
            ):
                # The agent talks as if it produced media but attached no
                # reference at all — the silent-failure case from AGENTS.md
                # ("Готово — звёздное небо ... 1376×768" with no photo).
                await message.answer(
                    "⚠️ Агент ответил так, будто приложил картинку или файл, "
                    "но вложения нет — вероятно, генерация не удалась. "
                    "Дослать его позже нельзя: напишите запрос ещё раз или "
                    "обратитесь в /support."
                )
            if created_reminders:
                lines = ["⏰ <b>Напоминание создано</b>"]
                for reminder in created_reminders:
                    repeat_label = describe_recurrence(reminder.recurrence)
                    suffix = (
                        f" (🔁 {html.escape(repeat_label)})" if repeat_label else ""
                    )
                    lines.append(
                        f"• <b>{format_local(reminder.due_at, user.timezone)}</b> — "
                        f"{html.escape(reminder.text)}{suffix}"
                    )
                await message.answer("\n".join(lines))
            if reminder_errors:
                await message.answer(
                    "⚠️ " + "\n".join(f"• {e}" for e in reminder_errors)
                )
            if created_tasks:
                lines = ["📋 <b>Задачи созданы</b>"]
                current_goal = None
                for task in created_tasks:
                    goal = (task.goal or "").strip() or None
                    if goal and goal != current_goal:
                        lines.append(f"\n🎯 <b>{html.escape(goal)}</b>")
                        current_goal = goal
                    elif goal is None:
                        current_goal = None
                    label = PRIORITY_LABELS.get(
                        task.priority, PRIORITY_LABELS["medium"]
                    )
                    line = f"• {label} {html.escape(task.title)}"
                    if task.due_at is not None:
                        line += f" — до {format_local(task.due_at, user.timezone)}"
                    lines.append(line)
                lines.append("\nОткрыть задачи: /tasks")
                await message.answer("\n".join(lines))
            if task_errors:
                await message.answer(
                    "⚠️ " + "\n".join(f"• {e}" for e in task_errors)
                )
        else:
            await message.answer(
                f"⚠️ {result.error or 'Ошибка AI-сервиса'}\nПопробуйте ещё раз позже."
            )


@router.message(F.text & ~F.text.startswith("/"))
async def handle_text(message: Message, services: BotServices) -> None:
    await _process(message, services, message.text or "")


@router.message(F.photo)
async def handle_photo(message: Message, services: BotServices) -> None:
    photo = message.photo[-1]
    max_bytes = services.settings.max_upload_mb * 1024 * 1024
    if photo.file_size and photo.file_size > max_bytes:
        await message.answer(
            f"🖼 Изображение слишком большое (максимум {services.settings.max_upload_mb} МБ)."
        )
        return

    tg_file = await message.bot.get_file(photo.file_id)
    buffer = BytesIO()
    await message.bot.download_file(tg_file.file_path, buffer)
    data = buffer.getvalue()
    data_url = "data:image/jpeg;base64," + base64.b64encode(data).decode()

    await _process(
        message,
        services,
        message.caption or "Опиши, что на изображении.",
        images=[data_url],
    )


@router.message(F.document)
async def handle_document(message: Message, services: BotServices) -> None:
    document = message.document
    max_bytes = services.settings.max_upload_mb * 1024 * 1024
    if document.file_size and document.file_size > max_bytes:
        await message.answer(
            f"📄 Документ слишком большой (максимум {services.settings.max_upload_mb} МБ)."
        )
        return

    mime = (document.mime_type or "").split(";", 1)[0].strip().lower()
    name = document.file_name or ""

    if is_legacy_document(name, mime):
        await message.answer(
            "📄 Старые форматы Word/Excel/PowerPoint (.doc, .xls, .ppt) не "
            "поддерживаются. Сохраните документ как .docx, .xlsx или .pptx "
            "и отправьте снова."
        )
        return

    is_text_doc = mime in TEXT_DOCUMENT_MIMES or name.lower().endswith(
        TEXT_DOCUMENT_EXTENSIONS
    )
    is_binary_doc = document_kind(name, mime) is not None
    is_image_doc = is_image_document(name, mime)

    if not (is_text_doc or is_binary_doc or is_image_doc):
        await message.answer(
            "📄 Этот тип файла не поддерживается. Поддерживаются: PDF, DOCX, "
            "XLSX, PPTX, текстовые документы (TXT, MD, CSV, JSON) и изображения."
        )
        return

    tg_file = await message.bot.get_file(document.file_id)
    buffer = BytesIO()
    await message.bot.download_file(tg_file.file_path, buffer)
    data = buffer.getvalue()

    if is_text_doc:
        content = data.decode("utf-8", errors="replace")[:MAX_TEXT_DOCUMENT_CHARS]
        prompt = f"[Документ: {name}]\n{content}"
        if message.caption:
            prompt += f"\n\nВопрос: {message.caption}"
        await _process(message, services, prompt)
        return

    if is_image_doc:
        mime_type = (
            mime
            if mime.startswith("image/")
            else (mimetypes.guess_type(name)[0] or "image/jpeg")
        )
        data_url = f"data:{mime_type};base64,{base64.b64encode(data).decode()}"
        await _process(
            message,
            services,
            message.caption or "Опиши, что на изображении.",
            images=[data_url],
        )
        return

    await _process(
        message,
        services,
        message.caption or "",
        document=DocumentInput(
            data=data, filename=name or "document", mime_type=mime
        ),
    )


async def _handle_audio(
    message: Message,
    services: BotServices,
    file_id: str,
    file_size: int | None,
    mime_type: str,
    label: str,
) -> None:
    """Download a voice/video note and hand it to the gated chat pipeline.

    Transcription itself happens inside _process, after the subscription,
    limit and rate-limit checks.
    """
    if not services.stt.enabled:
        await message.answer(
            "🎤 Голосовые сообщения не поддерживаются выбранной моделью и интеграцией. "
            "Отправьте, пожалуйста, текстом."
        )
        return

    max_bytes = services.settings.max_upload_mb * 1024 * 1024
    if file_size and file_size > max_bytes:
        await message.answer(
            f"🎤 {label} слишком большое (максимум {services.settings.max_upload_mb} МБ)."
        )
        return

    tg_file = await message.bot.get_file(file_id)
    buffer = BytesIO()
    await message.bot.download_file(tg_file.file_path, buffer)

    await _process(
        message,
        services,
        "",
        voice=VoiceAudio(data=buffer.getvalue(), mime_type=mime_type),
    )


@router.message(F.voice)
async def handle_voice(message: Message, services: BotServices) -> None:
    await _handle_audio(
        message,
        services,
        file_id=message.voice.file_id,
        file_size=message.voice.file_size,
        mime_type=message.voice.mime_type or "audio/ogg",
        label="Голосовое сообщение",
    )


@router.message(F.video_note)
async def handle_video_note(message: Message, services: BotServices) -> None:
    await _handle_audio(
        message,
        services,
        file_id=message.video_note.file_id,
        file_size=message.video_note.file_size,
        mime_type="video/webm",
        label="Видеосообщение",
    )