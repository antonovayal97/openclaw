"""Telegram Mini App API."""

from __future__ import annotations

import base64
import binascii
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.handlers.chat import DocumentInput, VoiceAudio, _document_error_text
from app.config import get_settings
from app.dependencies import get_db
from app.models import Plan, User
from app.schemas.miniapp import (
    ChatCreateRequest,
    ChatRequest,
    ChatUpdateRequest,
    CheckoutRequest,
    KnowledgeAskRequest,
    KnowledgeCategoryRequest,
    KnowledgeDocumentRequest,
    KnowledgeNoteRequest,
    KnowledgeUpdateRequest,
    ReminderCreateRequest,
    SettingsUpdateRequest,
    TaskCreateRequest,
    TaskUpdateRequest,
    VideoRequest,
)
from app.security import validate_init_data
from app.services.container import CoreServices
from app.services.knowledge_service import (
    UNSET,
    knowledge_category_label,
)
from app.services.video_service import duration_bounds
from app.utils.markdown_format import markdown_to_html
from app.utils.recurrence import normalize_recurrence
from app.utils.task_text import normalize_priority
from app.utils.timeparse import as_utc, get_timezone, is_valid_timezone
from app.utils.timezones import timezone_catalog

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/miniapp", tags=["miniapp"])


async def get_miniapp_user(
    request: Request, db: AsyncSession = Depends(get_db)
) -> User:
    settings = get_settings()
    init_data = request.headers.get("X-Telegram-Init-Data") or ""
    if not init_data:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("tma "):
            init_data = auth[4:].strip()
    data = validate_init_data(
        init_data,
        settings.telegram_bot_token,
        max_age_seconds=settings.miniapp_init_data_max_age_seconds,
    )
    if data is None:
        raise HTTPException(status_code=401, detail="Invalid Telegram init data")
    tg_user = data["user"]
    try:
        telegram_id = int(tg_user["id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid Telegram user")
    services = request.app.state.services
    user = (
        await db.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one_or_none()
    if user is None:
        user = User(
            telegram_id=telegram_id,
            username=(tg_user.get("username") or None),
            language_code=(tg_user.get("language_code") or "en")[:8],
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        await services.openclaw.create_user_session(db, user)
    else:
        changed = False
        username = tg_user.get("username")
        if username and user.username != username:
            user.username = username[:64]
            changed = True
        if changed:
            await db.commit()
    if user.is_blocked:
        raise HTTPException(status_code=403, detail="User is blocked")
    return user


def get_services(request: Request) -> CoreServices:
    return request.app.state.services


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return as_utc(dt).isoformat()


def _parse_local_datetime(value: str, tz_name: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_timezone(tz_name))
    return dt.astimezone(timezone.utc)


def _serialize_user(user: User) -> dict:
    return {
        "telegram_id": user.telegram_id,
        "username": user.username,
        "language_code": user.language_code,
        "timezone": user.timezone,
        "digest_enabled": user.digest_enabled,
        "digest_frequency": user.digest_frequency,
        "digest_hour": int(user.digest_hour),
        "personal_instructions": user.personal_instructions or "",
        "created_at": _iso(user.created_at),
    }


def _serialize_chat(chat) -> dict:
    return {
        "id": str(chat.id),
        "title": chat.title,
        "created_at": _iso(chat.created_at),
        "updated_at": _iso(chat.updated_at),
    }


def _serialize_plan(plan: Plan) -> dict:
    return {
        "code": plan.code,
        "name": plan.name,
        "price_cents": plan.price_cents,
        "currency": plan.currency,
        "requests_per_month": plan.requests_per_month,
        "daily_request_limit": plan.daily_request_limit,
    }


def _serialize_task(task) -> dict:
    return {
        "id": str(task.id),
        "title": task.title,
        "description": task.description,
        "goal": task.goal,
        "priority": task.priority,
        "status": task.status,
        "due_at": _iso(task.due_at),
        "completed_at": _iso(task.completed_at),
        "created_at": _iso(task.created_at),
    }


def _serialize_reminder(reminder) -> dict:
    return {
        "id": str(reminder.id),
        "text": reminder.text,
        "due_at": _iso(reminder.due_at),
        "status": reminder.status,
        "recurrence": reminder.recurrence,
        "created_at": _iso(reminder.created_at),
    }


def _serialize_knowledge_category(category) -> dict:
    return {"id": str(category.id), "name": category.name}


def _serialize_knowledge_item(item, *, include_content: bool = False) -> dict:
    data = {
        "id": str(item.id),
        "kind": item.kind,
        "category_id": str(item.category_id) if item.category_id else None,
        "category_label": knowledge_category_label(item),
        "title": item.title,
        "filename": item.filename,
        "mime_type": item.mime_type,
        "size_bytes": int(item.size_bytes or 0),
        "preview": (item.content or "")[:200],
        "created_at": _iso(item.created_at),
        "updated_at": _iso(item.updated_at),
    }
    if include_content:
        data["content"] = item.content or ""
    return data


async def _resolve_category_id(services, db, user, value: str | None):
    """Validate a category id from a request and return its UUID (or None)."""
    if not value:
        return None
    category = await services.knowledge.get_category(db, user, value)
    if category is None:
        raise HTTPException(status_code=400, detail="Категория не найдена")
    return category.id


def _knowledge_error_text(extraction) -> str:
    if extraction.error_code == "unsupported":
        return (
            "Этот формат не поддерживается. Загрузите PDF, DOCX, XLSX, PPTX, "
            "TXT, MD, CSV, JSON или изображение."
        )
    if extraction.error_code == "ocr_disabled":
        return "Для изображений и сканов нужен OCR, но он не настроен."
    if extraction.error_code == "empty":
        return "В файле не найден текст."
    return _document_error_text(extraction)


@router.get("/me")
async def get_me(
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    settings = services.settings
    video_min_duration, video_max_duration = duration_bounds(settings)
    video_default_duration = min(
        max(settings.video_duration, video_min_duration), video_max_duration
    )
    subscription = await services.subscriptions.get_active_subscription(db, user)
    plan = subscription.plan if subscription else None
    plans = await services.subscriptions.list_plans(db)
    usage = await services.usage.summary(db, user, plan)
    return {
        "user": _serialize_user(user),
        "subscription": (
            {
                "plan": _serialize_plan(plan),
                "status": subscription.status,
                "started_at": _iso(subscription.started_at),
                "expires_at": _iso(subscription.expires_at),
            }
            if subscription is not None and plan is not None
            else None
        ),
        "usage": usage,
        "plans": [_serialize_plan(p) for p in plans],
        "timezones": timezone_catalog(),
        "features": {
            "stt": bool(settings.stt_api_key),
            "ocr": bool(settings.ocr_api_key),
            "video": bool(settings.video_api_key),
            "knowledge": True,
        },
        "limits": {
            "reminder_max_per_user": settings.reminder_max_per_user,
            "task_max_per_user": settings.task_max_per_user,
            "knowledge_max_items_per_user": settings.knowledge_max_items_per_user,
            "max_upload_mb": settings.max_upload_mb,
            "video_min_duration": video_min_duration,
            "video_max_duration": video_max_duration,
            "video_default_duration": video_default_duration,
        },
        "support_email": settings.admin_email,
        "app_name": settings.app_name,
    }


@router.get("/chats")
async def list_chats(
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    chats = await services.memory.list_chats(db, user.id)
    if not chats:
        await services.memory.ensure_default_chat(db, user.id)
        chats = await services.memory.list_chats(db, user.id)
    return {"chats": [_serialize_chat(chat) for chat in chats]}


@router.post("/chats")
async def create_chat(
    payload: ChatCreateRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    chat = await services.memory.create_chat(db, user.id, payload.title)
    return {"ok": True, "chat": _serialize_chat(chat)}


@router.patch("/chats/{chat_id}")
async def update_chat(
    chat_id: str,
    payload: ChatUpdateRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    chat = await services.memory.rename_chat(db, user.id, chat_id, payload.title)
    if chat is None:
        raise HTTPException(status_code=404, detail="Чат не найден")
    return {"ok": True, "chat": _serialize_chat(chat)}


@router.delete("/chats/{chat_id}")
async def delete_chat(
    chat_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    chat = await services.memory.get_chat(db, user.id, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Чат не найден")
    deleted = await services.memory.delete_chat(db, user.id, chat.id)
    chats = await services.memory.list_chats(db, user.id)
    if not chats:
        await services.memory.ensure_default_chat(db, user.id)
        chats = await services.memory.list_chats(db, user.id)
    return {
        "ok": True,
        "deleted": deleted,
        "chats": [_serialize_chat(item) for item in chats],
    }


@router.get("/history")
async def get_history(
    request: Request,
    limit: int = 50,
    chat_id: str | None = None,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    limit = max(1, min(limit, 200))
    if chat_id is not None:
        chat = await services.memory.get_chat(db, user.id, chat_id)
        if chat is None:
            raise HTTPException(status_code=404, detail="Чат не найден")
    else:
        chat = await services.memory.ensure_default_chat(db, user.id)
    messages = await services.memory.get_history(
        db, user.id, limit=limit, chat_id=chat.id
    )
    return {
        "chat_id": str(chat.id),
        "messages": [
            {
                "id": str(m.id),
                "role": m.role,
                "content": m.content,
                "content_html": (
                    markdown_to_html(m.content or "")
                    if m.role == "assistant"
                    else None
                ),
                "images": m.images or [],
                "files": m.files or [],
                "video": m.video,
                "created_at": _iso(m.created_at),
            }
            for m in messages
        ]
    }


@router.get("/media/{user_id}/{filename}")
async def get_media(
    user_id: str,
    filename: str,
    request: Request,
    sig: str = "",
):
    """Serve a stored chat attachment through its signed URL.

    ``<img>``/``<video>`` tags cannot send the Telegram init-data header, so
    access is granted by the HMAC signature in the URL instead.
    """
    services = get_services(request)
    path = services.media.resolve(user_id, filename, sig)
    if path is None:
        raise HTTPException(status_code=404, detail="Файл не найден")
    mime = services.media.guess_mime(filename)
    headers = {
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }
    if services.media.is_inline(mime):
        headers["Content-Disposition"] = "inline"
    else:
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return FileResponse(path, media_type=mime, headers=headers)


@router.post("/chat")
async def chat(
    payload: ChatRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    settings = services.settings
    max_bytes = settings.max_upload_mb * 1024 * 1024

    images = payload.images or []
    if len(images) > 4:
        raise HTTPException(
            status_code=400, detail="Слишком много изображений (максимум 4)"
        )
    for img in images:
        if not isinstance(img, str) or not img.startswith("data:image/"):
            raise HTTPException(status_code=400, detail="Некорректное изображение")
        if len(img) > max_bytes * 1.4:
            raise HTTPException(status_code=413, detail="Изображение слишком большое")

    voice = None
    if payload.audio_base64:
        try:
            audio_data = base64.b64decode(payload.audio_base64, validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Некорректное аудио")
        if len(audio_data) > max_bytes:
            raise HTTPException(status_code=413, detail="Аудио слишком большое")
        voice = VoiceAudio(
            data=audio_data, mime_type=payload.audio_mime or "audio/ogg"
        )

    document = None
    if payload.document_base64:
        try:
            doc_data = base64.b64decode(payload.document_base64, validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Некорректный документ")
        if len(doc_data) > max_bytes:
            raise HTTPException(status_code=413, detail="Документ слишком большой")
        document = DocumentInput(
            data=doc_data,
            filename=payload.document_name or "document",
            mime_type=payload.document_mime or "application/octet-stream",
        )

    if not payload.text.strip() and not images and voice is None and document is None:
        raise HTTPException(status_code=400, detail="Пустое сообщение")

    if payload.chat_id:
        chat = await services.memory.get_chat(db, user.id, payload.chat_id)
        if chat is None:
            raise HTTPException(status_code=404, detail="Чат не найден")
    else:
        chat = await services.memory.ensure_default_chat(db, user.id)

    reply = await services.assistant.chat(
        db,
        user,
        text=payload.text,
        images=images or None,
        voice=voice,
        document=document,
        chat_id=chat.id,
    )
    return {
        "ok": reply.ok,
        "chat_id": str(chat.id),
        "reply": reply.text,
        "reply_html": markdown_to_html(reply.text or "") if reply.ok else None,
        "images": reply.images,
        "files": [
            {
                "name": f.name,
                "mime": f.mime,
                "data_url": f.data_url,
                "is_image": f.is_image,
            }
            for f in reply.files
        ],
        "created_reminders": reply.created_reminders,
        "created_tasks": reply.created_tasks,
        "errors": reply.errors,
        "error": reply.error,
        "error_code": reply.error_code,
    }


@router.get("/tasks")
async def list_tasks(
    request: Request,
    view: str = "all",
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    view = view if view in {"all", "today", "week", "goals", "done"} else "all"
    now = datetime.now(timezone.utc)
    goals: list[dict] = []
    if view == "today":
        tasks = await services.tasks.list_today(db, user, now, user.timezone)
    elif view == "week":
        tasks = await services.tasks.list_week(db, user, now, user.timezone)
    elif view == "goals":
        tasks = []
        goals = await services.tasks.goal_summary(db, user)
    elif view == "done":
        tasks = await services.tasks.list_completed(db, user)
    else:
        tasks = await services.tasks.list_active(db, user)
    return {
        "view": view,
        "tasks": [_serialize_task(t) for t in tasks],
        "goals": goals,
    }


@router.post("/tasks")
async def create_task(
    payload: TaskCreateRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    settings = services.settings
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Введите название задачи")
    due_at = None
    if payload.due_at_local:
        due_at = _parse_local_datetime(payload.due_at_local, user.timezone)
        if due_at is None:
            raise HTTPException(status_code=400, detail="Некорректная дата")
    count_active = await services.tasks.count_active(db, user)
    if count_active >= settings.task_max_per_user:
        raise HTTPException(
            status_code=400,
            detail=f"Достигнут лимит активных задач ({settings.task_max_per_user})",
        )
    task = await services.tasks.create(
        db,
        user,
        title,
        description=payload.description,
        goal=payload.goal,
        priority=payload.priority,
        due_at=due_at,
    )
    return {"ok": True, "task": _serialize_task(task)}


@router.patch("/tasks/{task_id}")
async def update_task(
    task_id: str,
    payload: TaskUpdateRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    title = None
    if payload.title is not None:
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Введите название задачи")
    priority = None
    if payload.priority is not None:
        priority = normalize_priority(payload.priority, default=None)
        if priority is None:
            raise HTTPException(status_code=400, detail="Некорректный приоритет")
    due_at = None
    clear_due_at = False
    if payload.due_at_local is not None:
        if not payload.due_at_local.strip():
            clear_due_at = True
        else:
            due_at = _parse_local_datetime(payload.due_at_local, user.timezone)
            if due_at is None:
                raise HTTPException(status_code=400, detail="Некорректная дата")
    task = await services.tasks.update(
        db,
        user,
        task_id,
        title=title,
        priority=priority,
        due_at=due_at,
        clear_due_at=clear_due_at,
    )
    if task is None:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return {"ok": True, "task": _serialize_task(task)}


@router.post("/tasks/{task_id}/complete")
async def complete_task(
    task_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    task = await services.tasks.complete(db, user, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return {"ok": True, "task": _serialize_task(task)}


@router.post("/tasks/{task_id}/priority")
async def cycle_task_priority(
    task_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    task = await services.tasks.cycle_priority(db, user, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return {"ok": True, "task": _serialize_task(task)}


@router.delete("/tasks/{task_id}")
async def delete_task(
    task_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    deleted = await services.tasks.delete(db, user, task_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return {"ok": True}


@router.get("/reminders")
async def list_reminders(
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    reminders = await services.reminders.list_pending(db, user)
    return {"reminders": [_serialize_reminder(r) for r in reminders]}


@router.post("/reminders")
async def create_reminder(
    payload: ReminderCreateRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    settings = services.settings
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Введите текст напоминания")
    due_at = _parse_local_datetime(payload.due_at_local, user.timezone)
    if due_at is None:
        raise HTTPException(status_code=400, detail="Некорректная дата")
    raw_recurrence = (payload.recurrence or "").strip()
    recurrence = normalize_recurrence(raw_recurrence) if raw_recurrence else None
    if raw_recurrence and recurrence is None:
        raise HTTPException(
            status_code=400, detail="Некорректный повтор напоминания"
        )
    now = datetime.now(timezone.utc)
    if due_at <= now:
        raise HTTPException(status_code=400, detail="Время уже прошло")
    count_pending = await services.reminders.count_pending(db, user)
    if count_pending >= settings.reminder_max_per_user:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Достигнут лимит активных напоминаний "
                f"({settings.reminder_max_per_user})"
            ),
        )
    reminder = await services.reminders.create(
        db, user, text, due_at, recurrence=recurrence
    )
    return {"ok": True, "reminder": _serialize_reminder(reminder)}


@router.delete("/reminders/{reminder_id}")
async def cancel_reminder(
    reminder_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    cancelled = await services.reminders.cancel(db, user, reminder_id)
    if cancelled is None:
        raise HTTPException(status_code=404, detail="Напоминание не найдено")
    return {"ok": True}


@router.get("/knowledge")
async def list_knowledge(
    request: Request,
    category_id: str = "",
    kind: str = "",
    q: str = "",
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    cat = await _resolve_category_id(services, db, user, category_id)
    kind_filter = kind if kind in {"note", "document"} else None
    items = await services.knowledge.list_items(
        db, user, category_id=cat, kind=kind_filter, query=q
    )
    categories = await services.knowledge.list_categories(db, user)
    return {
        "items": [_serialize_knowledge_item(item) for item in items],
        "categories": [_serialize_knowledge_category(c) for c in categories],
    }


@router.get("/knowledge/categories")
async def list_knowledge_categories(
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    categories = await services.knowledge.list_categories(db, user)
    return {"categories": [_serialize_knowledge_category(c) for c in categories]}


@router.post("/knowledge/categories")
async def create_knowledge_category(
    payload: KnowledgeCategoryRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    try:
        category = await services.knowledge.create_category(db, user, payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "category": _serialize_knowledge_category(category)}


@router.patch("/knowledge/categories/{category_id}")
async def update_knowledge_category(
    category_id: str,
    payload: KnowledgeCategoryRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    try:
        category = await services.knowledge.update_category(
            db, user, category_id, payload.name
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if category is None:
        raise HTTPException(status_code=404, detail="Категория не найдена")
    return {"ok": True, "category": _serialize_knowledge_category(category)}


@router.delete("/knowledge/categories/{category_id}")
async def delete_knowledge_category(
    category_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    deleted = await services.knowledge.delete_category(db, user, category_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Категория не найдена")
    return {"ok": True}


@router.post("/knowledge/notes")
async def create_knowledge_note(
    payload: KnowledgeNoteRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Введите текст заметки")
    category_id = await _resolve_category_id(services, db, user, payload.category_id)
    limit = services.settings.knowledge_max_items_per_user
    if await services.knowledge.count_items(db, user) >= limit:
        raise HTTPException(
            status_code=400,
            detail=f"Достигнут лимит материалов в базе знаний ({limit})",
        )
    item = await services.knowledge.create_note(
        db, user, title=payload.title, content=content, category_id=category_id
    )
    return {
        "ok": True,
        "item": _serialize_knowledge_item(item, include_content=True),
    }


@router.post("/knowledge/documents")
async def upload_knowledge_document(
    payload: KnowledgeDocumentRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    settings = services.settings
    category_id = await _resolve_category_id(services, db, user, payload.category_id)
    try:
        data = base64.b64decode(payload.data_base64, validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Некорректный файл")
    if not data:
        raise HTTPException(status_code=400, detail="Файл пуст")
    max_bytes = settings.max_upload_mb * 1024 * 1024
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail="Файл слишком большой")
    limit = settings.knowledge_max_items_per_user
    if await services.knowledge.count_items(db, user) >= limit:
        raise HTTPException(
            status_code=400,
            detail=f"Достигнут лимит материалов в базе знаний ({limit})",
        )
    item, extraction = await services.knowledge.add_document(
        db,
        user,
        filename=payload.filename,
        mime_type=payload.mime_type,
        data=data,
        category_id=category_id,
        title=payload.title,
    )
    if item is None:
        raise HTTPException(
            status_code=400, detail=_knowledge_error_text(extraction)
        )
    return {
        "ok": True,
        "item": _serialize_knowledge_item(item, include_content=True),
        "truncated": extraction.truncated,
        "ocr_used": extraction.ocr_used,
    }


@router.get("/knowledge/search")
async def search_knowledge(
    request: Request,
    q: str = "",
    category_id: str = "",
    limit: int = 10,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Введите поисковый запрос")
    cat = await _resolve_category_id(services, db, user, category_id)
    hits = await services.knowledge.search(
        db, user, query, category_id=cat, limit=max(1, min(limit, 50))
    )
    return {
        "query": query,
        "results": [
            {
                "item": _serialize_knowledge_item(hit.item),
                "snippet": hit.snippet,
                "score": round(hit.score, 3),
            }
            for hit in hits
        ],
    }


@router.post("/knowledge/ask")
async def ask_knowledge(
    payload: KnowledgeAskRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    category_id = await _resolve_category_id(
        services, db, user, payload.category_id
    )
    answer = await services.assistant.ask_knowledge(
        db, user, question=payload.question, category_id=category_id
    )
    return {
        "ok": answer.ok,
        "answer": answer.answer,
        "answer_html": (
            markdown_to_html(answer.answer or "") if answer.ok else None
        ),
        "sources": answer.sources,
        "error": answer.error,
        "error_code": answer.error_code,
    }


@router.get("/knowledge/{item_id}")
async def get_knowledge_item(
    item_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    item = await services.knowledge.get_item(db, user, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Материал не найден")
    return {"item": _serialize_knowledge_item(item, include_content=True)}


@router.patch("/knowledge/{item_id}")
async def update_knowledge_item(
    item_id: str,
    payload: KnowledgeUpdateRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    category_provided = "category_id" in payload.model_fields_set
    category_id = UNSET
    if category_provided:
        category_id = await _resolve_category_id(
            services, db, user, payload.category_id
        )
    if payload.content is not None and not payload.content.strip():
        raise HTTPException(status_code=400, detail="Текст заметки не может быть пустым")
    item = await services.knowledge.update_item(
        db,
        user,
        item_id,
        title=payload.title,
        content=payload.content,
        category_id=category_id,
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Материал не найден")
    return {
        "ok": True,
        "item": _serialize_knowledge_item(item, include_content=True),
    }


@router.delete("/knowledge/{item_id}")
async def delete_knowledge_item(
    item_id: str,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    deleted = await services.knowledge.delete_item(db, user, item_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Материал не найден")
    return {"ok": True}


@router.post("/subscription/checkout")
async def subscription_checkout(
    payload: CheckoutRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    plan = (
        await db.execute(
            select(Plan).where(
                Plan.code == payload.plan_code,
                Plan.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=404, detail="Тариф не найден")
    result = await services.subscriptions.start_checkout(db, user, plan)
    return {
        "ok": result.ok,
        "checkout_url": result.checkout_url,
        "payment_id": result.payment_id,
        "error": result.error,
    }


@router.patch("/settings")
async def update_settings(
    payload: SettingsUpdateRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    if payload.language_code is not None:
        if payload.language_code not in {"ru", "en"}:
            raise HTTPException(status_code=400, detail="Неподдерживаемый язык")
        user.language_code = payload.language_code
    if payload.timezone is not None:
        if not is_valid_timezone(payload.timezone):
            raise HTTPException(status_code=400, detail="Некорректный часовой пояс")
        user.timezone = payload.timezone.strip()
    if payload.digest_enabled is not None:
        user.digest_enabled = payload.digest_enabled
    if payload.digest_frequency is not None:
        if payload.digest_frequency not in {"daily", "weekly"}:
            raise HTTPException(
                status_code=400, detail="Некорректная частота дайджеста"
            )
        user.digest_frequency = payload.digest_frequency
    if payload.digest_hour is not None:
        if not (0 <= payload.digest_hour <= 23):
            raise HTTPException(status_code=400, detail="Некорректный час дайджеста")
        user.digest_hour = payload.digest_hour
    if payload.personal_instructions is not None:
        user.personal_instructions = payload.personal_instructions[:4000]
    await db.commit()
    return {"ok": True, "user": _serialize_user(user)}


@router.post("/history/clear")
async def clear_history(
    request: Request,
    chat_id: str | None = None,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    if chat_id is not None:
        chat = await services.memory.get_chat(db, user.id, chat_id)
        if chat is None:
            raise HTTPException(status_code=404, detail="Чат не найден")
        deleted = await services.memory.clear_history(
            db, user.id, chat_id=chat.id
        )
        await services.openclaw.reset_chat_session(db, user, chat)
        return {"ok": True, "deleted": deleted, "chat_id": str(chat.id)}
    deleted = await services.memory.clear_history(db, user.id)
    await services.openclaw.reset_all_sessions(db, user)
    return {"ok": True, "deleted": deleted}


@router.delete("/account")
async def delete_account(
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    await services.openclaw.delete_user_session(db, user)
    result = await services.memory.delete_all_data(db, user)
    return {"ok": True, "result": result}


@router.post("/video")
async def generate_video(
    payload: VideoRequest,
    request: Request,
    user: User = Depends(get_miniapp_user),
    db: AsyncSession = Depends(get_db),
):
    services = get_services(request)
    image = payload.image
    if image and not image.startswith("data:image/"):
        raise HTTPException(status_code=400, detail="Некорректное изображение")
    if payload.chat_id:
        chat = await services.memory.get_chat(db, user.id, payload.chat_id)
        if chat is None:
            raise HTTPException(status_code=404, detail="Чат не найден")
    else:
        chat = await services.memory.ensure_default_chat(db, user.id)
    return await services.assistant.generate_video(
        db,
        user,
        prompt=payload.prompt,
        image_data_url=image,
        duration=payload.duration,
        chat_id=chat.id,
    )
