"""Personal knowledge base: notes, document upload, search and RAG context.

Items are always scoped to their owner. Uploaded documents are converted to
plain text (PDF/DOCX/XLSX/PPTX via :class:`DocumentService`, text files
directly, images via OCR when configured) and split into overlapping chunks.
Search is lexical and runs in Python over the user's chunks, which keeps it
portable between SQLite (tests) and PostgreSQL (production) without extra
extensions.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.knowledge import (
    KnowledgeCategory,
    KnowledgeChunk,
    KnowledgeItem,
    KnowledgeKind,
)
from app.models.user import User
from app.services.document_service import (
    DocumentExtraction,
    DocumentService,
    document_kind,
    is_image_document,
)
from app.services.ocr_service import OcrService

logger = logging.getLogger(__name__)

UNCATEGORIZED_LABEL = "Без категории"
MAX_CATEGORY_NAME_CHARS = 50

# Sentinel for update_item() to distinguish "leave as is" from "clear category".
UNSET = object()

MAX_TITLE_CHARS = 500
MAX_NOTE_CHARS = 50000
MAX_CONTENT_CHARS = 100000
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 150
MAX_CHUNKS_PER_ITEM = 200
MAX_SEARCH_CHUNKS = 5000
MAX_SEARCH_ITEMS = 500

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".json",
    ".log",
    ".yaml",
    ".yml",
    ".xml",
    ".html",
    ".htm",
}
TEXT_MIMES = {
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
}

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_STOPWORDS = {
    # Russian
    "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а",
    "то", "все", "она", "так", "его", "но", "да", "ты", "к", "у", "же",
    "вы", "за", "бы", "по", "только", "ее", "мне", "было", "вот", "от",
    "меня", "еще", "нет", "о", "из", "ему", "теперь", "когда", "даже",
    "ну", "ли", "если", "уже", "или", "ни", "быть", "был", "него", "до",
    "вас", "вам", "ведь", "там", "потом", "себя", "ничего", "ей", "может",
    "они", "тут", "где", "есть", "надо", "ней", "для", "мы", "тебя", "их",
    "чем", "была", "сам", "чтоб", "без", "чего", "раз", "тоже", "себе",
    "под", "будет", "тогда", "кто", "этот", "того", "потому", "этого",
    "какой", "совсем", "ним", "здесь", "этом", "один", "почти", "мой",
    "тем", "чтобы", "нее", "сейчас", "были", "куда", "зачем", "всех",
    "никогда", "можно", "при", "два", "об", "другой", "хоть", "после",
    "над", "больше", "тот", "через", "эти", "нас", "про", "всего", "них",
    "какая", "много", "три", "эту", "моя", "хорошо", "свою", "этой",
    "перед", "иногда", "лучше", "том", "нельзя", "такой", "им", "более",
    "всегда", "конечно", "всю", "между",
    # English
    "the", "and", "for", "you", "your", "with", "that", "this", "from",
    "are", "was", "were", "have", "has", "had", "not", "but", "what",
    "how", "why", "when", "where", "which", "who", "will", "can", "could",
    "should", "would", "about", "into", "than", "then", "them", "they",
    "there", "their", "been", "being", "also", "just", "like", "more",
    "most", "some", "any", "all", "its", "is", "of", "to", "in", "on",
    "at", "by", "or", "an", "as", "be", "do", "does", "did", "if", "so",
    "no", "yes", "my", "me", "we", "our", "us", "he", "she", "his", "her",
    "him",
}


@dataclass
class KnowledgeHit:
    item: KnowledgeItem
    chunk: KnowledgeChunk
    score: float
    snippet: str


def knowledge_category_label(item: KnowledgeItem) -> str:
    """Human-readable category name for an item (empty when uncategorized)."""
    return item.category.name if item.category is not None else ""


def _clean_category_name(name: str | None) -> str:
    return " ".join((name or "").split())


def _validate_category_name(name: str | None) -> str:
    clean = _clean_category_name(name)
    if not clean:
        raise ValueError("Введите название категории")
    if len(clean) > MAX_CATEGORY_NAME_CHARS:
        raise ValueError(
            f"Название категории не длиннее {MAX_CATEGORY_NAME_CHARS} символов"
        )
    return clean


def _parse_uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _tokenize(text: str) -> list[str]:
    return [
        token
        for token in _TOKEN_RE.findall((text or "").lower())
        if len(token) >= 2 and token not in _STOPWORDS
    ]


def _chunk_text(
    text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP
) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length and len(chunks) < MAX_CHUNKS_PER_ITEM:
        end = min(start + size, length)
        if end < length:
            window = text[start:end]
            cut = max(
                window.rfind("\n\n"),
                window.rfind("\n"),
                window.rfind(". "),
                window.rfind("! "),
                window.rfind("? "),
            )
            if cut > size // 2:
                end = start + cut + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


def _title_from_content(content: str) -> str:
    for line in (content or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:80]
    return "Заметка"


def _display_title(item) -> str:
    """Return a non-empty title for prompts and source chips."""
    title = (item.title or "").strip()
    if title:
        return title
    filename = (item.filename or "").strip()
    if filename:
        return filename
    return _title_from_content(item.content)


def _snippet(text: str, tokens: list[str], width: int = 180) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    lower = text.lower()
    position = -1
    for token in tokens:
        index = lower.find(token)
        if index >= 0 and (position < 0 or index < position):
            position = index
    if position < 0:
        snippet = text[:width].strip()
        return snippet + ("…" if len(text) > width else "")
    start = max(0, position - width // 3)
    end = min(len(text), start + width)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet += "…"
    return snippet


def _score_chunk(
    query_tokens: list[str],
    query_lower: str,
    chunk_text: str,
    title: str,
) -> float:
    unique_tokens = set(query_tokens)
    if not unique_tokens:
        return 0.0
    chunk_counts = Counter(_tokenize(chunk_text))
    title_tokens = set(_tokenize(title))
    score = 0.0
    matched = 0
    for token in unique_tokens:
        count = chunk_counts.get(token, 0)
        in_title = token in title_tokens
        if count or in_title:
            matched += 1
        if count:
            score += 1.0 + min(count - 1, 3) * 0.25
        if in_title:
            score += 0.75
    if query_lower and query_lower in (chunk_text or "").lower():
        score += 2.0
    score += matched / len(unique_tokens)
    return score


def _is_text_file(filename: str, mime_type: str) -> bool:
    ext = Path(filename or "").suffix.lower()
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    return ext in TEXT_EXTENSIONS or mime.startswith("text/") or mime in TEXT_MIMES


def _decode_text(data: bytes) -> DocumentExtraction:
    text = ""
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("utf-8", errors="replace")
    truncated = len(text) > MAX_CONTENT_CHARS
    if truncated:
        text = text[:MAX_CONTENT_CHARS]
    return DocumentExtraction(ok=True, text=text, truncated=truncated)


def build_answer_prompt(question: str, context: str) -> str:
    return (
        f"{context}\n\n"
        "Ответь на вопрос пользователя, опираясь на материалы из его личной "
        "базы знаний выше. Если в материалах нет ответа, прямо скажи об этом "
        "и не выдумывай факты. При ссылке на материал укажи его название.\n\n"
        f"Вопрос: {question.strip()}"
    )


class KnowledgeService:
    def __init__(
        self,
        settings: Settings,
        documents: DocumentService,
        ocr: OcrService,
    ) -> None:
        self._settings = settings
        self._documents = documents
        self._ocr = ocr

    # ------------------------------------------------------------------
    # Extraction
    # ------------------------------------------------------------------

    async def extract_text(
        self, data: bytes, filename: str, mime_type: str
    ) -> DocumentExtraction:
        if not data:
            return DocumentExtraction(
                ok=False, error="empty document", error_code="empty"
            )
        kind = document_kind(filename, mime_type)
        if kind is not None:
            return await self._documents.extract(data, filename, mime_type)
        if _is_text_file(filename, mime_type):
            return await asyncio.to_thread(_decode_text, data)
        if is_image_document(filename, mime_type):
            if not self._ocr.enabled:
                return DocumentExtraction(
                    ok=False,
                    error="OCR is not configured",
                    error_code="ocr_disabled",
                )
            mime = (mime_type or "").split(";", 1)[0].strip().lower() or "image/png"
            result = await self._ocr.ocr_image(data, mime)
            if not result.ok:
                return DocumentExtraction(
                    ok=False,
                    error=result.error or "OCR failed",
                    error_code="ocr_failed",
                )
            return DocumentExtraction(ok=True, text=result.text, ocr_used=True)
        return DocumentExtraction(
            ok=False, error="unsupported document type", error_code="unsupported"
        )

    # ------------------------------------------------------------------
    # Categories
    # ------------------------------------------------------------------

    async def list_categories(
        self, db: AsyncSession, user: User
    ) -> list[KnowledgeCategory]:
        rows = await db.execute(
            select(KnowledgeCategory)
            .where(KnowledgeCategory.user_id == user.id)
            .order_by(KnowledgeCategory.created_at)
        )
        categories = list(rows.scalars().all())
        # Sort in Python: SQLite's lower() is ASCII-only, so Cyrillic names
        # would not sort case-insensitively in the database.
        categories.sort(key=lambda c: (c.name.casefold(), c.created_at))
        return categories

    async def get_category(
        self, db: AsyncSession, user: User, category_id
    ) -> KnowledgeCategory | None:
        cid = _parse_uuid(category_id)
        if cid is None:
            return None
        return (
            await db.execute(
                select(KnowledgeCategory).where(
                    KnowledgeCategory.id == cid,
                    KnowledgeCategory.user_id == user.id,
                )
            )
        ).scalar_one_or_none()

    async def _ensure_unique_category_name(
        self,
        db: AsyncSession,
        user: User,
        name: str,
        *,
        exclude_id: uuid.UUID | None = None,
    ) -> None:
        rows = await db.execute(
            select(KnowledgeCategory.id, KnowledgeCategory.name).where(
                KnowledgeCategory.user_id == user.id
            )
        )
        target = name.casefold()
        for category_id, existing in rows.all():
            if exclude_id is not None and category_id == exclude_id:
                continue
            if (existing or "").casefold() == target:
                raise ValueError("Категория с таким названием уже есть")

    async def create_category(
        self, db: AsyncSession, user: User, name: str
    ) -> KnowledgeCategory:
        clean = _validate_category_name(name)
        await self._ensure_unique_category_name(db, user, clean)
        category = KnowledgeCategory(user_id=user.id, name=clean)
        db.add(category)
        await db.commit()
        await db.refresh(category)
        return category

    async def update_category(
        self, db: AsyncSession, user: User, category_id, name: str
    ) -> KnowledgeCategory | None:
        category = await self.get_category(db, user, category_id)
        if category is None:
            return None
        clean = _validate_category_name(name)
        await self._ensure_unique_category_name(
            db, user, clean, exclude_id=category.id
        )
        category.name = clean
        category.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(category)
        return category

    async def delete_category(
        self, db: AsyncSession, user: User, category_id
    ) -> bool:
        category = await self.get_category(db, user, category_id)
        if category is None:
            return False
        await db.execute(
            update(KnowledgeItem)
            .where(
                KnowledgeItem.user_id == user.id,
                KnowledgeItem.category_id == category.id,
            )
            .values(category_id=None)
        )
        await db.execute(
            delete(KnowledgeCategory).where(
                KnowledgeCategory.id == category.id,
                KnowledgeCategory.user_id == user.id,
            )
        )
        await db.commit()
        return True

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def count_items(self, db: AsyncSession, user: User) -> int:
        row = await db.execute(
            select(func.count(KnowledgeItem.id)).where(
                KnowledgeItem.user_id == user.id
            )
        )
        return int(row.scalar() or 0)

    async def create_note(
        self,
        db: AsyncSession,
        user: User,
        *,
        title: str = "",
        content: str,
        category_id: uuid.UUID | None = None,
    ) -> KnowledgeItem:
        content = (content or "").strip()[:MAX_NOTE_CHARS]
        item_title = (title or "").strip() or _title_from_content(content)
        item = KnowledgeItem(
            user_id=user.id,
            kind=KnowledgeKind.NOTE.value,
            category_id=category_id,
            title=item_title[:MAX_TITLE_CHARS],
            content=content,
            size_bytes=len(content.encode("utf-8")),
        )
        db.add(item)
        await db.flush()
        self._add_chunks(db, item)
        await db.commit()
        await db.refresh(item)
        return item

    async def add_document(
        self,
        db: AsyncSession,
        user: User,
        *,
        filename: str,
        mime_type: str,
        data: bytes,
        category_id: uuid.UUID | None = None,
        title: str | None = None,
    ) -> tuple[KnowledgeItem | None, DocumentExtraction]:
        extraction = await self.extract_text(data, filename, mime_type)
        if not extraction.ok:
            return None, extraction
        text = (extraction.text or "").strip()
        if not text:
            return None, DocumentExtraction(
                ok=False, error="document has no text", error_code="empty"
            )
        safe_name = Path(filename or "document").name.strip()[:255] or "document"
        item_title = (title or "").strip() or safe_name
        item = KnowledgeItem(
            user_id=user.id,
            kind=KnowledgeKind.DOCUMENT.value,
            category_id=category_id,
            title=item_title[:MAX_TITLE_CHARS],
            content=text[:MAX_CONTENT_CHARS],
            filename=safe_name,
            mime_type=(mime_type or "").split(";", 1)[0].strip().lower()[:128]
            or None,
            size_bytes=len(data),
        )
        db.add(item)
        await db.flush()
        self._add_chunks(db, item)
        await db.commit()
        await db.refresh(item)
        return item, extraction

    async def list_items(
        self,
        db: AsyncSession,
        user: User,
        *,
        category_id: uuid.UUID | None = None,
        kind: str | None = None,
        query: str = "",
        limit: int = 100,
    ) -> list[KnowledgeItem]:
        stmt = select(KnowledgeItem).where(KnowledgeItem.user_id == user.id)
        if category_id is not None:
            stmt = stmt.where(KnowledgeItem.category_id == category_id)
        if kind:
            stmt = stmt.where(KnowledgeItem.kind == kind)
        stmt = stmt.order_by(
            KnowledgeItem.updated_at.desc(), KnowledgeItem.created_at.desc()
        )
        tokens = _tokenize(query)
        if tokens:
            stmt = stmt.limit(MAX_SEARCH_ITEMS)
            items = list((await db.execute(stmt)).scalars().all())
            return [item for item in items if self._item_matches(item, tokens)]
        stmt = stmt.limit(max(1, min(limit, MAX_SEARCH_ITEMS)))
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    def _item_matches(item: KnowledgeItem, tokens: list[str]) -> bool:
        haystack = set(_tokenize(f"{item.title} {item.content}"))
        return any(token in haystack for token in tokens)

    async def get_item(
        self, db: AsyncSession, user: User, item_id
    ) -> KnowledgeItem | None:
        iid = _parse_uuid(item_id)
        if iid is None:
            return None
        return (
            await db.execute(
                select(KnowledgeItem).where(
                    KnowledgeItem.id == iid,
                    KnowledgeItem.user_id == user.id,
                )
            )
        ).scalar_one_or_none()

    async def update_item(
        self,
        db: AsyncSession,
        user: User,
        item_id,
        *,
        title: str | None = None,
        content: str | None = None,
        category_id=UNSET,
    ) -> KnowledgeItem | None:
        item = await self.get_item(db, user, item_id)
        if item is None:
            return None
        if title is not None:
            stripped = title.strip()
            if stripped:
                item.title = stripped[:MAX_TITLE_CHARS]
        if category_id is not UNSET:
            item.category_id = category_id
        if content is not None:
            stripped = content.strip()[:MAX_CONTENT_CHARS]
            if stripped:
                item.content = stripped
                item.size_bytes = len(stripped.encode("utf-8"))
                await self._replace_chunks(db, item)
        item.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(item)
        return item

    async def delete_item(self, db: AsyncSession, user: User, item_id) -> bool:
        iid = _parse_uuid(item_id)
        if iid is None:
            return False
        item = await self.get_item(db, user, item_id)
        if item is None:
            return False
        await db.execute(
            delete(KnowledgeChunk).where(
                KnowledgeChunk.item_id == iid,
                KnowledgeChunk.user_id == user.id,
            )
        )
        await db.execute(
            delete(KnowledgeItem).where(
                KnowledgeItem.id == iid,
                KnowledgeItem.user_id == user.id,
            )
        )
        await db.commit()
        return True

    # ------------------------------------------------------------------
    # Chunks
    # ------------------------------------------------------------------

    def _add_chunks(self, db: AsyncSession, item: KnowledgeItem) -> None:
        for index, chunk in enumerate(_chunk_text(item.content)):
            db.add(
                KnowledgeChunk(
                    item_id=item.id,
                    user_id=item.user_id,
                    chunk_index=index,
                    content=chunk,
                )
            )

    async def _replace_chunks(self, db: AsyncSession, item: KnowledgeItem) -> None:
        await db.execute(
            delete(KnowledgeChunk).where(KnowledgeChunk.item_id == item.id)
        )
        self._add_chunks(db, item)

    # ------------------------------------------------------------------
    # Search & RAG context
    # ------------------------------------------------------------------

    async def _load_chunks(
        self, db: AsyncSession, user: User, category_id: uuid.UUID | None = None
    ) -> list[tuple[KnowledgeChunk, KnowledgeItem]]:
        stmt = (
            select(KnowledgeChunk, KnowledgeItem)
            .join(KnowledgeItem, KnowledgeChunk.item_id == KnowledgeItem.id)
            .where(
                KnowledgeChunk.user_id == user.id,
                KnowledgeItem.user_id == user.id,
            )
        )
        if category_id is not None:
            stmt = stmt.where(KnowledgeItem.category_id == category_id)
        stmt = stmt.limit(MAX_SEARCH_CHUNKS)
        rows = (await db.execute(stmt)).all()
        return [(row[0], row[1]) for row in rows]

    async def _rank_chunks(
        self,
        db: AsyncSession,
        user: User,
        query: str,
        *,
        category_id: uuid.UUID | None = None,
    ) -> list[tuple[float, KnowledgeChunk, KnowledgeItem]]:
        query = (query or "").strip()
        tokens = _tokenize(query)
        if not tokens:
            return []
        query_lower = query.lower()
        ranked: list[tuple[float, KnowledgeChunk, KnowledgeItem]] = []
        for chunk, item in await self._load_chunks(db, user, category_id):
            score = _score_chunk(tokens, query_lower, chunk.content, item.title)
            if score > 0:
                ranked.append((score, chunk, item))
        ranked.sort(
            key=lambda entry: (
                -entry[0],
                -(entry[2].updated_at.timestamp() if entry[2].updated_at else 0),
            )
        )
        return ranked

    async def search(
        self,
        db: AsyncSession,
        user: User,
        query: str,
        *,
        category_id: uuid.UUID | None = None,
        limit: int = 10,
    ) -> list[KnowledgeHit]:
        tokens = _tokenize(query)
        if not tokens:
            return []
        ranked = await self._rank_chunks(db, user, query, category_id=category_id)
        hits: list[KnowledgeHit] = []
        seen_items: set[uuid.UUID] = set()
        for score, chunk, item in ranked:
            if item.id in seen_items:
                continue
            seen_items.add(item.id)
            hits.append(
                KnowledgeHit(
                    item=item,
                    chunk=chunk,
                    score=score,
                    snippet=_snippet(chunk.content, tokens),
                )
            )
            if len(hits) >= max(1, limit):
                break
        return hits

    async def build_context(
        self,
        db: AsyncSession,
        user: User,
        query: str,
        *,
        category_id: uuid.UUID | None = None,
        max_chunks: int | None = None,
        max_chars: int | None = None,
    ) -> tuple[str, list[dict]]:
        """Return a prompt-ready context block and its source descriptors."""
        max_chunks = max_chunks or self._settings.knowledge_context_max_chunks
        max_chars = max_chars or self._settings.knowledge_context_max_chars
        ranked = await self._rank_chunks(db, user, query, category_id=category_id)
        if not ranked:
            return "", []
        tokens = _tokenize(query)
        parts: list[str] = []
        sources: list[dict] = []
        seen_items: set[uuid.UUID] = set()
        used = 0
        for _score, chunk, item in ranked:
            if len(parts) >= max_chunks:
                break
            text = (chunk.content or "").strip()
            if not text:
                continue
            label = knowledge_category_label(item) or UNCATEGORIZED_LABEL
            title = _display_title(item)
            header = (
                f"Источник {len(parts) + 1} — «{title}» "
                f"(категория: {label})"
            )
            block = f"{header}\n{text}"
            if used + len(block) > max_chars:
                remaining = max_chars - used
                if remaining < 200:
                    break
                block = block[:remaining]
            parts.append(block)
            used += len(block)
            if item.id not in seen_items:
                seen_items.add(item.id)
                sources.append(
                    {
                        "id": str(item.id),
                        "title": title,
                        "category_id": (
                            str(item.category_id) if item.category_id else None
                        ),
                        "category_label": label,
                        "kind": item.kind,
                        "snippet": _snippet(chunk.content, tokens),
                    }
                )
        if not parts:
            return "", []
        context = (
            "[Материалы из личной базы знаний пользователя]\n"
            + "\n\n".join(parts)
            + "\n[Конец материалов]"
        )
        return context, sources
