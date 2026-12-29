"""AI assistant pipeline shared by the Telegram Mini App API."""

from __future__ import annotations

import base64
import hashlib
import logging
import mimetypes
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from app.bot.handlers.chat import (
    IMAGE_EXTENSIONS,
    IMAGE_MIME_EXTENSIONS,
    MAX_DELIVERED_FILE_BYTES,
    DocumentInput,
    VoiceAudio,
    _build_document_prompt,
    _claims_media_without_attachment,
    _create_reminders_from_ai,
    _create_tasks_from_ai,
    _document_error_text,
    _extract_file_references,
    _extract_gateway_media,
    _is_internal_workspace_file,
    _redact_internal_names,
    _resolve_workspace_file,
    _strip_file_references,
    _strip_gateway_media,
)
from app.services.knowledge_service import build_answer_prompt
from app.services.openclaw_service import OpenClawResult
from app.services.video_service import duration_bounds
from app.utils.image_text import extract_image_prompt, looks_like_image_request
from app.utils.reminder_text import extract_reminder_directives
from app.utils.task_text import extract_task_directives
from app.utils.timeparse import as_utc

if TYPE_CHECKING:
    from app.services.container import CoreServices

logger = logging.getLogger(__name__)


@dataclass
class AssistantFile:
    name: str
    mime: str
    data_url: str
    is_image: bool = False


@dataclass
class AssistantReply:
    ok: bool
    text: str = ""
    images: list[str] = field(default_factory=list)
    files: list[AssistantFile] = field(default_factory=list)
    created_reminders: list[dict] = field(default_factory=list)
    created_tasks: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None


@dataclass
class KnowledgeAnswer:
    ok: bool
    answer: str = ""
    sources: list[dict] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None


class AssistantService:
    def __init__(self, services: CoreServices) -> None:
        self._services = services

    async def chat(
        self,
        db,
        user,
        *,
        text: str,
        images: list[str] | None = None,
        voice: VoiceAudio | None = None,
        document: DocumentInput | None = None,
        chat_id=None,
    ) -> AssistantReply:
        services = self._services

        access_error = await self._check_access(db, user)
        if access_error is not None:
            return access_error

        if chat_id is None:
            chat = await services.memory.ensure_default_chat(db, user.id)
        else:
            chat = await services.memory.get_chat(db, user.id, chat_id)
            if chat is None:
                return AssistantReply(
                    False,
                    error="Чат не найден",
                    error_code="chat_not_found",
                )

        try:
            if voice is not None:
                stt = await services.stt.transcribe(voice.data, voice.mime_type)
                if not stt.ok:
                    logger.warning(
                        "STT failed for user %s: %s (%s)",
                        user.telegram_id,
                        stt.error_code,
                        stt.error,
                    )
                    return AssistantReply(
                        False,
                        error=(
                            "Не удалось распознать голосовое сообщение. "
                            "Попробуйте ещё раз или отправьте текстом."
                        ),
                        error_code="stt_failed",
                    )
                text = stt.text

            memory_text = text
            reminder_source = text
            if document is not None:
                extraction = await services.documents.extract(
                    document.data, document.filename, document.mime_type
                )
                if not extraction.ok:
                    return AssistantReply(
                        False,
                        error=_document_error_text(extraction),
                        error_code="document_error",
                    )
                if not extraction.text.strip():
                    return AssistantReply(
                        False,
                        error=(
                            "В документе не найден текст. Если это скан или "
                            "изображение, отправьте его как фото — ассистент "
                            "умеет читать изображения."
                        ),
                        error_code="document_error",
                    )
                memory_text = f"[Документ: {document.filename}]"
                if text.strip():
                    memory_text += f" {text.strip()}"
                text = _build_document_prompt(document.filename, extraction, text)

            claims_text = text
            image_prompt: str | None = None
            if (
                document is None
                and not images
                and looks_like_image_request(text)
            ):
                image_prompt = extract_image_prompt(text)
            if (
                image_prompt is None
                and document is None
                and text.strip()
            ):
                kb_context, _ = await services.knowledge.build_context(
                    db, user, text
                )
                if kb_context:
                    text = f"{kb_context}\n\n{text}"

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
            await services.usage.release_parallel_lock(user.telegram_id)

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

        if not result.ok:
            return AssistantReply(
                False,
                error=result.error or "Ошибка AI-сервиса",
                error_code=result.error_code or "ai_error",
            )

        raw_reply = result.text or ""
        reply_text, reminder_specs = extract_reminder_directives(raw_reply)
        reply_text, task_specs = extract_task_directives(reply_text)
        created_reminders, reminder_errors = await _create_reminders_from_ai(
            db, services, user, reminder_source, reminder_specs
        )
        created_tasks, task_errors = await _create_tasks_from_ai(
            db, services, user, reminder_source, task_specs
        )

        display_text = _redact_internal_names(
            _strip_gateway_media(_strip_file_references(reply_text))
        )

        images_out: list[str] = []
        files_out: list[AssistantFile] = []
        sent_hashes: set[bytes] = set()

        inline_delivered = 0
        for image_ref in result.images or []:
            if image_ref.startswith(("data:", "http://", "https://")):
                images_out.append(image_ref)
                inline_delivered += 1
            else:
                logger.warning(
                    "Not delivering agent image: local path %r is not reachable",
                    image_ref,
                )

        refs = _extract_file_references(reply_text)
        workspace = Path(services.openclaw.user_workspace_dir(user))
        referenced = 0
        delivered_paths: set[Path] = set()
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
            sent_hashes.add(content_hash)
            mime, _ = mimetypes.guess_type(str(path))
            mime = mime or "application/octet-stream"
            is_image = path.suffix.lower() in IMAGE_EXTENSIONS or mime.startswith(
                "image/"
            )
            data_url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
            if is_image:
                images_out.append(data_url)
            files_out.append(
                AssistantFile(
                    name=path.name,
                    mime=mime,
                    data_url=data_url,
                    is_image=is_image,
                )
            )

        gateway_paths = _extract_gateway_media(reply_text)
        for media_path in gateway_paths:
            media = await services.openclaw.fetch_media(media_path)
            if media is None:
                continue
            data, content_type = media
            content_hash = hashlib.sha256(data).digest()
            if content_hash in sent_hashes:
                logger.info("Skipping duplicate gateway media content: %s", media_path)
                continue
            sent_hashes.add(content_hash)
            mime = (
                content_type.split(";", 1)[0].strip().lower()
                or "application/octet-stream"
            )
            ext = IMAGE_MIME_EXTENSIONS.get(mime, "bin")
            name = f"media.{ext}"
            data_url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
            is_image = mime.startswith("image/")
            if is_image:
                images_out.append(data_url)
            files_out.append(
                AssistantFile(
                    name=name,
                    mime=mime,
                    data_url=data_url,
                    is_image=is_image,
                )
            )

        refs_total = referenced + len(gateway_paths) + len(result.images or [])
        delivered_count = len(files_out) + inline_delivered
        errors = list(reminder_errors) + list(task_errors)
        if refs_total > 0 and delivered_count == 0:
            errors.append(
                "Не удалось прикрепить файл. Если ошибка повторяется — "
                "обратитесь в поддержку."
            )
        elif _claims_media_without_attachment(reply_text, claims_text, refs_total):
            errors.append(
                "Агент ответил так, будто приложил картинку или файл, но "
                "вложения нет — вероятно, генерация не удалась. Попробуйте ещё раз."
            )
        if (
            not display_text
            and not created_reminders
            and not created_tasks
            and not errors
        ):
            display_text = "(пустой ответ)"

        # Persist the dialog with its attachments so a Mini App refresh can
        # restore images/files instead of dropping them from the history.
        await services.memory.save_message(
            db, user.id, "user", memory_text, chat_id=chat.id, images=images
        )
        await services.memory.save_message(
            db,
            user.id,
            "assistant",
            display_text,
            chat_id=chat.id,
            images=images_out,
            files=[
                {
                    "name": f.name,
                    "mime": f.mime,
                    "data_url": f.data_url,
                    "is_image": f.is_image,
                }
                for f in files_out
                if not f.is_image
            ],
        )

        reminders_payload = [
            {
                "id": str(reminder.id),
                "text": reminder.text,
                "due_at": as_utc(reminder.due_at).isoformat(),
                "recurrence": reminder.recurrence,
            }
            for reminder in created_reminders
        ]
        tasks_payload = [
            {
                "id": str(task.id),
                "title": task.title,
                "priority": task.priority,
                "due_at": as_utc(task.due_at).isoformat() if task.due_at else None,
                "goal": task.goal,
            }
            for task in created_tasks
        ]
        return AssistantReply(
            ok=True,
            text=display_text,
            images=images_out,
            files=files_out,
            created_reminders=reminders_payload,
            created_tasks=tasks_payload,
            errors=errors,
        )

    async def _check_access(self, db, user) -> AssistantReply | None:
        """Validate subscription/limits and acquire the per-user AI lock.

        Returns an error reply when the request must not proceed. On success
        the caller owns the parallel lock and must release it in ``finally``.
        """
        services = self._services
        if user.is_blocked:
            return AssistantReply(
                False, error="Ваш доступ заблокирован.", error_code="blocked"
            )

        subscription = await services.subscriptions.get_active_subscription(db, user)
        if subscription is None or subscription.plan is None:
            return AssistantReply(
                False,
                error="Для общения с AI нужна активная подписка.",
                error_code="no_subscription",
            )

        limits = await services.usage.check_limits(db, user, subscription.plan)
        if not limits.allowed:
            if limits.reason == "monthly_limit":
                message = (
                    f"Исчерпан месячный лимит запросов "
                    f"({subscription.plan.requests_per_month}). "
                    "Продлите подписку или смените тариф."
                )
            else:
                message = (
                    f"Исчерпан дневной лимит запросов "
                    f"({subscription.plan.daily_request_limit}). Попробуйте завтра."
                )
            return AssistantReply(
                False, error=message, error_code=limits.reason or "limit"
            )

        if not await services.usage.check_rate_limit(user.telegram_id):
            return AssistantReply(
                False,
                error="Слишком много запросов. Подождите минуту.",
                error_code="rate_limit",
            )

        if not await services.usage.acquire_parallel_lock(user.telegram_id):
            return AssistantReply(
                False,
                error="Дождитесь завершения предыдущего запроса.",
                error_code="busy",
            )
        return None

    async def ask_knowledge(
        self,
        db,
        user,
        *,
        question: str,
        category: str | None = None,
    ) -> KnowledgeAnswer:
        """Answer a question using only the user's knowledge base context."""
        services = self._services
        question = (question or "").strip()
        if not question:
            return KnowledgeAnswer(
                False, error="Введите вопрос.", error_code="empty_question"
            )

        access_error = await self._check_access(db, user)
        if access_error is not None:
            return KnowledgeAnswer(
                False,
                error=access_error.error,
                error_code=access_error.error_code,
            )

        try:
            context, sources = await services.knowledge.build_context(
                db, user, question, category=category
            )
            if not context:
                return KnowledgeAnswer(
                    False,
                    error=(
                        "В базе знаний не найдено материалов по вашему вопросу. "
                        "Добавьте документы или заметки."
                    ),
                    error_code="no_context",
                )
            prompt = build_answer_prompt(question, context)
            started = time.monotonic()
            result = await services.openclaw.send_message(db, user, prompt)
        finally:
            await services.usage.release_parallel_lock(user.telegram_id)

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
        if not result.ok:
            return KnowledgeAnswer(
                False,
                error=result.error or "Ошибка AI-сервиса",
                error_code=result.error_code or "ai_error",
            )
        answer = _redact_internal_names(
            _strip_gateway_media(_strip_file_references(result.text or ""))
        )
        return KnowledgeAnswer(ok=True, answer=answer, sources=sources)

    async def generate_video(
        self,
        db,
        user,
        *,
        prompt: str,
        image_data_url: str | None = None,
        duration: int | None = None,
        chat_id=None,
    ) -> dict:
        services = self._services

        if user.is_blocked:
            return {
                "ok": False,
                "error": "Ваш доступ заблокирован.",
                "error_code": "blocked",
            }

        subscription = await services.subscriptions.get_active_subscription(db, user)
        if subscription is None or subscription.plan is None:
            return {
                "ok": False,
                "error": "Для общения с AI нужна активная подписка.",
                "error_code": "no_subscription",
            }

        limits = await services.usage.check_limits(db, user, subscription.plan)
        if not limits.allowed:
            if limits.reason == "monthly_limit":
                message = (
                    f"Исчерпан месячный лимит запросов "
                    f"({subscription.plan.requests_per_month}). "
                    "Продлите подписку или смените тариф."
                )
            else:
                message = (
                    f"Исчерпан дневной лимит запросов "
                    f"({subscription.plan.daily_request_limit}). Попробуйте завтра."
                )
            return {
                "ok": False,
                "error": message,
                "error_code": limits.reason or "limit",
            }

        if not await services.usage.check_rate_limit(user.telegram_id):
            return {
                "ok": False,
                "error": "Слишком много запросов. Подождите минуту.",
                "error_code": "rate_limit",
            }

        if chat_id is None:
            chat = await services.memory.ensure_default_chat(db, user.id)
        else:
            chat = await services.memory.get_chat(db, user.id, chat_id)
            if chat is None:
                return {
                    "ok": False,
                    "error": "Чат не найден",
                    "error_code": "chat_not_found",
                }

        if duration is not None:
            min_duration, max_duration = duration_bounds(services.settings)
            if duration < min_duration or duration > max_duration:
                return {
                    "ok": False,
                    "error": (
                        f"Длительность видео должна быть от {min_duration} "
                        f"до {max_duration} с."
                    ),
                    "error_code": "invalid_duration",
                }

        lock_ttl = int(services.settings.video_max_poll_seconds) + 60
        if not await services.usage.acquire_parallel_lock(
            user.telegram_id, ttl_seconds=lock_ttl
        ):
            return {
                "ok": False,
                "error": "Дождитесь завершения предыдущего запроса.",
                "error_code": "busy",
            }

        caption_prompt = prompt.strip()
        try:
            if not services.video.enabled:
                return {"ok": False, "error": "Генерация видео не настроена."}
            if not caption_prompt:
                if image_data_url:
                    prompt = "Плавное движение камеры, естественное освещение"
                else:
                    return {"ok": False, "error": "Опишите сцену для видео."}

            started = time.monotonic()
            result = await services.video.generate(
                prompt, duration=duration, first_frame_url=image_data_url
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            await services.usage.record(
                db,
                user.id,
                status="ok" if result.ok else "error",
                latency_ms=latency_ms,
                model=services.settings.video_model,
            )
        finally:
            await services.usage.release_parallel_lock(user.telegram_id)

        if not result.ok:
            return {
                "ok": False,
                "error": (
                    "Не удалось сгенерировать видео. Попробуйте ещё раз позже "
                    "или измените описание."
                ),
            }
        video_data_url = (
            "data:"
            + result.mime_type
            + ";base64,"
            + base64.b64encode(result.data).decode()
        )
        caption = f"🎬 {caption_prompt}" if caption_prompt else "🎬 Видео"
        await services.memory.save_message(
            db,
            user.id,
            "assistant",
            caption,
            chat_id=chat.id,
            video=video_data_url,
        )
        return {
            "ok": True,
            "chat_id": str(chat.id),
            "video": video_data_url,
            "mime": result.mime_type,
        }
