"""Text extraction from uploaded documents (PDF, DOCX, XLSX, PPTX).

Text-based PDFs are extracted with pypdf. Scanned PDFs (no text layer) are
rendered to PNG pages with poppler's ``pdftoppm`` and passed to the OCR
service (an OpenAI-compatible vision endpoint). DOCX/XLSX/PPTX are parsed
with python-docx / openpyxl / python-pptx.

Extraction never raises: failures are returned as
``DocumentExtraction(ok=False, ...)`` so the bot can answer with a friendly
message instead of crashing the handler.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from app.config import Settings
from app.services.ocr_service import OcrService

logger = logging.getLogger(__name__)

# Maximum text handed to the agent (same cap as plain-text documents).
MAX_DOCUMENT_CHARS = 20000
# A PDF with less text than this is treated as scanned and sent to OCR.
MIN_PDF_TEXT_CHARS = 50
PDF_OCR_DPI = 150
# Safety cap for spreadsheet rows to avoid unbounded memory/time on huge files.
MAX_XLSX_ROWS = 5000

DOCUMENT_KINDS = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
}
DOCUMENT_MIMES = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}
LEGACY_DOCUMENT_EXTENSIONS = (".doc", ".xls", ".ppt")
LEGACY_DOCUMENT_MIMES = {
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
}
IMAGE_DOCUMENT_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
)
IMAGE_DOCUMENT_MIMES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/bmp",
    "image/gif",
    "image/tiff",
}


class _EncryptedPdf(Exception):
    """Raised when a PDF is password-protected and cannot be opened."""


@dataclass
class DocumentExtraction:
    """Outcome of extracting text from one uploaded document."""

    ok: bool
    text: str = ""
    error: str | None = None
    error_code: str | None = None
    pages: int = 0
    ocr_used: bool = False
    truncated: bool = False


def _normalize_mime(mime_type: str) -> str:
    return (mime_type or "").split(";", 1)[0].strip().lower()


def document_kind(filename: str, mime_type: str) -> str | None:
    """Return ``pdf``/``docx``/``xlsx``/``pptx`` or None for other files."""
    ext = Path(filename or "").suffix.lower()
    if ext in DOCUMENT_KINDS:
        return DOCUMENT_KINDS[ext]
    return DOCUMENT_MIMES.get(_normalize_mime(mime_type))


def is_legacy_document(filename: str, mime_type: str) -> bool:
    """Old binary Office formats (.doc/.xls/.ppt) are not supported."""
    ext = Path(filename or "").suffix.lower()
    return ext in LEGACY_DOCUMENT_EXTENSIONS or _normalize_mime(mime_type) in LEGACY_DOCUMENT_MIMES


def is_image_document(filename: str, mime_type: str) -> bool:
    """Images sent as files (not compressed photos) can go to vision."""
    ext = Path(filename or "").suffix.lower()
    return ext in IMAGE_DOCUMENT_EXTENSIONS or _normalize_mime(mime_type) in IMAGE_DOCUMENT_MIMES


def _pdf_text(data: bytes) -> tuple[str, int]:
    """Extract the text layer from a PDF; returns (text, page_count)."""
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        try:
            if not reader.decrypt(""):
                raise _EncryptedPdf()
        except _EncryptedPdf:
            raise
        except Exception as exc:  # pypdf raises various errors
            raise _EncryptedPdf() from exc
    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001 - a broken page must not kill the doc
            pages.append("")
    return "\n\n".join(pages), len(reader.pages)


def _extract_docx(data: bytes) -> DocumentExtraction:
    from docx import Document

    doc = Document(BytesIO(data))
    parts: list[str] = []
    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        if text:
            parts.append(text)
    for table in doc.tables:
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    # Headers/footers often repeat on every page; include each unique line once.
    seen: set[str] = set()
    for section in doc.sections:
        for container in (section.header, section.footer):
            for paragraph in container.paragraphs:
                text = paragraph.text.strip()
                if text and text not in seen:
                    seen.add(text)
                    parts.append(text)
    return DocumentExtraction(ok=True, text="\n".join(parts))


def _extract_xlsx(data: bytes) -> DocumentExtraction:
    from openpyxl import load_workbook

    workbook = load_workbook(BytesIO(data), read_only=True, data_only=True)
    parts: list[str] = []
    rows_seen = 0
    truncated = False
    try:
        for sheet in workbook.worksheets:
            parts.append(f"[Лист: {sheet.title}]")
            for row in sheet.iter_rows(values_only=True):
                if rows_seen >= MAX_XLSX_ROWS:
                    truncated = True
                    break
                rows_seen += 1
                values = ["" if value is None else str(value) for value in row]
                if any(value.strip() for value in values):
                    parts.append(" | ".join(values).rstrip(" |"))
            if truncated:
                break
    finally:
        workbook.close()
    return DocumentExtraction(ok=True, text="\n".join(parts), truncated=truncated)


def _extract_pptx(data: bytes) -> DocumentExtraction:
    from pptx import Presentation

    presentation = Presentation(BytesIO(data))
    parts: list[str] = []
    for index, slide in enumerate(presentation.slides, 1):
        slide_parts: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                text = shape.text_frame.text.strip()
                if text:
                    slide_parts.append(text)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    if any(cells):
                        slide_parts.append(" | ".join(cells))
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                slide_parts.append(f"[Заметки: {notes}]")
        if slide_parts:
            parts.append(f"[Слайд {index}]\n" + "\n".join(slide_parts))
    return DocumentExtraction(
        ok=True, text="\n\n".join(parts), pages=len(presentation.slides)
    )


class DocumentService:
    """Extracts text from uploaded documents, using OCR for scanned PDFs."""

    def __init__(self, settings: Settings, ocr: OcrService) -> None:
        self._settings = settings
        self._ocr = ocr

    async def extract(
        self, data: bytes, filename: str, mime_type: str
    ) -> DocumentExtraction:
        """Extract text from PDF/DOCX/XLSX/PPTX bytes.

        Never raises: parse/OCR failures are returned as ``ok=False``.
        """
        kind = document_kind(filename, mime_type)
        if kind is None:
            return DocumentExtraction(
                ok=False,
                error="unsupported document type",
                error_code="unsupported",
            )
        if not data:
            return DocumentExtraction(
                ok=False, error="empty document", error_code="empty"
            )
        try:
            if kind == "pdf":
                result = await self._extract_pdf(data)
            elif kind == "docx":
                result = await asyncio.to_thread(_extract_docx, data)
            elif kind == "xlsx":
                result = await asyncio.to_thread(_extract_xlsx, data)
            else:
                result = await asyncio.to_thread(_extract_pptx, data)
        except _EncryptedPdf:
            return DocumentExtraction(
                ok=False,
                error="PDF is password-protected",
                error_code="encrypted",
            )
        except Exception as exc:  # noqa: BLE001 - malformed files must not crash
            logger.warning(
                "Failed to extract %s (%s): %s", filename, kind, exc.__class__.__name__
            )
            return DocumentExtraction(
                ok=False,
                error="could not parse document",
                error_code="parse_error",
            )
        return self._finalize(result)

    def _finalize(self, result: DocumentExtraction) -> DocumentExtraction:
        if not result.ok:
            return result
        if len(result.text) > MAX_DOCUMENT_CHARS:
            result.text = result.text[:MAX_DOCUMENT_CHARS]
            result.truncated = True
        return result

    async def _extract_pdf(self, data: bytes) -> DocumentExtraction:
        text, pages = await asyncio.to_thread(_pdf_text, data)
        if pages == 0:
            return DocumentExtraction(
                ok=False, error="PDF has no pages", error_code="empty"
            )
        if len(text.strip()) >= MIN_PDF_TEXT_CHARS:
            return DocumentExtraction(ok=True, text=text, pages=pages)

        # No (or almost no) text layer: treat as a scanned PDF and OCR it.
        if not self._ocr.enabled:
            if text.strip():
                # A short but real text layer is still better than an error.
                return DocumentExtraction(ok=True, text=text, pages=pages)
            return DocumentExtraction(
                ok=False,
                error="PDF has no text layer and OCR is not configured",
                error_code="ocr_disabled",
                pages=pages,
            )
        max_pages = max(1, min(pages, self._settings.ocr_max_pages))
        ocr_text, error = await self._ocr_pdf(data, max_pages)
        if error is not None:
            return DocumentExtraction(
                ok=False, error=error, error_code="ocr_failed", pages=pages
            )
        combined = "\n\n".join(part for part in (text.strip(), ocr_text) if part)
        return DocumentExtraction(
            ok=True,
            text=combined,
            pages=pages,
            ocr_used=True,
            truncated=pages > max_pages,
        )

    async def _ocr_pdf(self, data: bytes, max_pages: int) -> tuple[str, str | None]:
        """Render PDF pages and OCR them; returns (text, error_message)."""
        try:
            images = await self._render_pdf_pages(data, max_pages)
        except Exception as exc:  # noqa: BLE001 - poppler missing/broken
            logger.warning("PDF rendering for OCR failed: %s", exc)
            return "", "could not render PDF pages for OCR"
        if not images:
            return "", "could not render PDF pages for OCR"

        texts: list[str] = []
        failures = 0
        for index, image in enumerate(images, 1):
            result = await self._ocr.ocr_image(image, "image/png")
            if result.ok:
                if result.text.strip():
                    texts.append(f"[Страница {index}]\n{result.text.strip()}")
            else:
                failures += 1
                logger.warning(
                    "OCR failed for page %d: %s (%s)",
                    index,
                    result.error_code,
                    result.error,
                )
        if not texts and failures:
            return "", "OCR failed for all pages"
        return "\n\n".join(texts), None

    async def _render_pdf_pages(self, data: bytes, max_pages: int) -> list[bytes]:
        """Render the first ``max_pages`` PDF pages to PNG via pdftoppm."""
        pdftoppm = shutil.which("pdftoppm")
        if pdftoppm is None:
            raise RuntimeError("pdftoppm is not installed (poppler-utils)")
        with tempfile.TemporaryDirectory(prefix="clawsaas-pdf-") as tmp:
            pdf_path = Path(tmp) / "input.pdf"
            pdf_path.write_bytes(data)
            prefix = Path(tmp) / "page"
            process = await asyncio.create_subprocess_exec(
                pdftoppm,
                "-png",
                "-r",
                str(PDF_OCR_DPI),
                "-f",
                "1",
                "-l",
                str(max_pages),
                str(pdf_path),
                str(prefix),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
            if process.returncode != 0:
                raise RuntimeError(
                    stderr.decode("utf-8", errors="replace").strip()[:200]
                )
            files = sorted(
                Path(tmp).glob("page-*.png"),
                key=lambda path: int(path.stem.rsplit("-", 1)[-1]),
            )
            return [path.read_bytes() for path in files]
