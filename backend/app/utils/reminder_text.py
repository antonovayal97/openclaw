"""Natural-language reminder helpers shared by the bot and OpenClaw client.

The agent is instructed (per request, only when the user message looks like a
reminder request) to append a machine-readable line:

    REMINDER: <ISO-8601 datetime with offset> | <reminder text>

The bot extracts and strips these lines, creates the reminders, and shows a
confirmation. A deterministic fallback handles simple command-like phrasings
("напомни через 10 минут ...") if the agent did not emit the line.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from app.utils.timeparse import as_utc, get_timezone

REMINDER_TRIGGER_RE = re.compile(
    r"(?i)(?:\bнапомин|\bнапомн|\bremind|\bбудильник|\balarm\b)"
)
REMINDER_TRIGGER_PREFIX_RE = re.compile(
    r"^\s*(?:пожалуйста\s+)?"
    r"(?:напомни(?:ть)?|напоминание|напоминай|remind\s+me|remind|будильник|alarm)"
    r"(?:\s+мне)?\b[\s:,-]*",
    re.IGNORECASE,
)
REMINDER_PREFIX_RE = re.compile(
    r"^\s*(?:REMINDER|НАПОМИНАНИЕ)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)

REMINDER_DIRECTIVE = (
    "[Системно (ClawSaaS): напоминания. Если пользователь просит создать "
    "напоминание (например, «напомни завтра в 9 про встречу»), добавь в конец "
    "ответа отдельную строку строго в формате:\n"
    "REMINDER: <дата-время ISO-8601 с часовым поясом> | <текст напоминания>\n"
    "Текущее время (UTC): {now_utc}\n"
    "Часовой пояс пользователя: {tz}\n"
    "Текущее локальное время пользователя: {now_local}\n"
    "Пример: REMINDER: 2026-12-26T09:00:00+03:00 | позвонить маме\n"
    "Не добавляй эту строку, если пользователь не просит напоминание.]"
)


def looks_like_reminder_request(text: str) -> bool:
    """Cheap intent check used to attach the reminder directive to a request."""
    return bool(REMINDER_TRIGGER_RE.search(text or ""))


def strip_reminder_trigger(text: str) -> str:
    """Remove a leading "напомни"/"remind me" trigger for the fallback parser."""
    return REMINDER_TRIGGER_PREFIX_RE.sub("", text or "", count=1).strip()


def build_reminder_directive(
    tz_name: str, now: datetime | None = None
) -> str:
    now_utc = as_utc(now) if now is not None else datetime.now(timezone.utc)
    tz = get_timezone(tz_name)
    now_local = now_utc.astimezone(tz)
    return REMINDER_DIRECTIVE.format(
        now_utc=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        tz=tz_name or "UTC",
        now_local=now_local.strftime("%Y-%m-%d %H:%M"),
    )


def extract_reminder_directives(
    reply_text: str,
) -> tuple[str, list[tuple[str, str]]]:
    """Extract ``REMINDER:`` lines from an agent reply.

    Returns ``(cleaned_reply, [(when_text, reminder_text), ...])``. The
    directive lines are removed from the visible reply.
    """
    reminders: list[tuple[str, str]] = []
    cleaned_lines: list[str] = []
    for line in (reply_text or "").splitlines():
        m = REMINDER_PREFIX_RE.match(line)
        if not m:
            cleaned_lines.append(line)
            continue
        payload = m.group(1).strip()
        is_english = line.lstrip().upper().startswith("REMINDER")
        if payload.startswith("{"):
            try:
                data = json.loads(payload)
            except ValueError:
                data = None
            if isinstance(data, dict):
                when_text = str(
                    data.get("when") or data.get("due_at") or ""
                ).strip()
                reminder_text = str(
                    data.get("text")
                    or data.get("message")
                    or data.get("title")
                    or ""
                ).strip()
                if when_text and reminder_text:
                    reminders.append((when_text, reminder_text))
                    continue
            if is_english:
                continue
            cleaned_lines.append(line)
            continue
        if "|" in payload:
            when_text, _, reminder_text = payload.partition("|")
            when_text = when_text.strip()
            reminder_text = reminder_text.strip()
            if when_text and reminder_text:
                reminders.append((when_text, reminder_text))
            continue
        if is_english:
            # Malformed REMINDER line: drop it instead of leaking it to the user.
            continue
        cleaned_lines.append(line)
    cleaned = "\n".join(cleaned_lines).strip()
    return cleaned, reminders
