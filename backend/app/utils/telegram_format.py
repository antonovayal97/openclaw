"""Markdown → Telegram HTML formatting for agent replies.

The bot sends messages with ``parse_mode=HTML``. Agent replies are Markdown
(``**bold**``, ``[label](url)``, headings, code fences), so sending them raw
shows literal asterisks and unclickable links. This module converts the
supported Markdown subset into Telegram-safe HTML and splits long messages
without breaking tags.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urlsplit

MAX_MESSAGE_LENGTH = 4096

_PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w.+-]*)\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?")
_HR_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(\s*((?:[^()\s]|\([^()\s]*\))+)"
    r"(?:\s+[\"'][^\"']*[\"'])?\s*\)"
)
_BARE_URL_RE = re.compile(r"https?://[^\s<>\x00]+")
_TAG_TOKEN_RE = re.compile(r"(<[^>]+>)")
_TAG_NAME_RE = re.compile(r"</?\s*([a-zA-Z][a-zA-Z0-9-]*)")
_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "tg", "mailto", "tel"})


def _safe_url(url: str) -> str | None:
    """Return ``url`` when its scheme is safe for a Telegram link."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() in _ALLOWED_URL_SCHEMES:
        return url
    return None


def _restore_placeholders(text: str, placeholders: list[str]) -> str:
    def repl(match: re.Match[str]) -> str:
        index = int(match.group(1))
        if 0 <= index < len(placeholders):
            return placeholders[index]
        return match.group(0)

    return _PLACEHOLDER_RE.sub(repl, text)


_HTML_TAG_RE = re.compile(r"</?([a-zA-Z][a-zA-Z0-9-]*)[^>]*>")


def _tags_balanced(text: str) -> bool:
    stack: list[str] = []
    for match in _HTML_TAG_RE.finditer(text):
        tag = match.group(0)
        name = match.group(1).lower()
        if tag.startswith("</"):
            if not stack or stack[-1] != name:
                return False
            stack.pop()
        elif not tag.endswith("/>"):
            stack.append(name)
    return not stack


def _apply_emphasis(text: str) -> str:
    """Apply inline emphasis to already HTML-escaped text."""
    original = text
    text = re.sub(r"\*\*(.+?)\*(.+?)\*\*\*", r"<b>\1<i>\2</i></b>", text)
    text = re.sub(r"\*(.+?)\*\*(.+?)\*\*\*", r"<i>\1<b>\2</b></i>", text)
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b><i>\1</i></b>", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"<b>\1</b>", text)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(?!_)(.+?)(?<!_)_(?!\w)", r"<i>\1</i>", text)
    if not _tags_balanced(text):
        return original
    return text


def _format_inline(text: str, *, allow_links: bool = True) -> str:
    """Convert inline Markdown to Telegram HTML."""
    placeholders: list[str] = []

    def stash(value: str) -> str:
        placeholders.append(value)
        return f"\x00{len(placeholders) - 1}\x00"

    def code_repl(match: re.Match[str]) -> str:
        return stash(f"<code>{html.escape(match.group(1))}</code>")

    text = _INLINE_CODE_RE.sub(code_repl, text)

    if allow_links:

        def link_repl(match: re.Match[str]) -> str:
            label = _format_inline(match.group(1), allow_links=False)
            safe = _safe_url(match.group(2).strip())
            if safe is None:
                return stash(label)
            href = html.escape(safe, quote=True)
            return stash(f'<a href="{href}">{label}</a>')

        text = _LINK_RE.sub(link_repl, text)

    text = html.escape(text)

    if allow_links:

        def url_repl(match: re.Match[str]) -> str:
            raw = match.group(0)
            trailing = ""
            while raw and raw[-1] in ".,;:!?)]}":
                trailing = raw[-1] + trailing
                raw = raw[:-1]
            if not raw:
                return match.group(0)
            return stash(f'<a href="{raw}">{raw}</a>') + trailing

        text = _BARE_URL_RE.sub(url_repl, text)

    text = _apply_emphasis(text)
    return _restore_placeholders(text, placeholders)


def markdown_to_telegram_html(text: str) -> str:
    """Convert the agent's Markdown reply to Telegram HTML."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]

        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            lang = fence.group(2)
            closing = re.compile(
                r"^\s*"
                + re.escape(marker[0])
                + "{"
                + str(len(marker))
                + r",}\s*$"
            )
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not closing.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            code = html.escape("\n".join(code_lines))
            if lang and re.fullmatch(r"[A-Za-z0-9_+.-]+", lang):
                out.append(
                    f'<pre><code class="language-{html.escape(lang)}">'
                    f"{code}</code></pre>"
                )
            else:
                out.append(f"<pre>{code}</pre>")
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            out.append(f"<b>{_format_inline(heading.group(2))}</b>")
            i += 1
            continue

        if _QUOTE_RE.match(line):
            quote_lines: list[str] = []
            while i < len(lines) and _QUOTE_RE.match(lines[i]):
                quote_lines.append(_QUOTE_RE.sub("", lines[i], count=1))
                i += 1
            out.append(
                "<blockquote>"
                + "\n".join(_format_inline(q) for q in quote_lines)
                + "</blockquote>"
            )
            continue

        if _HR_RE.match(line):
            out.append("──────────")
            i += 1
            continue

        bullet = _BULLET_RE.match(line)
        if bullet:
            out.append(f"{bullet.group(1)}• {_format_inline(bullet.group(2))}")
            i += 1
            continue

        out.append(_format_inline(line))
        i += 1

    return "\n".join(out)


def _visible_text(chunk: str) -> str:
    return re.sub(r"<[^>]+>", "", chunk).strip()


def _hard_cut(text: str, available: int) -> int:
    """Cut at ``available`` without splitting an HTML entity in half."""
    cut = available
    amp = text.rfind("&", max(0, cut - 10), cut)
    if amp != -1 and ";" not in text[amp:cut]:
        cut = amp
    return max(1, cut)


def split_telegram_html(
    text: str, limit: int = MAX_MESSAGE_LENGTH
) -> list[str]:
    """Split Telegram HTML into chunks without cutting tags in half.

    Open tags are closed at the end of a chunk and reopened at the start of
    the next one, so every chunk is valid HTML on its own.
    """
    if len(text) <= limit:
        return [text]

    tokens = _TAG_TOKEN_RE.split(text)
    chunks: list[str] = []
    stack: list[tuple[str, str]] = []
    current: list[str] = []
    current_len = 0
    has_content = False

    def closing_tags() -> str:
        return "".join(f"</{name}>" for name, _ in reversed(stack))

    def reopen_tags() -> str:
        return "".join(tag for _, tag in stack)

    def flush() -> None:
        nonlocal current, current_len, has_content
        current.append(closing_tags())
        chunks.append("".join(current))
        current = [reopen_tags()]
        current_len = sum(len(part) for part in current)
        has_content = False

    for token in tokens:
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            name_match = _TAG_NAME_RE.match(token)
            name = name_match.group(1).lower() if name_match else ""
            is_closing = token.startswith("</")
            is_self_closing = token.endswith("/>") or name in {"br", "hr"}
            if (
                current_len + len(token) + len(closing_tags()) > limit
                and has_content
            ):
                flush()
            if is_closing:
                for idx in range(len(stack) - 1, -1, -1):
                    if stack[idx][0] == name:
                        del stack[idx]
                        break
                current.append(token)
                current_len += len(token)
                has_content = True
            else:
                if not is_self_closing:
                    stack.append((name, token))
                current.append(token)
                current_len += len(token)
            continue

        remaining = token
        while remaining:
            available = limit - current_len - len(closing_tags()) - 8
            if available <= 0:
                if has_content:
                    flush()
                    continue
                available = max(1, limit - current_len)
            if len(remaining) <= available:
                current.append(remaining)
                current_len += len(remaining)
                has_content = True
                break
            cut = remaining.rfind("\n", 0, available)
            if cut <= 0:
                cut = remaining.rfind(" ", 0, available)
            if cut <= 0:
                cut = _hard_cut(remaining, available)
            current.append(remaining[:cut])
            current_len += cut
            has_content = True
            flush()
            remaining = remaining[cut:]
            if remaining.startswith(("\n", " ")):
                remaining = remaining[1:]

    if current:
        current.append(closing_tags())
        chunks.append("".join(current))

    return [chunk for chunk in chunks if _visible_text(chunk)]
