"""Detection and prompt cleanup for explicit image-generation requests.

OpenClaw's built-in ``image_generate`` tool runs in the background in chat
sessions: it returns a task id and delivers the finished image later through
the conversation channel. The HTTP chat-completions surface used by ClawSaaS
has no channel, so in a normal agent turn the generated file never reaches
the bot. Explicit image requests are therefore handled synchronously via the
Gateway ``/tools/invoke`` endpoint (see ``OpenClawService.generate_image``).

The detector is intentionally narrow: it matches direct requests ("нарисуй
кота", "сгенерируй картинку: ...", "generate an image of ..."), not ordinary
questions that merely mention images or generation.
"""

from __future__ import annotations

import re

_IMAGE_NOUN = (
    r"(?:картинк\w*|изображени\w*|фото\w*|рисун\w*|рендер\w*|иллюстраци\w*"
    r"|image|images|picture|photo|illustration|drawing|render|artwork|art)"
)

# Imperative drawing verbs are unambiguous ("нарисуй кота").
_DRAW_IMPERATIVE_RE = re.compile(
    r"(?is)(?:^|[\n\r.!?;:,]\s*)"
    r"(?:пожалуйста[,\s]+)?"
    r"(?:нарисуй(?:те)?|изобрази(?:те)?"
    r"|draw|render)(?:\b|$)"
)

# Generation verbs need an image noun ("сгенерируй картинку", "make an image").
_GENERATE_WITH_NOUN_RE = re.compile(
    r"(?is)(?:^|[\n\r.!?;:,]\s*)"
    r"(?:пожалуйста[,\s]+)?"
    r"(?:сгенерируй(?:те)?|создай(?:те)?|сделай(?:те)?"
    r"|generate|create|make)\b[^\n]{0,200}?" + _IMAGE_NOUN + r"\b"
)

# "сгенерируй кота" has no image noun but is still an image request; exclude
# clearly non-image generation targets (text, code, tables, plans, tasks).
_GENERATE_DIRECT_RE = re.compile(
    r"(?is)(?:^|[\n\r.!?;:,]\s*)"
    r"(?:пожалуйста[,\s]+)?"
    r"сгенерируй(?:те)?\b"
    r"(?!.*(?:текст|код|json|csv|таблиц|список|план|отч[её]т|письм|ответ"
    r"|стих|истори|заметк|задач|напомин|text|code|table|list|plan|report"
    r"|letter|answer|poem|story|note|task|reminder))"
)

# Polite question forms ("можешь нарисовать кота?", "could you generate an image?").
_QUESTION_DRAW_RE = re.compile(
    r"(?is)\b(?:можешь|можете|можно|could you|can you)\s+"
    r"(?:пожалуйста[,\s]+)?"
    r"(?:нарисовать|изобразить|draw|render)\b"
)
_QUESTION_GENERATE_RE = re.compile(
    r"(?is)\b(?:можешь|можете|можно|could you|can you)\s+"
    r"(?:пожалуйста[,\s]+)?"
    r"(?:сгенерировать|создать|сделать|generate|create|make)\b"
    r"[^\n]{0,200}?" + _IMAGE_NOUN + r"\b"
)

_REQUEST_PATTERNS = (
    _DRAW_IMPERATIVE_RE,
    _GENERATE_WITH_NOUN_RE,
    _GENERATE_DIRECT_RE,
    _QUESTION_DRAW_RE,
    _QUESTION_GENERATE_RE,
)

# Leading phrases stripped from the request before it is sent to the image
# generator. Applied at most once each and only when they match at the start.
_PROMPT_PREFIX_PATTERNS = (
    r"^\s*(?:пожалуйста[,\s]+)?(?:можешь|можете|можно|could you|can you)\s+",
    r"^\s*(?:нарисуй(?:те)?|нарисовать|изобрази(?:те)?|изобразить"
    r"|сгенерируй(?:те)?|сгенерировать|создай(?:те)?|создать"
    r"|сделай(?:те)?|сделать|generate|create|make|draw|render)\b",
    r"^\s*(?:мне\s+|me\s+)?",
    r"^\s*(?:картинку|изображение|фото|рисунок|рендер|иллюстрацию|арт"
    r"|an?\s+|the\s+)",
    r"^\s*(?:image|images|picture|photo|drawing|illustration|render|artwork|art)\b",
    r"^\s*(?:of|с|со|на|про|в\s+стиле|in\s+the\s+style\s+of)\s+",
    r"^\s*[:\-—–,]\s*",
)


def looks_like_image_request(text: str) -> bool:
    """True when ``text`` is a direct request to generate or draw an image."""
    if not text or not text.strip():
        return False
    return any(pattern.search(text) for pattern in _REQUEST_PATTERNS)


def extract_image_prompt(text: str) -> str:
    """Return the description part of an image request.

    Strips a leading trigger phrase ("Сгенерируй картинку:", "нарисуй",
    "generate an image of") so the image model receives the subject instead
    of the command. Falls back to the original text when the result would be
    empty.
    """
    original = (text or "").strip()
    prompt = original
    for pattern in _PROMPT_PREFIX_PATTERNS:
        updated = re.sub(pattern, "", prompt, count=1, flags=re.IGNORECASE)
        if updated != prompt:
            prompt = updated.strip()
    return prompt or original