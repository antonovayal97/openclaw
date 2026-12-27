"""Parsing of user-supplied reminder times.

Supported forms:
  * relative: "через 10 минут", "2h", "1d", "через час"
  * absolute: "завтра 09:00", "26.12.2026 18:30", "26.12 18:30",
    "2026-12-26 10:00", "10:30", ISO-8601
  * day words: "сегодня", "завтра", "послезавтра" (default 09:00)

All results are UTC-aware datetimes. Naive input is interpreted in the
user's timezone (IANA name, default UTC).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "UTC"
DEFAULT_REMINDER_HOUR = 9

_UNIT_SECONDS = {
    "s": 1,
    "сек": 1,
    "секунда": 1,
    "секунды": 1,
    "секунд": 1,
    "секунду": 1,
    "m": 60,
    "мин": 60,
    "минута": 60,
    "минуты": 60,
    "минут": 60,
    "минуту": 60,
    "h": 3600,
    "ч": 3600,
    "час": 3600,
    "часа": 3600,
    "часов": 3600,
    "d": 86400,
    "д": 86400,
    "день": 86400,
    "дня": 86400,
    "дней": 86400,
    "w": 604800,
    "нед": 604800,
    "неделя": 604800,
    "недели": 604800,
    "недель": 604800,
    "неделю": 604800,
}

_RELATIVE_RE = re.compile(
    r"^(?:через\s+)?(?:(\d+)\s*)?"
    r"(секунд[уы]?|сек|s|минут[уы]?|мин|m|час(?:а|ов)?|ч|h|день|дня|дней|д|d|недел[юи]?|нед|w)"
    r"(?:[.,!?]?\s+|$)(.*)$",
    re.IGNORECASE,
)
_ISO_DATETIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"(?:[.,!?]?\s+|$)(.*)$"
)
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[.,!?]?\s+|$)(.*)$")
_DMY_TIME_RE = re.compile(
    r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+(\d{1,2}):(\d{2})"
    r"(?:[.,!?]?\s+|$)(.*)$"
)
_DMY_DATE_RE = re.compile(
    r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?:[.,!?]?\s+|$)(.*)$"
)
_TIME_SUFFIX = r"(?:\s*(?:часов|часа|час|утра|вечера|дня|ночи))?"
_DAYWORD_RE = re.compile(
    r"^(сегодня|завтра|послезавтра)(?:\s+в)?(?:\s+(\d{1,2})(?::(\d{2}))?)?"
    + _TIME_SUFFIX
    + r"(?:[.,!?]?\s+|$)(.*)$",
    re.IGNORECASE,
)
_TIME_RE = re.compile(
    r"^(\d{1,2}):(\d{2})" + _TIME_SUFFIX + r"(?:[.,!?]?\s+|$)(.*)$"
)
_TIME_V_RE = re.compile(
    r"^(?:в\s+)(\d{1,2})(?::(\d{2}))?"
    + _TIME_SUFFIX
    + r"(?:[.,!?]?\s+|$)(.*)$",
    re.IGNORECASE,
)


def as_utc(dt: datetime) -> datetime:
    """Normalize naive datetimes (e.g. from SQLite) to UTC-aware."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def get_timezone(name: str | None) -> ZoneInfo:
    """Resolve an IANA timezone name, falling back to UTC."""
    try:
        return ZoneInfo((name or DEFAULT_TZ).strip() or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def is_valid_timezone(name: str) -> bool:
    if not name or not name.strip():
        return False
    try:
        ZoneInfo(name.strip())
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def format_local(dt: datetime, tz_name: str) -> str:
    """Format a datetime in the user's timezone as DD.MM.YYYY HH:MM."""
    local = as_utc(dt).astimezone(get_timezone(tz_name))
    return local.strftime("%d.%m.%Y %H:%M")


def format_local_date(dt: datetime, tz_name: str) -> str:
    """Format a datetime in the user's timezone as DD.MM.YYYY."""
    local = as_utc(dt).astimezone(get_timezone(tz_name))
    return local.strftime("%d.%m.%Y")


def _normalize_year(year: str | None, now_local: datetime) -> int:
    if not year:
        return now_local.year
    value = int(year)
    return 2000 + value if value < 100 else value


def _parse_hhmm(hour_s: str, minute_s: str) -> tuple[int, int] | None:
    hour, minute = int(hour_s), int(minute_s)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def parse_when_prefix(
    text: str,
    tz_name: str = DEFAULT_TZ,
    now: datetime | None = None,
) -> tuple[datetime, str] | None:
    """Parse a time expression at the start of ``text``.

    Returns ``(due_at_utc, remaining_text)`` or ``None`` when the text does
    not start with a recognised time expression.
    """
    raw = (text or "").strip()
    if not raw:
        return None

    tz = get_timezone(tz_name)
    now_utc = as_utc(now) if now is not None else datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)

    # --- relative: "через 10 минут", "2h", "через час" ---
    m = _RELATIVE_RE.match(raw)
    if m:
        amount = int(m.group(1)) if m.group(1) else 1
        seconds = _UNIT_SECONDS.get(m.group(2).lower())
        if seconds is None:
            return None
        due = now_utc + timedelta(seconds=amount * seconds)
        return due, m.group(3).strip()

    # --- ISO datetime: "2026-12-26 10:00", "2026-12-26T10:00:00Z" ---
    m = _ISO_DATETIME_RE.match(raw)
    if m:
        token = m.group(1).replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(token)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(timezone.utc), m.group(2).strip()

    # --- ISO date: "2026-12-26" (default 09:00 local) ---
    m = _ISO_DATE_RE.match(raw)
    if m:
        try:
            day = datetime.strptime(m.group(1), "%Y-%m-%d")
        except ValueError:
            return None
        dt = day.replace(hour=DEFAULT_REMINDER_HOUR, tzinfo=tz)
        return dt.astimezone(timezone.utc), m.group(2).strip()

    # --- DD.MM[.YYYY] HH:MM ---
    m = _DMY_TIME_RE.match(raw)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = _normalize_year(m.group(3), now_local)
        hm = _parse_hhmm(m.group(4), m.group(5))
        if hm is None:
            return None
        try:
            dt = datetime(year, month, day, hm[0], hm[1], tzinfo=tz)
        except ValueError:
            return None
        if m.group(3) is None and dt <= now_local:
            try:
                dt = dt.replace(year=dt.year + 1)
            except ValueError:
                return None
        return dt.astimezone(timezone.utc), m.group(6).strip()

    # --- DD.MM[.YYYY] (default 09:00 local) ---
    m = _DMY_DATE_RE.match(raw)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = _normalize_year(m.group(3), now_local)
        try:
            dt = datetime(year, month, day, DEFAULT_REMINDER_HOUR, 0, tzinfo=tz)
        except ValueError:
            return None
        if m.group(3) is None and dt <= now_local:
            try:
                dt = dt.replace(year=dt.year + 1)
            except ValueError:
                return None
        return dt.astimezone(timezone.utc), m.group(4).strip()

    # --- сегодня / завтра / послезавтра [HH:MM] ---
    m = _DAYWORD_RE.match(raw)
    if m:
        word = m.group(1).lower()
        offset = {"сегодня": 0, "завтра": 1, "послезавтра": 2}[word]
        base = (now_local + timedelta(days=offset)).date()
        if m.group(2):
            hour = int(m.group(2))
            minute = int(m.group(3)) if m.group(3) else 0
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                return None
            dt = datetime(base.year, base.month, base.day, hour, minute, tzinfo=tz)
        elif offset == 0:
            dt = (now_local + timedelta(hours=1)).replace(second=0, microsecond=0)
        else:
            dt = datetime(
                base.year, base.month, base.day, DEFAULT_REMINDER_HOUR, 0, tzinfo=tz
            )
        return dt.astimezone(timezone.utc), m.group(4).strip()

    # --- HH:MM (today, or tomorrow if already passed) ---
    m = _TIME_RE.match(raw)
    if m:
        hm = _parse_hhmm(m.group(1), m.group(2))
        if hm is None:
            return None
        dt = datetime(
            now_local.year, now_local.month, now_local.day, hm[0], hm[1], tzinfo=tz
        )
        if dt <= now_local:
            dt += timedelta(days=1)
        return dt.astimezone(timezone.utc), m.group(3).strip()

    # --- "в 9", "в 18:30" (today, or tomorrow if already passed) ---
    m = _TIME_V_RE.match(raw)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2)) if m.group(2) else 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        dt = datetime(
            now_local.year, now_local.month, now_local.day, hour, minute, tzinfo=tz
        )
        if dt <= now_local:
            dt += timedelta(days=1)
        return dt.astimezone(timezone.utc), m.group(3).strip()

    return None


def parse_when(
    text: str,
    tz_name: str = DEFAULT_TZ,
    now: datetime | None = None,
) -> datetime | None:
    """Parse a time expression and return the UTC-aware datetime."""
    parsed = parse_when_prefix(text, tz_name, now)
    return parsed[0] if parsed else None


def next_default_time(
    tz_name: str = DEFAULT_TZ,
    now: datetime | None = None,
    hour: int = DEFAULT_REMINDER_HOUR,
) -> datetime:
    """Return the next ``hour``:00 in the user's timezone (UTC-aware).

    Used as the first occurrence for repeating reminders when no explicit
    time was given ("напоминай каждый день пить воду" -> next 09:00).
    """
    tz = get_timezone(tz_name)
    now_utc = as_utc(now) if now is not None else datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    candidate = now_local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate <= now_local:
        candidate = candidate + timedelta(days=1)
        candidate = candidate.replace(hour=hour, minute=0, second=0, microsecond=0)
    return candidate.astimezone(timezone.utc)
