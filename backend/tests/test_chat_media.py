"""Delivery of agent-generated media referenced in chat replies.

The agent saves generated files into its OpenClaw workspace and mentions
them in replies — sometimes as ``file://`` links or ``MEDIA:`` directives,
sometimes as bare filenames ("Файл: moon.jpg"). All of these must reach
the user; the same file referenced twice must be sent only once.
"""

from app.bot.handlers.chat import (
    _claims_media_without_attachment,
    _deliver_gateway_media,
    _deliver_images,
    _deliver_referenced_files,
    _extract_file_references,
    _redact_internal_names,
    _resolve_workspace_file,
    _strip_file_references,
)


class _FakeMessage:
    """Records what the handler tries to send to the chat."""

    def __init__(self) -> None:
        self.photos: list = []
        self.documents: list = []

    async def answer_photo(self, photo, **kwargs):
        self.photos.append(photo)

    async def answer_document(self, document, **kwargs):
        self.documents.append(document)


# --- reference extraction -------------------------------------------------


def test_extract_bare_filename():
    assert _extract_file_references("Готово! Файл: moon.jpg") == ["moon.jpg"]


def test_extract_bare_filename_with_subdirectory():
    refs = _extract_file_references("saved at images/moon.png")
    assert refs == ["images/moon.png"]


def test_extract_all_reference_kinds():
    text = (
        "[отчёт](file:///home/u/.openclaw/workspace/report.pdf) "
        "MEDIA:file:///home/u/.openclaw/workspace/photo.png "
        "и moon.jpg"
    )
    refs = _extract_file_references(text)
    assert "file:///home/u/.openclaw/workspace/report.pdf" in refs
    assert "file:///home/u/.openclaw/workspace/photo.png" in refs
    assert "moon.jpg" in refs


def test_extract_ignores_urls_and_paths():
    # URLs and absolute paths are handled by the gateway/inline-image
    # paths, not here: the lookbehind blocks matches glued to "/".
    assert _extract_file_references("https://cdn.example.com/img/moon.jpg") == []
    assert _extract_file_references("/var/data/moon.jpg") == []
    # Bare extension without a name is not a reference.
    assert _extract_file_references("поддерживаются .pdf файлы") == []
    # A standalone token with an extension is a reference, even if odd.
    assert _extract_file_references("catmoon.jpg") == ["catmoon.jpg"]


def test_extract_ignores_agent_config_files():
    # The agent lists its own workspace files in prose (often in backticks).
    # Those are not deliverables: they must not be sent or stripped.
    text = (
        "В хранилище: `AGENTS.md`, `SOUL.md`, `USER.md`, `IDENTITY.md`, "
        "`BOOTSTRAP.md`, `memory/`, `skills/`."
    )
    assert _extract_file_references(text) == []


def test_extract_label_still_delivers_text_file():
    # Text files are delivered only via the explicit delivery label.
    assert _extract_file_references("Готово. Файл: notes.txt") == ["notes.txt"]
    assert _extract_file_references("Готово. Файл: report.md") == ["report.md"]


# --- display stripping -----------------------------------------------------
# The system prompt has the agent append "Файл: <name>" so the bot can locate
# and send the generated file. The file is delivered as a photo/document, so
# the label and name must not appear in the visible reply.


def test_strip_removes_file_label_and_trailing_blank_line():
    text = (
        "Готово — квадратное изображение солнца: яркое солнце в небе. "
        "1024×1024.\n\nФайл: sun.jpg"
    )
    assert _strip_file_references(text) == (
        "Готово — квадратное изображение солнца: яркое солнце в небе. 1024×1024."
    )


def test_strip_removes_bare_filename():
    assert _strip_file_references("Сохранено moon.jpg") == "Сохранено"


def test_strip_keeps_quoted_source_title():
    # The agent quotes a knowledge-base source title like «Резюме.pdf».
    # That is a mention, not a generated file, so it must stay in the reply.
    text = "Аял, вот сжатая версия твоего резюме по «Резюме.pdf»."
    assert _strip_file_references(text) == text


def test_extract_ignores_quoted_source_title():
    assert _extract_file_references("по «Резюме.pdf»") == []
    assert _extract_file_references('по "Резюме.pdf"') == []


def test_strip_keeps_agent_config_files():
    text = "В хранилище: `AGENTS.md` и `SOUL.md`."
    assert _strip_file_references(text) == text


def test_redact_internal_names_hides_workspace_files():
    text = (
        "Только служебное:\n"
        "- `AGENTS.md`, `SOUL.md`, `IDENTITY.md`, `USER.md`, `BOOTSTRAP.md`\n"
        "- папки `skills/`, `.agents/skills/`, `.openclaw/` и `memory/`"
    )
    redacted = _redact_internal_names(text)
    for name in (
        "AGENTS.md",
        "SOUL.md",
        "IDENTITY.md",
        "USER.md",
        "BOOTSTRAP.md",
        "skills/",
        ".agents/skills/",
        ".openclaw/",
        "memory/",
    ):
        assert name not in redacted


def test_redact_internal_names_leaves_regular_text():
    text = "Готово, файл moon.jpg отправлен."
    assert _redact_internal_names(text) == text


def test_strip_keeps_description_around_label():
    assert _strip_file_references("Вот солнце. Файл: sun.jpg") == "Вот солнце."


def test_strip_file_link_replaced_by_name():
    text = "[отчёт](file:///home/u/.openclaw/workspace/report.pdf)"
    assert _strip_file_references(text) == "отчёт"


def test_strip_media_directive_removed():
    text = "Готово MEDIA:file:///home/u/.openclaw/workspace/photo.png"
    assert _strip_file_references(text) == "Готово"


def test_strip_leaves_resolution_text_untouched():
    text = "Полное разрешение — 1024×1024 пикселей."
    assert _strip_file_references(text) == text


# --- workspace resolution -------------------------------------------------


def test_resolve_bare_name_inside_workspace(tmp_path):
    (tmp_path / "moon.jpg").write_bytes(b"x")
    assert _resolve_workspace_file("moon.jpg", tmp_path) == (tmp_path / "moon.jpg").resolve()


def test_resolve_file_url_inside_workspace(tmp_path):
    (tmp_path / "moon.jpg").write_bytes(b"x")
    ref = f"file://{tmp_path}/moon.jpg"
    assert _resolve_workspace_file(ref, tmp_path) == (tmp_path / "moon.jpg").resolve()


def test_resolve_rejects_traversal_and_missing(tmp_path):
    (tmp_path / "moon.jpg").write_bytes(b"x")
    assert _resolve_workspace_file("../../etc/passwd", tmp_path) is None
    assert _resolve_workspace_file("file:///etc/passwd", tmp_path) is None
    assert _resolve_workspace_file("missing.jpg", tmp_path) is None
    assert _resolve_workspace_file("file://", tmp_path) is None


# --- delivery -------------------------------------------------------------


async def test_deliver_bare_image_as_photo(tmp_path):
    (tmp_path / "moon.jpg").write_bytes(b"\xff\xd8fake-jpeg-bytes")
    message = _FakeMessage()

    await _deliver_referenced_files(
        message, "Да, готово — луна сгенерирована. Файл: moon.jpg", str(tmp_path), set()
    )

    assert len(message.photos) == 1
    assert message.photos[0].filename == "moon.jpg"
    assert message.documents == []


async def test_deliver_same_file_twice_sends_once(tmp_path):
    (tmp_path / "moon.jpg").write_bytes(b"\xff\xd8fake-jpeg-bytes")
    message = _FakeMessage()
    text = (
        f"[moon.jpg](file://{tmp_path}/moon.jpg) и moon.jpg — ещё раз moon.jpg"
    )

    await _deliver_referenced_files(message, text, str(tmp_path), set())

    assert len(message.photos) == 1


async def test_deliver_document_as_document(tmp_path):
    (tmp_path / "report.pdf").write_bytes(b"%PDF-1.4 fake")
    message = _FakeMessage()

    await _deliver_referenced_files(message, "Вот отчёт: report.pdf", str(tmp_path), set())

    assert len(message.documents) == 1
    assert message.documents[0].filename == "report.pdf"
    assert message.photos == []


async def test_deliver_missing_file_sends_nothing(tmp_path):
    message = _FakeMessage()

    await _deliver_referenced_files(
        message, "Файл moon.jpg не найден", str(tmp_path), set()
    )

    assert message.photos == []
    assert message.documents == []


async def test_deliver_does_not_send_agent_config_files(tmp_path):
    # Regression: mentioning the agent's own workspace files in a reply used
    # to send AGENTS.md/SOUL.md/... to the user and strip their names from
    # the text (leaving empty backticks).
    (tmp_path / "AGENTS.md").write_text("rules", encoding="utf-8")
    (tmp_path / "SOUL.md").write_text("soul", encoding="utf-8")
    message = _FakeMessage()

    referenced, delivered = await _deliver_referenced_files(
        message,
        "В хранилище: `AGENTS.md`, `SOUL.md`.",
        str(tmp_path),
        set(),
    )

    assert referenced == 0
    assert delivered == 0
    assert message.documents == []
    assert message.photos == []


async def test_deliver_labeled_text_file_as_document(tmp_path):
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    message = _FakeMessage()

    referenced, delivered = await _deliver_referenced_files(
        message, "Готово. Файл: notes.txt", str(tmp_path), set()
    )

    assert referenced == 1
    assert delivered == 1
    assert len(message.documents) == 1
    assert message.documents[0].filename == "notes.txt"


async def test_deliver_skips_internal_config_file_even_with_label(tmp_path):
    (tmp_path / "AGENTS.md").write_text("rules", encoding="utf-8")
    message = _FakeMessage()

    referenced, delivered = await _deliver_referenced_files(
        message, "Файл: AGENTS.md", str(tmp_path), set()
    )

    assert referenced == 0
    assert delivered == 0
    assert message.documents == []


async def test_deliver_skips_files_in_internal_dirs(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "notes.md").write_text("x", encoding="utf-8")
    message = _FakeMessage()

    referenced, delivered = await _deliver_referenced_files(
        message, "Файл: memory/notes.md", str(tmp_path), set()
    )

    assert referenced == 0
    assert delivered == 0
    assert message.documents == []


async def test_deliver_inline_data_url_image():
    import base64

    message = _FakeMessage()
    payload = base64.b64encode(b"\x89PNG fake").decode()

    await _deliver_images(message, [f"data:image/png;base64,{payload}"])

    assert len(message.photos) == 1
    assert message.photos[0].filename == "image.png"


async def test_deliver_inline_http_url_image():
    message = _FakeMessage()

    await _deliver_images(message, ["https://example.com/moon.jpg"])

    assert message.photos == ["https://example.com/moon.jpg"]


async def test_deliver_local_path_image_is_skipped():
    message = _FakeMessage()

    await _deliver_images(message, ["/home/u/.openclaw/workspace/moon.jpg"])

    assert message.photos == []


async def test_deliver_outside_workspace_sends_nothing(tmp_path):
    outside = tmp_path.parent / "outside-secret.jpg"
    outside.write_bytes(b"secret")
    try:
        message = _FakeMessage()
        await _deliver_referenced_files(
            message, f"file://{outside}", str(tmp_path / "workspace"), set()
        )
        assert message.photos == []
    finally:
        outside.unlink(missing_ok=True)


# --- cross-path content deduplication ------------------------------------


class _FakeOpenClaw:
    """Minimal stand-in for OpenClawService.fetch_media."""

    def __init__(self, media: tuple[bytes, str] | None):
        self._media = media

    async def fetch_media(self, media_path: str):
        return self._media


class _FakeServices:
    def __init__(self, media):
        self.openclaw = _FakeOpenClaw(media)


async def test_workspace_file_and_gateway_media_same_content_sent_once(tmp_path):
    # The agent references the same image both as a workspace file and via a
    # gateway media link; the user must receive it exactly once.
    import hashlib

    data = b"\xff\xd8\xff\xe0same-image-bytes"
    (tmp_path / "laptop.jpg").write_bytes(data)
    message = _FakeMessage()
    sent_hashes: set[bytes] = set()
    text = (
        "Готово. Файл: laptop.jpg "
        "[/api/chat/media/outgoing/abc/full](/api/chat/media/outgoing/abc/full)"
    )

    await _deliver_referenced_files(message, text, str(tmp_path), sent_hashes)
    await _deliver_gateway_media(
        message, _FakeServices((data, "image/jpeg")), text, sent_hashes
    )

    assert len(message.photos) == 1
    assert hashlib.sha256(data).digest() in sent_hashes


async def test_gateway_media_skipped_when_content_already_sent(tmp_path):
    import hashlib

    data = b"\xff\xd8\xff\xe0already-sent"
    message = _FakeMessage()
    sent_hashes = {hashlib.sha256(data).digest()}
    text = "[/api/chat/media/outgoing/abc/full](/api/chat/media/outgoing/abc/full)"

    await _deliver_gateway_media(
        message, _FakeServices((data, "image/jpeg")), text, sent_hashes
    )

    assert message.photos == []


async def test_gateway_media_different_content_still_sent(tmp_path):
    message = _FakeMessage()
    sent_hashes = {b"other-content-hash"}
    text = "[/api/chat/media/outgoing/abc/full](/api/chat/media/outgoing/abc/full)"

    await _deliver_gateway_media(
        message, _FakeServices((b"\xff\xd8new-image", "image/jpeg")), text, sent_hashes
    )

    assert len(message.photos) == 1


# --- delivery outcome counts ----------------------------------------------
# The handlers return (referenced, delivered) so _process can tell the user
# when the agent referenced media that never reached the chat, instead of
# failing silently. referenced > 0 with delivered == 0 is the failure signal.


async def test_deliver_referenced_returns_counts(tmp_path):
    (tmp_path / "moon.jpg").write_bytes(b"\xff\xd8fake-jpeg-bytes")
    message = _FakeMessage()

    referenced, delivered = await _deliver_referenced_files(
        message, "Готово. Файл: moon.jpg", str(tmp_path), set()
    )

    assert referenced == 1
    assert delivered == 1
    assert len(message.photos) == 1


async def test_deliver_missing_file_reports_zero_delivered(tmp_path):
    message = _FakeMessage()

    referenced, delivered = await _deliver_referenced_files(
        message, "Файл: moon.jpg не найден", str(tmp_path), set()
    )

    assert referenced == 1
    assert delivered == 0
    assert message.photos == []


async def test_no_references_reports_zero_counts(tmp_path):
    message = _FakeMessage()

    referenced, delivered = await _deliver_referenced_files(
        message, "Просто текст без вложений", str(tmp_path), set()
    )

    assert referenced == 0
    assert delivered == 0


async def test_failed_send_does_not_block_gateway_fallback(tmp_path):
    # A workspace file whose Telegram send fails must NOT be recorded as
    # delivered, so the gateway-media fallback for the same image is still
    # attempted: the dedup hash is only added after a successful send.
    import hashlib

    data = b"\xff\xd8\xff\xe0same-image-bytes"
    (tmp_path / "img.jpg").write_bytes(data)

    class _FailingMessage(_FakeMessage):
        async def answer_photo(self, photo, **kwargs):
            raise RuntimeError("telegram unavailable")

    message = _FailingMessage()
    sent_hashes: set[bytes] = set()

    referenced, delivered = await _deliver_referenced_files(
        message, "Файл: img.jpg", str(tmp_path), sent_hashes
    )

    assert referenced == 1
    assert delivered == 0
    assert hashlib.sha256(data).digest() not in sent_hashes

    fallback_message = _FakeMessage()
    gw_referenced, gw_delivered = await _deliver_gateway_media(
        fallback_message,
        _FakeServices((data, "image/jpeg")),
        "[img](/api/chat/media/outgoing/abc/full)",
        sent_hashes,
    )

    assert gw_referenced == 1
    assert gw_delivered == 1
    assert len(fallback_message.photos) == 1


# --- claimed-media-without-attachment detection -----------------------------
#
# The delivery warnings only cover references that failed to deliver. The
# failure mode AGENTS.md calls a false promise — the reply claims an image
# ("Готово — звёздное небо ... 1376×768") while referencing no file at all —
# used to reach the user as plain text with no photo and no warning.


def test_incident_reply_is_detected():
    # The exact reported failure: image described, resolution stated, no
    # file referenced, and the user asked for an image.
    assert _claims_media_without_attachment(
        "Готово — звёздное небо: плотное звёздное поле, дуга Млечного Пути "
        "через весь кадр, тёмные горные силуэты внизу. 1376×768.",
        "сгенерируй картинку звезд",
        refs_total=0,
    )


def test_explicit_claim_is_detected():
    assert _claims_media_without_attachment(
        "Вот картинка, как ты просил.", "нарисуй что-нибудь", refs_total=0
    )
    assert _claims_media_without_attachment(
        "Я сгенерировал изображение.", "сделай картинку", refs_total=0
    )


def test_bare_resolution_without_media_request_is_not_detected():
    # Ordinary resolution talk must not trigger the warning.
    assert not _claims_media_without_attachment(
        "Full HD — это 1920×1080 пикселей.",
        "какое разрешение у Full HD?",
        refs_total=0,
    )


def test_honest_refusal_is_not_detected():
    assert not _claims_media_without_attachment(
        "К сожалению, у меня нет инструмента генерации изображений.",
        "сгенерируй картинку",
        refs_total=0,
    )


def test_reference_present_defers_to_regular_warning():
    # refs > 0 is handled by the "referenced but undelivered" warning.
    assert not _claims_media_without_attachment(
        "Вот картинка: moon.jpg", "сгенерируй картинку", refs_total=1
    )


def test_completion_marker_with_resolution_is_detected():
    # Bare-subject request ("закат над морем") contains no media words; the
    # "Готово ... WxH" report shape must still be caught.
    assert _claims_media_without_attachment(
        "Готово — закат над морем: солнце у горизонта, розовое небо. 1376×768.",
        "закат над морем",
        refs_total=0,
    )


def test_resolution_answer_without_marker_is_not_detected():
    # An ordinary factual answer about resolutions must stay silent.
    assert not _claims_media_without_attachment(
        "4K — это примерно 3840×2160 пикселей.",
        "какое разрешение у 4K?",
        refs_total=0,
    )