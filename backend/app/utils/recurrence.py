"""Recurrence rules for repeating reminders.

A reminder's ``recurrence`` column holds a short canonical rule (or NULL for
a one-off reminder):

* ``daily``     — every day
* ``weekdays``  — Monday–Friday
* ``weekly``    — every 7 days (same weekday)
* ``monthly``   — same day of month
* ``yearly``    — same day of year
* ``every:Nd``  — every N days (``every:2d`` = every other day)
* ``every:Nw``  — every N weeks

The helpers here canonicalize user/agent input, pull recurrence phrases out
of natural-language text, describe rules for the UI, and compute the next
due time in the user's timezone (so the local time of day survives DST).
"""

from __future__ import annotations

import re
from calendar import monthrange
from datetime import datetime, timedelta, timezone

from app.utils.timeparse import as_utc, get_timezone

MAX_EVERY_UNITS = 520  # keeps "every:N..." rules sane (max ~10 years)

_NONE_VALUES = {
    "",
    "-",
    "—",
    "–",
    "none",
    "null",
    "no",
    "нет",
    "once",
    "не повторять",
}

_ALIASES = {
    # daily
    "daily": "daily",
    "every day": "daily",
    "everyday": "daily",
    "каждый день": "daily",
    "ежедневно": "daily",
    # weekdays
    "weekdays": "weekdays",
    "weekdays only": "weekdays",
    "every weekday": "weekdays",
    "по будням": "weekdays",
    "по рабочим дням": "weekdays",
    "каждый будний день": "weekdays",
    "будни": "weekdays",
    # weekly
    "weekly": "weekly",
    "every week": "weekly",
    "каждую неделю": "weekly",
    "еженедельно": "weekly",
    # monthly
    "monthly": "monthly",
    "every month": "monthly",
    "каждый месяц": "monthly",
    "ежемесячно": "monthly",
    # yearly
    "yearly": "yearly",
    "annually": "yearly",
    "every year": "yearly",
    "каждый год": "yearly",
    "ежегодно": "yearly",
    # every other day
    "every other day": "every:2d",
    "через день": "every:2d",
    "каждый второй день": "every:2d",
}

# Phrases that are unambiguous enough to detect anywhere in free text.
_TEXT_ALIASES = [
    "каждый второй день",
    "каждый будний день",
    "по рабочим дням",
    "каждый день",
    "ежедневно",
    "через день",
    "по будням",
    "каждую неделю",
    "еженедельно",
    "каждый месяц",
    "ежемесячно",
    "каждый год",
    "ежегодно",
    "every other day",
    "every weekday",
    "every day",
    "every week",
    "every month",
    "every year",
    "weekdays",
    "daily",
    "weekly",
    "monthly",
    "yearly",
    "annually",
]

_EVERY_CANONICAL_RE = re.compile(r"^every\s*:\s*(\d+)\s*([dw])$", re.IGNORECASE)
_EVERY_PHRASE_RE = re.compile(
    r"^(?:every|каждые|каждую|каждый)\s+(\d+)\s*"
    r"(days?|день|дня|дней|weeks?|неделю|недели|недель)$",
    re.IGNORECASE,
)
_EVERY_TEXT_RE = re.compile(
    r"(?<!\w)(?:каждые|каждую|каждый|every)\s+(\d+)\s*"
    r"(days?|день|дня|дней|weeks?|неделю|недели|недель)(?!\w)",
    re.IGNORECASE,
)


def _phrase_pattern(phrase: str) -> str:
    return r"\s+".join(re.escape(word) for word in phrase.split())


_TEXT_ALIAS_RE = re.compile(
    r"(?<!\w)(?:"
    + "|".join(
        _phrase_pattern(p) for p in sorted(_TEXT_ALIASES, key=len, reverse=True)
    )
    + r")(?!\w)",
    re.IGNORECASE,
)


def normalize_recurrence(value: str | None) -> str | None:
    """Return the canonical rule for ``value`` or ``None`` if unrecognized.

    Empty input and explicit "no repeat" markers also yield ``None``.
    """
    raw = re.sub(r"\s+", " ", (value or "").strip().lower())
    if raw in _NONE_VALUES:
        return None
    if raw.startswith("repeat="):
        return normalize_recurrence(raw.split("=", 1)[1])
    canonical = _ALIASES.get(raw)
    if canonical:
        return canonical

    m = _EVERY_CANONICAL_RE.match(raw)
    if m:
        amount, unit = int(m.group(1)), m.group(2).lower()
    else:
        m = _EVERY_PHRASE_RE.match(raw)
        if not m:
            return None
        amount = int(m.group(1))
        unit = "w" if m.group(2).lower().startswith(("week", "недел")) else "d"

    if amount <= 0 or amount > MAX_EVERY_UNITS:
        return None
    if unit == "d":
        if amount == 1:
            return "daily"
        if amount == 7:
            return "weekly"
        return f"every:{amount}d"
    if amount == 1:
        return "weekly"
    return f"every:{amount}w"


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" \t\r\n,;:—–-")


def parse_recurrence_from_text(text: str) -> tuple[str | None, str]:
    """Find and remove a recurrence phrase in ``text``.

    Returns ``(canonical_rule, remaining_text)``. When no phrase is found,
    returns ``(None, text)`` unchanged.
    """
    raw = text or ""
    m = _EVERY_TEXT_RE.search(raw)
    if m:
        amount = int(m.group(1))
        unit = "w" if m.group(2).lower().startswith(("week", "недел")) else "d"
        rule = normalize_recurrence(f"every:{amount}{unit}")
        remaining = raw[: m.start()] + " " + raw[m.end() :]
        return rule, _clean_text(remaining)
    m = _TEXT_ALIAS_RE.search(raw)
    if m:
        rule = normalize_recurrence(m.group(0))
        remaining = raw[: m.start()] + " " + raw[m.end() :]
        return rule, _clean_text(remaining)
    return None, raw


def _plural(n: int, forms: tuple[str, str, str]) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return forms[2]
    if n % 10 == 1:
        return forms[0]
    if 2 <= n % 10 <= 4:
        return forms[1]
    return forms[2]


def describe_recurrence(rule: str | None) -> str:
    """Human-readable Russian label for a rule (empty string for one-off)."""
    canonical = normalize_recurrence(rule)
    if canonical is None:
        return ""
    labels = {
        "daily": "каждый день",
        "weekdays": "по будням",
        "weekly": "каждую неделю",
        "monthly": "каждый месяц",
        "yearly": "каждый год",
    }
    if canonical in labels:
        return labels[canonical]
    amount = int(canonical.split(":", 1)[1][:-1])
    if canonical.endswith("d"):
        if amount == 2:
            return "через день"
        return f"каждые {amount} {_plural(amount, ('день', 'дня', 'дней'))}"
    if amount == 1:
        return "каждую неделю"
    return f"каждые {amount} {_plural(amount, ('неделю', 'недели', 'недель'))}"


def _add_months(dt: datetime, months: int) -> datetime:
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def _next_fixed_step(
    base_local: datetime, now_local: datetime, step_days: int
) -> datetime:
    if base_local > now_local:
        return base_local
    step = timedelta(days=step_days)
    steps = (now_local - base_local) // step + 1
    return base_local + step * steps


def next_occurrence(
    due_at: datetime,
    recurrence: str | None,
    tz_name: str = "UTC",
    now: datetime | None = None,
    anchor_at: datetime | None = None,
) -> datetime | None:
    """Return the next occurrence strictly after ``now`` (UTC).

    Returns ``None`` for a one-off reminder or an unknown rule. Arithmetic
    happens on the user's local wall clock so "every day at 09:00" stays at
    09:00 across DST changes. ``anchor_at`` is the original first occurrence;
    monthly/yearly rules advance from it so clamped days (Jan 31 -> Feb 28)
    do not drift (the month after February is again the 31st).
    """
    rule = normalize_recurrence(recurrence)
    if rule is None:
        return None
    tz = get_timezone(tz_name)
    now_utc = as_utc(now) if now is not None else datetime.now(timezone.utc)
    base_local = as_utc(due_at).astimezone(tz).replace(tzinfo=None)
    anchor_local = (
        as_utc(anchor_at).astimezone(tz).replace(tzinfo=None)
        if anchor_at is not None
        else base_local
    )
    now_local = now_utc.astimezone(tz).replace(tzinfo=None)

    candidate: datetime | None = None
    if rule in {"daily", "weekly"} or rule.startswith("every:"):
        step_days = {"daily": 1, "weekly": 7}.get(rule)
        if step_days is None:
            spec = rule.split(":", 1)[1]
            amount = int(spec[:-1])
            step_days = amount * (7 if spec.endswith("w") else 1)
        candidate = _next_fixed_step(base_local, now_local, step_days)
    elif rule == "weekdays":
        candidate = base_local
        if candidate <= now_local:
            candidate += timedelta(days=1)
        for _ in range(100_000):
            if candidate.weekday() < 5:
                break
            candidate += timedelta(days=1)
        else:
            return None
    elif rule == "monthly":
        candidate = base_local
        months = 1
        while candidate <= now_local and months <= 12_000:
            candidate = _add_months(anchor_local, months)
            months += 1
    elif rule == "yearly":
        candidate = base_local
        years = 1
        while candidate <= now_local and years <= 1_000:
            candidate = _add_months(anchor_local, years * 12)
            years += 1

    if candidate is None or candidate <= now_local:
        return None
    return candidate.replace(tzinfo=tz).astimezone(timezone.utc)
