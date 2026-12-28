"""/video — generate a short video through OpenRouter (heygen/heygen-video-1).

Accepts a text prompt, optionally with a photo (attached to the command or
replied to) used as the first frame. Gating mirrors the chat handler: blocked
check -> subscription -> monthly/daily limits -> rate limit -> parallel lock ->
generation -> usage recording.
"""

from __future__ import annotations

import asyncio
import base64
import html
import logging
import time
from io import BytesIO

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, Message, PhotoSize

from app.bot.common import get_user_by_telegram, send_plans
from app.bot.context import BotServices
from app.bot.handlers.chat import _typing_loop
from app.services.video_service import duration_bounds

logger = logging.getLogger(__name__)

router = Router()

# Used when the user sends a photo without a scene description: the default
# video model requires a text prompt even for image-to-video.
DEFAULT_IMAGE_PROMPT = "Плавное движение камеры, естественное освещение"


def _video_usage(min_duration: int, default_duration: int, max_duration: int) -> str:
    return (
        "🎬 <b>Генерация видео</b>\n\n"
        "Отправьте описание сцены после команды:\n"
        "<code>/video кот-астронавт идёт по Луне</code>\n\n"
        "Можно приложить фото как первый кадр: отправьте фото с подписью "
        "<code>/video описание сцены</code> или ответьте на фото командой "
        "<code>/video описание сцены</code>.\n\n"
        f"Длительность: от {min_duration} до {max_duration} с "
        f"(по умолчанию {default_duration} с).\n"
        "Генерация занимает несколько минут — дождитесь ответа."
    )


def _video_prompt(message: Message) -> str:
    """Extract the scene description from a command message or its caption."""
    text = message.text or message.caption or ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _source_photo(message: Message) -> PhotoSize | None:
    """Photo attached to the command or to the message it replies to."""
    if message.photo:
        return message.photo[-1]
    reply = message.reply_to_message
    if reply is not None and reply.photo:
        return reply.photo[-1]
    return None


@router.message(Command("video"))
async def cmd_video(message: Message, services: BotServices) -> None:
    prompt = _video_prompt(message)
    photo = _source_photo(message)
    if not prompt and photo is None:
        min_duration, max_duration = duration_bounds(services.settings)
        default_duration = min(
            max(services.settings.video_duration, min_duration), max_duration
        )
        await message.answer(
            _video_usage(min_duration, default_duration, max_duration)
        )
        return
    if not services.video.enabled:
        await message.answer("⚠️ Генерация видео не настроена.")
        return

    if photo is not None:
        max_bytes = services.settings.max_upload_mb * 1024 * 1024
        if photo.file_size and photo.file_size > max_bytes:
            await message.answer(
                f"🖼 Изображение слишком большое "
                f"(максимум {services.settings.max_upload_mb} МБ)."
            )
            return

    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        if user.is_blocked:
            await message.answer("⛔ Ваш доступ заблокирован. /support")
            return

        subscription = await services.subscriptions.get_active_subscription(db, user)
        if subscription is None or subscription.plan is None:
            await message.answer("💳 Для генерации видео нужна активная подписка.")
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

        # Video generation can run for many minutes; keep the per-user lock
        # alive for the whole polling budget so a second request cannot start.
        lock_ttl = int(services.settings.video_max_poll_seconds) + 60
        if not await services.usage.acquire_parallel_lock(
            message.from_user.id, ttl_seconds=lock_ttl
        ):
            await message.answer("⏳ Дождитесь завершения предыдущего запроса.")
            return

        stop_event = asyncio.Event()
        typing_task = asyncio.create_task(
            _typing_loop(message.bot, message.chat.id, stop_event)
        )
        started = time.monotonic()
        try:
            await message.answer("🎬 Генерирую видео, это может занять несколько минут…")
            first_frame_url = None
            if photo is not None:
                try:
                    tg_file = await message.bot.get_file(photo.file_id)
                    buffer = BytesIO()
                    await message.bot.download_file(tg_file.file_path, buffer)
                except Exception:
                    logger.exception("Failed to download photo for video generation")
                    await message.answer(
                        "⚠️ Не удалось загрузить изображение. Попробуйте ещё раз."
                    )
                    return
                first_frame_url = (
                    "data:image/jpeg;base64,"
                    + base64.b64encode(buffer.getvalue()).decode()
                )
            if not prompt:
                prompt = DEFAULT_IMAGE_PROMPT
            result = await services.video.generate(
                prompt, first_frame_url=first_frame_url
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
            model=services.settings.video_model,
            latency_ms=latency_ms,
        )

    if not result.ok:
        logger.warning(
            "Video generation failed for user %s: %s (%s)",
            message.from_user.id,
            result.error_code,
            result.error,
        )
        await message.answer(
            "⚠️ Не удалось сгенерировать видео. Попробуйте ещё раз позже "
            "или измените описание."
        )
        return

    try:
        await message.answer_video(
            BufferedInputFile(
                result.data,
                filename=f"video_{result.job_id or 'generated'}.mp4",
            ),
            caption=html.escape(prompt[:900]),
        )
    except Exception:  # delivery is best-effort
        logger.exception("Failed to send generated video")
        await message.answer(
            "⚠️ Видео сгенерировано, но не удалось отправить его в чат."
        )
