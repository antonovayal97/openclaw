"""Personal knowledge base: notes, uploads, search, RAG answers, isolation."""

import base64
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.main import app
from app.models import (
    KnowledgeCategory,
    KnowledgeChunk,
    KnowledgeItem,
    Plan,
    Subscription,
    SubscriptionStatus,
    User,
)
from app.services.container import build_core_services
from app.services.document_service import DocumentService
from app.services.knowledge_service import (
    KnowledgeService,
    build_answer_prompt,
)
from app.services.memory_service import MemoryService
from app.services.ocr_service import OcrService
from tests.conftest import make_mock_service
from tests.helpers import next_telegram_id
from tests.test_miniapp import auth_headers


def _service() -> KnowledgeService:
    settings = get_settings()
    ocr = OcrService(settings)
    return KnowledgeService(settings, DocumentService(settings, ocr), ocr)


def _make_docx(paragraph: str) -> bytes:
    from docx import Document

    doc = Document()
    doc.add_paragraph(paragraph)
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


async def _subscribe(db, user, plan) -> None:
    db.add(
        Subscription(
            user_id=user.id,
            plan_id=plan.id,
            status=SubscriptionStatus.ACTIVE.value,
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        )
    )
    await db.commit()


# ----------------------------------------------------------------------
# Service: notes, categories, chunks
# ----------------------------------------------------------------------


def test_categories_catalog_and_normalization():
    """Categories are user-defined: no built-in catalog remains."""
    from app.services import knowledge_service

    assert not hasattr(knowledge_service, "CATEGORY_LABELS")
    assert not hasattr(knowledge_service, "normalize_category")


async def test_category_crud_and_uniqueness(db, user):
    svc = _service()
    assert await svc.list_categories(db, user) == []

    work = await svc.create_category(db, user, "  Работа  ")
    assert work.name == "Работа"
    assert work.user_id == user.id

    with pytest.raises(ValueError):
        await svc.create_category(db, user, "работа")
    with pytest.raises(ValueError):
        await svc.create_category(db, user, "   ")
    with pytest.raises(ValueError):
        await svc.create_category(db, user, "я" * 51)

    renamed = await svc.update_category(db, user, str(work.id), "Проекты")
    assert renamed is not None
    assert renamed.name == "Проекты"
    with pytest.raises(ValueError):
        await svc.update_category(db, user, str(work.id), "я" * 51)
    assert [c.name for c in await svc.list_categories(db, user)] == ["Проекты"]

    other = User(telegram_id=next_telegram_id(), username="cat_other")
    db.add(other)
    await db.commit()
    await db.refresh(other)
    assert await svc.get_category(db, other, str(work.id)) is None
    assert await svc.update_category(db, other, str(work.id), "Чужая") is None
    assert await svc.delete_category(db, other, str(work.id)) is False

    item = await svc.create_note(
        db, user, title="Заметка", content="Текст", category_id=work.id
    )
    assert await svc.delete_category(db, user, str(work.id)) is True
    assert await svc.list_categories(db, user) == []
    refreshed = await svc.get_item(db, user, str(item.id))
    assert refreshed is not None
    assert refreshed.category_id is None


async def test_note_crud_and_chunks(db, user):
    svc = _service()
    business = await svc.create_category(db, user, "Бизнес")
    work = await svc.create_category(db, user, "Работа")
    item = await svc.create_note(
        db,
        user,
        title="Идея продукта",
        content="Сделать личную базу знаний с поиском по документам.",
        category_id=business.id,
    )
    assert item.kind == "note"
    assert item.category_id == business.id
    assert item.category is not None and item.category.name == "Бизнес"
    assert item.title == "Идея продукта"

    chunks = (
        await db.execute(
            select(KnowledgeChunk).where(KnowledgeChunk.item_id == item.id)
        )
    ).scalars().all()
    assert chunks
    assert "личную базу знаний" in chunks[0].content

    listed = await svc.list_items(db, user, category_id=business.id)
    assert [i.id for i in listed] == [item.id]
    assert await svc.list_items(db, user, category_id=work.id) == []

    updated = await svc.update_item(
        db,
        user,
        str(item.id),
        title="Новое название",
        content="Обновлённый текст про маркетинг и продажи.",
        category_id=work.id,
    )
    assert updated is not None
    assert updated.title == "Новое название"
    assert updated.category_id == work.id
    chunks = (
        await db.execute(
            select(KnowledgeChunk).where(KnowledgeChunk.item_id == item.id)
        )
    ).scalars().all()
    assert any("маркетинг" in c.content for c in chunks)

    assert await svc.delete_item(db, user, str(item.id)) is True
    assert await svc.get_item(db, user, str(item.id)) is None
    remaining = (
        await db.execute(
            select(KnowledgeChunk).where(KnowledgeChunk.item_id == item.id)
        )
    ).scalars().all()
    assert remaining == []


async def test_note_title_falls_back_to_content(db, user):
    svc = _service()
    item = await svc.create_note(db, user, content="Первая строка заметки\nВторая")
    assert item.title == "Первая строка заметки"


async def test_knowledge_is_isolated_per_user(db, user):
    other = User(telegram_id=next_telegram_id(), username="other")
    db.add(other)
    await db.commit()
    await db.refresh(other)

    svc = _service()
    item = await svc.create_note(db, user, title="Секрет", content="пароль от сейфа")
    assert await svc.get_item(db, other, str(item.id)) is None
    assert await svc.list_items(db, other) == []
    assert await svc.search(db, other, "пароль") == []
    assert await svc.delete_item(db, other, str(item.id)) is False


# ----------------------------------------------------------------------
# Service: document upload
# ----------------------------------------------------------------------


async def test_text_document_upload(db, user):
    svc = _service()
    work = await svc.create_category(db, user, "Работа")
    data = "Договор аренды\nСрок действия — 12 месяцев.".encode("utf-8")
    item, extraction = await svc.add_document(
        db,
        user,
        filename="contract.txt",
        mime_type="text/plain",
        data=data,
        category_id=work.id,
    )
    assert item is not None
    assert extraction.ok
    assert item.kind == "document"
    assert item.filename == "contract.txt"
    assert item.category_id == work.id
    assert "12 месяцев" in item.content


async def test_docx_document_upload(db, user):
    svc = _service()
    item, extraction = await svc.add_document(
        db,
        user,
        filename="plan.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        data=_make_docx("Дорожная карта запуска продукта"),
    )
    assert item is not None
    assert extraction.ok
    assert "Дорожная карта" in item.content


async def test_unsupported_and_empty_documents_are_reported(db, user):
    svc = _service()
    item, extraction = await svc.add_document(
        db,
        user,
        filename="archive.zip",
        mime_type="application/zip",
        data=b"PK\x03\x04",
    )
    assert item is None
    assert extraction.error_code == "unsupported"

    item, extraction = await svc.add_document(
        db,
        user,
        filename="empty.txt",
        mime_type="text/plain",
        data=b"   ",
    )
    assert item is None
    assert extraction.error_code == "empty"


# ----------------------------------------------------------------------
# Service: search and RAG context
# ----------------------------------------------------------------------


async def test_search_ranks_relevant_items_and_filters_category(db, user):
    svc = _service()
    personal = await svc.create_category(db, user, "Личное")
    work = await svc.create_category(db, user, "Работа")
    await svc.create_note(
        db,
        user,
        title="Отпуск",
        content="Забронировать отель в Сочи на август.",
        category_id=personal.id,
    )
    await svc.create_note(
        db,
        user,
        title="Клиенты",
        content="Список клиентов и договор аренды офиса.",
        category_id=work.id,
    )

    hits = await svc.search(db, user, "договор аренды")
    assert hits
    assert hits[0].item.title == "Клиенты"
    assert "аренды" in hits[0].snippet

    work_hits = await svc.search(db, user, "отель", category_id=work.id)
    assert work_hits == []
    personal_hits = await svc.search(db, user, "отель", category_id=personal.id)
    assert personal_hits and personal_hits[0].item.title == "Отпуск"


async def test_build_context_returns_sources_and_respects_budget(db, user):
    svc = _service()
    work = await svc.create_category(db, user, "Работа")
    await svc.create_note(
        db,
        user,
        title="Регламент",
        content="Отчёт сдаётся каждый понедельник до 12:00.",
        category_id=work.id,
    )
    context, sources = await svc.build_context(db, user, "когда сдавать отчёт")
    assert "Регламент" in context
    assert "каждый понедельник" in context
    assert sources and sources[0]["title"] == "Регламент"
    assert sources[0]["category_id"] == str(work.id)
    assert sources[0]["category_label"] == "Работа"

    empty_context, empty_sources = await svc.build_context(
        db, user, "совершенно другой запрос"
    )
    assert empty_context == ""
    assert empty_sources == []


def test_build_answer_prompt_contains_context_and_question():
    prompt = build_answer_prompt("Когда отчёт?", "[Материалы]...")
    assert "[Материалы]" in prompt
    assert "Вопрос: Когда отчёт?" in prompt


# ----------------------------------------------------------------------
# Assistant: grounded answers
# ----------------------------------------------------------------------


async def test_ask_knowledge_uses_context_and_returns_sources(db, user, plan):
    await _subscribe(db, user, plan)
    svc = _service()
    work = await svc.create_category(db, user, "Работа")
    await svc.create_note(
        db,
        user,
        title="Регламент",
        content="Отчёт сдаётся каждый понедельник до 12:00.",
        category_id=work.id,
    )
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Отчёт нужно сдавать в понедельник."}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    mock = await make_mock_service(handler)
    services = build_core_services(get_settings(), openclaw=mock)
    answer = await services.assistant.ask_knowledge(
        db, user, question="Когда сдавать отчёт?"
    )
    assert answer.ok
    assert "понедельник" in answer.answer
    assert answer.sources and answer.sources[0]["title"] == "Регламент"
    sent = captured["body"]["messages"][0]["content"]
    assert "каждый понедельник" in sent
    assert "Когда сдавать отчёт?" in sent
    await mock.aclose()


async def test_ask_knowledge_without_materials_returns_no_context(db, user, plan):
    await _subscribe(db, user, plan)
    services = build_core_services(get_settings())
    answer = await services.assistant.ask_knowledge(
        db, user, question="Что у меня по проекту?"
    )
    assert not answer.ok
    assert answer.error_code == "no_context"


async def test_chat_includes_knowledge_context(db, user, plan):
    await _subscribe(db, user, plan)
    svc = _service()
    await svc.create_note(
        db,
        user,
        title="Пароль от Wi-Fi",
        content="Сеть Office, пароль lobster-2026.",
    )
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Пароль lobster-2026."}}]}
        )

    mock = await make_mock_service(handler)
    services = build_core_services(get_settings(), openclaw=mock)
    reply = await services.assistant.chat(db, user, text="Какой пароль от Wi-Fi?")
    assert reply.ok
    sent = captured["body"]["messages"][0]["content"]
    assert "lobster-2026" in sent
    assert "Пароль от Wi-Fi" in sent
    await mock.aclose()


# ----------------------------------------------------------------------
# Mini App API
# ----------------------------------------------------------------------


async def test_miniapp_knowledge_notes_crud(client):
    tid = next_telegram_id()
    headers = auth_headers(tid, "kb_user")

    resp = await client.post(
        "/api/miniapp/knowledge/categories",
        json={"name": "Бизнес"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    business = resp.json()["category"]
    assert business["name"] == "Бизнес"

    resp = await client.post(
        "/api/miniapp/knowledge/categories",
        json={"name": "Работа"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    work = resp.json()["category"]

    resp = await client.post(
        "/api/miniapp/knowledge/notes",
        json={
            "title": "Идея",
            "content": "Запустить рассылку для клиентов.",
            "category_id": business["id"],
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    item = body["item"]
    item_id = item["id"]
    assert item["category_id"] == business["id"]
    assert item["category_label"] == "Бизнес"

    resp = await client.get(
        f"/api/miniapp/knowledge?category_id={business['id']}", headers=headers
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert any(i["id"] == item_id for i in data["items"])
    assert {c["name"] for c in data["categories"]} == {"Бизнес", "Работа"}

    resp = await client.get(f"/api/miniapp/knowledge/{item_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    assert "рассылку" in resp.json()["item"]["content"]

    resp = await client.patch(
        f"/api/miniapp/knowledge/{item_id}",
        json={"title": "Новая идея", "category_id": work["id"]},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["item"]["title"] == "Новая идея"
    assert resp.json()["item"]["category_id"] == work["id"]
    assert resp.json()["item"]["category_label"] == "Работа"

    resp = await client.patch(
        f"/api/miniapp/knowledge/{item_id}",
        json={"category_id": None},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["item"]["category_id"] is None
    assert resp.json()["item"]["category_label"] == ""

    resp = await client.get(
        "/api/miniapp/knowledge/search?q=рассылку", headers=headers
    )
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert results and results[0]["item"]["id"] == item_id
    assert "рассылку" in results[0]["snippet"]

    resp = await client.delete(f"/api/miniapp/knowledge/{item_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    resp = await client.get(f"/api/miniapp/knowledge/{item_id}", headers=headers)
    assert resp.status_code == 404


async def test_miniapp_knowledge_categories_crud(client):
    tid = next_telegram_id()
    headers = auth_headers(tid, "kb_categories")

    resp = await client.get("/api/miniapp/knowledge/categories", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["categories"] == []

    resp = await client.post(
        "/api/miniapp/knowledge/categories",
        json={"name": "Проекты"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    category = resp.json()["category"]

    resp = await client.post(
        "/api/miniapp/knowledge/categories",
        json={"name": "проекты"},
        headers=headers,
    )
    assert resp.status_code == 400

    resp = await client.post(
        "/api/miniapp/knowledge/categories",
        json={"name": "я" * 51},
        headers=headers,
    )
    assert resp.status_code == 400
    assert "50" in resp.json()["detail"]

    resp = await client.patch(
        f"/api/miniapp/knowledge/categories/{category['id']}",
        json={"name": "я" * 51},
        headers=headers,
    )
    assert resp.status_code == 400

    resp = await client.patch(
        f"/api/miniapp/knowledge/categories/{category['id']}",
        json={"name": "Клиенты"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["category"]["name"] == "Клиенты"

    resp = await client.post(
        "/api/miniapp/knowledge/notes",
        json={"content": "Заметка в категории", "category_id": category["id"]},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    item_id = resp.json()["item"]["id"]

    resp = await client.delete(
        f"/api/miniapp/knowledge/categories/{category['id']}", headers=headers
    )
    assert resp.status_code == 200, resp.text

    resp = await client.get(f"/api/miniapp/knowledge/{item_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["item"]["category_id"] is None

    resp = await client.delete(
        f"/api/miniapp/knowledge/categories/{category['id']}", headers=headers
    )
    assert resp.status_code == 404


async def test_miniapp_knowledge_upload_document(client):
    tid = next_telegram_id()
    headers = auth_headers(tid, "kb_upload")
    resp = await client.post(
        "/api/miniapp/knowledge/categories",
        json={"name": "Обучение"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    category = resp.json()["category"]
    content = "Список задач на неделю: подготовить презентацию.".encode("utf-8")
    resp = await client.post(
        "/api/miniapp/knowledge/documents",
        json={
            "filename": "week.txt",
            "mime_type": "text/plain",
            "data_base64": base64.b64encode(content).decode(),
            "category_id": category["id"],
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["item"]["kind"] == "document"
    assert body["item"]["filename"] == "week.txt"
    assert body["item"]["category_id"] == category["id"]
    assert "презентацию" in body["item"]["content"]

    resp = await client.post(
        "/api/miniapp/knowledge/documents",
        json={
            "filename": "bad.zip",
            "mime_type": "application/zip",
            "data_base64": base64.b64encode(b"PK").decode(),
        },
        headers=headers,
    )
    assert resp.status_code == 400
    assert "формат" in resp.json()["detail"].lower()


async def test_miniapp_knowledge_validation(client):
    tid = next_telegram_id()
    headers = auth_headers(tid, "kb_validation")

    resp = await client.post(
        "/api/miniapp/knowledge/notes",
        json={"content": "   "},
        headers=headers,
    )
    assert resp.status_code == 400

    resp = await client.post(
        "/api/miniapp/knowledge/notes",
        json={"content": "текст", "category_id": "unknown"},
        headers=headers,
    )
    assert resp.status_code == 400

    resp = await client.get(
        "/api/miniapp/knowledge?category_id=unknown", headers=headers
    )
    assert resp.status_code == 400

    resp = await client.get("/api/miniapp/knowledge/search?q=", headers=headers)
    assert resp.status_code == 400


async def test_miniapp_knowledge_ask_without_subscription(client):
    tid = next_telegram_id()
    resp = await client.post(
        "/api/miniapp/knowledge/ask",
        json={"question": "Что в моих документах?"},
        headers=auth_headers(tid, "kb_no_sub"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["error_code"] == "no_subscription"


async def test_miniapp_knowledge_ask_with_subscription(client, db, plan):
    tid = next_telegram_id()
    user = User(telegram_id=tid, username="kb_ask", ai_session_key="kb-session")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    await _subscribe(db, user, plan)

    headers = auth_headers(tid, "kb_ask")
    resp = await client.post(
        "/api/miniapp/knowledge/categories",
        json={"name": "Работа"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    work = resp.json()["category"]
    resp = await client.post(
        "/api/miniapp/knowledge/notes",
        json={
            "title": "Регламент",
            "content": "Отчёт сдаётся каждый понедельник до 12:00.",
            "category_id": work["id"],
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text

    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "**В понедельник** до 12:00."}}
                ]
            },
        )

    mock = await make_mock_service(handler)
    original = app.state.services.openclaw
    app.state.services.openclaw = mock
    try:
        resp = await client.post(
            "/api/miniapp/knowledge/ask",
            json={"question": "Когда сдавать отчёт?"},
            headers=headers,
        )
    finally:
        app.state.services.openclaw = original
        await mock.aclose()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True, body
    assert "понедельник" in body["answer"]
    assert "<b>В понедельник</b>" in body["answer_html"]
    assert body["sources"] and body["sources"][0]["title"] == "Регламент"
    assert "каждый понедельник" in captured["body"]["messages"][0]["content"]


# ----------------------------------------------------------------------
# GDPR
# ----------------------------------------------------------------------


async def test_gdpr_deletion_removes_knowledge(db, user):
    svc = _service()
    category = await svc.create_category(db, user, "Секреты")
    await svc.create_note(
        db, user, title="Секрет", content="удалить меня", category_id=category.id
    )
    result = await MemoryService().delete_all_data(db, user)
    assert result["knowledge_items_deleted"] >= 1
    assert result["knowledge_chunks_deleted"] >= 1
    assert result["knowledge_categories_deleted"] >= 1
    async with async_session_factory() as fresh:
        items = (
            await fresh.execute(
                select(KnowledgeItem).where(KnowledgeItem.user_id == user.id)
            )
        ).scalars().all()
        chunks = (
            await fresh.execute(
                select(KnowledgeChunk).where(KnowledgeChunk.user_id == user.id)
            )
        ).scalars().all()
        categories = (
            await fresh.execute(
                select(KnowledgeCategory).where(KnowledgeCategory.user_id == user.id)
            )
        ).scalars().all()
    assert items == []
    assert chunks == []
    assert categories == []
