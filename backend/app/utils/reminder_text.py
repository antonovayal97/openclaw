"""Natural-language reminder helpers shared by the bot and OpenClaw client.

The agent is instructed (per request, only when the user message looks like a
reminder request) to append a machine-readable line:

    REMINDER: <ISO-8601 datetime with offset> | <reminder text>

For repeating reminders an optional third segment with ``repeat=<rule>`` is
appended (``repeat=daily``, ``repeat=every:2d``, ``repeat=weekdays``, ...;
see :mod:`app.utils.recurrence`):

    REMINDER: 2026-12-26T09:00:00+03:00 | принять витамины | repeat=daily

The bot extracts and strips these lines, creates the reminders, and shows a
confirmation. A deterministic fallback handles simple command-like phrasings
("напомни через 10 минут ...", "напоминай каждый день в 9 ...") if the agent
did not emit the line.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import NamedTuple

from app.utils.recurrence import normalize_recurrence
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
REPEAT_FIELD_RE = re.compile(r"(?i)^repeat\s*[=:]\s*(.+?)\s*$")

REMINDER_DIRECTIVE = (
    "[Системно (ClawSaaS): напоминания. Если пользователь просит создать "
    "напоминание (например, «напомни завтра в 9 про встречу»), добавь в конец "
    "ответа отдельную строку строго в формате:\n"
    "REMINDER: <дата-время ISO-8601 с часовым поясом> | <текст напоминания>\n"
    "Если пользователь просит повторяющееся напоминание («каждый день», "
    "«через день», «по будням», «каждую неделю», «каждый месяц», «каждый "
    "год»), добавь третий параметр repeat:\n"
    "REMINDER: <дата-время ISO-8601> | <текст напоминания> | "
    "repeat=<daily|weekdays|weekly|monthly|yearly|every:Nd|every:Nw>\n"
    "repeat=daily — каждый день, every:2d — через день, every:Nd — каждые N "
    "дней, every:Nw — каждые N недель. Первое время — ближайший будущий "
    "момент срабатывания.\n"
    "Текущее время (UTC): {now_utc}\n"
    "Часовой пояс пользователя: {tz}\n"
    "Текущее локальное время пользователя: {now_local}\n"
    "Примеры:\n"
    "REMINDER: 2026-12-26T09:00:00+03:00 | позвонить маме\n"
    "REMINDER: 2026-12-26T09:00:00+03:00 | принять витамины | repeat=daily\n"
    "Не добавляй эту строку, если пользователь не просит напоминание.]"
)


class ReminderSpec(NamedTuple):
    """One ``REMINDER:`` directive parsed from an agent reply."""

    when: str
    text: str
    recurrence: str | None = None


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


def _parse_pipe_payload(payload: str) -> ReminderSpec | None:
    parts = [part.strip() for part in payload.split("|")]
    if len(parts) < 2:
        return None
    when_text = parts[0]
    text_parts = parts[1:]
    recurrence: str | None = None
    if len(text_parts) >= 2:
        m = REPEAT_FIELD_RE.match(text_parts[-1])
        if m:
            recurrence = normalize_recurrence(m.group(1))
            text_parts = text_parts[:-1]
    reminder_text = " | ".join(text_parts).strip()
    if not when_text or not reminder_text:
        return None
    return ReminderSpec(when_text, reminder_text, recurrence)


def _parse_json_payload(data: dict) -> ReminderSpec | None:
    when_text = str(data.get("when") or data.get("due_at") or "").strip()
    reminder_text = str(
        data.get("text") or data.get("message") or data.get("title") or ""
    ).strip()
    if not when_text or not reminder_text:
        return None
    raw_repeat = (
        data.get("repeat") or data.get("recurrence") or data.get("rule") or ""
    )
    recurrence = normalize_recurrence(str(raw_repeat)) if raw_repeat else None
    return ReminderSpec(when_text, reminder_text, recurrence)


def extract_reminder_directives(
    reply_text: str,
) -> tuple[str, list[ReminderSpec]]:
    """Extract ``REMINDER:`` lines from an agent reply.

    Returns ``(cleaned_reply, [ReminderSpec, ...])``. The directive lines are
    removed from the visible reply.
    """
    reminders: list[ReminderSpec] = []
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
                spec = _parse_json_payload(data)
                if spec is not None:
                    reminders.append(spec)
                    continue
            if is_english:
                continue
            cleaned_lines.append(line)
            continue
        spec = _parse_pipe_payload(payload)
        if spec is not None:
            reminders.append(spec)
            continue
        if is_english:
            # Malformed REMINDER line: drop it instead of leaking it to the user.
            continue
        cleaned_lines.append(line)
    cleaned = "\n".join(cleaned_lines).strip()
    return cleaned, reminders
