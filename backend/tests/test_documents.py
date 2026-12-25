"""Document extraction: PDF/DOCX/XLSX/PPTX text and OCR for scanned PDFs."""

import shutil
from io import BytesIO

import pytest

from app.bot.handlers.chat import _build_document_prompt, _document_error_text
from app.config import Settings
from app.services.document_service import (
    MAX_DOCUMENT_CHARS,
    DocumentExtraction,
    DocumentService,
    document_kind,
    is_image_document,
    is_legacy_document,
)
from app.services.ocr_service import OcrResult


# --- sample document builders ---------------------------------------------


def _make_pdf(text: str) -> bytes:
    """Build a minimal one-page PDF with an optional text object."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
        ),
    ]
    stream = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode()
    objects.append(
        b"<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream"
    )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _make_docx(paragraph: str = "Привет из DOCX") -> bytes:
    from docx import Document

    doc = Document()
    doc.add_paragraph(paragraph)
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Ячейка A"
    table.rows[0].cells[1].text = "Ячейка B"
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _make_xlsx() -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Данные"
    sheet.append(["Имя", "Возраст"])
    sheet.append(["Анна", 30])
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _make_pptx() -> bytes:
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Заголовок слайда"
    slide.placeholders[1].text = "Пункт первый"
    slide.notes_slide.notes_text_frame.text = "Заметка докладчика"
    buffer = BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


class _FakeOcr:
    """Stand-in for OcrService with a configurable result."""

    def __init__(
        self,
        text: str = "Распознанный текст",
        ok: bool = True,
        enabled: bool = True,
        error_code: str | None = None,
    ) -> None:
        self.enabled = enabled
        self._text = text
        self._ok = ok
        self._error_code = error_code
        self.calls = 0

    async def ocr_image(self, image: bytes, mime_type: str = "image/png") -> OcrResult:
        self.calls += 1
        return OcrResult(
            ok=self._ok,
            text=self._text if self._ok else "",
            error_code=self._error_code,
        )


def _service(ocr=None) -> DocumentService:
    settings = Settings(ocr_api_key="")
    return DocumentService(settings, ocr or _FakeOcr(enabled=False))


# --- type detection --------------------------------------------------------


def test_document_kind_by_extension_and_mime():
    assert document_kind("report.pdf", "") == "pdf"
    assert document_kind("doc.docx", "") == "docx"
    assert document_kind("table.xlsx", "") == "xlsx"
    assert document_kind("slides.pptx", "") == "pptx"
    assert document_kind("file.bin", "application/pdf") == "pdf"
    assert document_kind("photo.jpg", "image/jpeg") is None


def test_legacy_office_formats_are_detected():
    assert is_legacy_document("old.doc", "")
    assert is_legacy_document("old.xls", "")
    assert is_legacy_document("old.ppt", "")
    assert is_legacy_document("file.bin", "application/msword")
    assert not is_legacy_document("new.docx", "")


def test_image_documents_are_detected():
    assert is_image_document("scan.png", "")
    assert is_image_document("photo.jpg", "")
    assert is_image_document("file.bin", "image/webp")
    assert not is_image_document("doc.pdf", "")


# --- extraction ------------------------------------------------------------


async def test_pdf_text_layer_is_extracted():
    text = "This is a text-based PDF document with enough characters to skip OCR."
    result = await _service().extract(_make_pdf(text), "report.pdf", "application/pdf")

    assert result.ok
    assert "text-based PDF document" in result.text
    assert result.pages == 1
    assert not result.ocr_used


async def test_docx_paragraphs_and_tables_are_extracted():
    result = await _service().extract(_make_docx(), "doc.docx", "")

    assert result.ok
    assert "Привет из DOCX" in result.text
    assert "Ячейка A | Ячейка B" in result.text


async def test_xlsx_sheets_and_rows_are_extracted():
    result = await _service().extract(_make_xlsx(), "table.xlsx", "")

    assert result.ok
    assert "[Лист: Данные]" in result.text
    assert "Имя | Возраст" in result.text
    assert "Анна | 30" in result.text


async def test_pptx_slides_and_notes_are_extracted():
    result = await _service().extract(_make_pptx(), "slides.pptx", "")

    assert result.ok
    assert "[Слайд 1]" in result.text
    assert "Заголовок слайда" in result.text
    assert "Пункт первый" in result.text
    assert "Заметка докладчика" in result.text
    assert result.pages == 1


async def test_long_text_is_truncated():
    long_text = "а" * (MAX_DOCUMENT_CHARS + 500)
    result = await _service().extract(_make_docx(long_text), "long.docx", "")

    assert result.ok
    assert result.truncated
    assert len(result.text) == MAX_DOCUMENT_CHARS


# --- OCR for scanned PDFs --------------------------------------------------


@pytest.mark.skipif(
    shutil.which("pdftoppm") is None,
    reason="poppler-utils (pdftoppm) is not installed",
)
async def test_scanned_pdf_uses_ocr():
    ocr = _FakeOcr(text="Скан страницы")
    result = await _service(ocr).extract(_make_pdf(""), "scan.pdf", "application/pdf")

    assert result.ok
    assert result.ocr_used
    assert "Скан страницы" in result.text
    assert "[Страница 1]" in result.text
    assert ocr.calls == 1


async def test_scanned_pdf_without_ocr_reports_disabled():
    result = await _service(_FakeOcr(enabled=False)).extract(
        _make_pdf(""), "scan.pdf", "application/pdf"
    )

    assert not result.ok
    assert result.error_code == "ocr_disabled"


async def test_scanned_pdf_ocr_failure_is_reported():
    ocr = _FakeOcr(ok=False, error_code="http_500")
    result = await _service(ocr).extract(_make_pdf(""), "scan.pdf", "application/pdf")

    assert not result.ok
    assert result.error_code == "ocr_failed"


# --- error handling --------------------------------------------------------


async def test_corrupted_pdf_is_reported_not_raised():
    result = await _service().extract(b"not a pdf", "bad.pdf", "application/pdf")

    assert not result.ok
    assert result.error_code == "parse_error"


async def test_corrupted_docx_is_reported_not_raised():
    result = await _service().extract(b"not a zip", "bad.docx", "")

    assert not result.ok
    assert result.error_code == "parse_error"


async def test_encrypted_pdf_is_reported():
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("secret")
    buffer = BytesIO()
    writer.write(buffer)

    result = await _service().extract(buffer.getvalue(), "locked.pdf", "application/pdf")

    assert not result.ok
    assert result.error_code == "encrypted"


async def test_unsupported_type_is_reported():
    result = await _service().extract(b"data", "archive.zip", "application/zip")

    assert not result.ok
    assert result.error_code == "unsupported"


async def test_empty_document_is_reported():
    result = await _service().extract(b"", "empty.pdf", "application/pdf")

    assert not result.ok
    assert result.error_code == "empty"


# --- prompt and user-facing messages --------------------------------------


def test_build_document_prompt_includes_metadata_and_question():
    extraction = DocumentExtraction(
        ok=True,
        text="Содержимое документа",
        pages=3,
        ocr_used=True,
        truncated=True,
    )
    prompt = _build_document_prompt("report.pdf", extraction, "Сделай краткое резюме")

    assert prompt.startswith("[Документ: report.pdf, страниц: 3, OCR, текст обрезан]")
    assert "Содержимое документа" in prompt
    assert prompt.endswith("Вопрос: Сделай краткое резюме")


def test_build_document_prompt_without_question():
    extraction = DocumentExtraction(ok=True, text="Текст")
    prompt = _build_document_prompt("doc.docx", extraction, "")

    assert prompt == "[Документ: doc.docx]\nТекст"


def test_document_error_messages_are_friendly():
    assert "OCR" in _document_error_text(
        DocumentExtraction(ok=False, error_code="ocr_disabled")
    )
    assert "паролем" in _document_error_text(
        DocumentExtraction(ok=False, error_code="encrypted")
    )
    assert "распознать" in _document_error_text(
        DocumentExtraction(ok=False, error_code="ocr_failed")
    )
    assert "повреждён" in _document_error_text(
        DocumentExtraction(ok=False, error_code="parse_error")
    )
