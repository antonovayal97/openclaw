"""Natural-language task planner helpers shared by the bot and OpenClaw client.

The agent is instructed (per request, only when the user message looks like a
task/planning request) to append machine-readable lines:

    TASK: <title> | priority=<low|medium|high|urgent> | due=<ISO-8601 or -> | goal=<goal or ->

The bot extracts and strips these lines, creates the tasks, and shows a
confirmation. A deterministic fallback handles simple command-like phrasings
("создай задачу ...") if the agent did not emit the lines.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from app.utils.timeparse import as_utc, get_timezone, parse_when

PRIORITY_LABELS = {
    "urgent": "🔴 Срочно",
    "high": "🟠 Высокий",
    "medium": "🟡 Средний",
    "low": "⚪ Низкий",
}

PRIORITY_ICONS = {
    "urgent": "🔴",
    "high": "🟠",
    "medium": "🟡",
    "low": "⚪",
}

_PRIORITY_ALIASES = {
    "low": "low",
    "l": "low",
    "низкий": "low",
    "низкая": "low",
    "низкое": "low",
    "medium": "medium",
    "m": "medium",
    "средний": "medium",
    "средняя": "medium",
    "среднее": "medium",
    "high": "high",
    "h": "high",
    "высокий": "high",
    "высокая": "high",
    "высокое": "high",
    "urgent": "urgent",
    "u": "urgent",
    "срочно": "urgent",
    "срочный": "urgent",
    "срочная": "urgent",
    "критично": "urgent",
    "критический": "urgent",
    "критичная": "urgent",
}

_EMPTY_VALUES = {"", "-", "—", "–", "none", "null", "нет", "n/a"}

TASK_TRIGGER_RE = re.compile(
    r"(?i)(?:"
    r"\bзадач(?:а|е|и|у|ей|ам|ами|ах)?\b|"
    r"\bплан(?:а|у|ы|ом|е|ов|ам|ами|ах)?\b|"
    r"\bспланир|\bпланир|"
    r"\bразбей|\bразбить|"
    r"\bдекомпоз|"
    r"\bцел(?:ь|и|ей|ью|ям|ями|ях)\b|"
    r"\bприоритет|"
    r"\bдедлайн|"
    r"\btodo\b|\bto-do\b|\btasks?\b|"
    r"\bорганиз(?:овать|уй|уйте|уем|ует|уют|уешь)\b|"
    r"\bрасписан|\bраспиши|"
    r"\bпошагов|\bшаг(?:и|ов|ам|ами|ах|у|ом)?\b"
    r")"
)

EXPLICIT_TASK_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:создай|создать|добавь|добавить|запиши|записать|поставь|поставить|"
    r"заведи|завести)\s+(?:мне\s+)?(?:новую\s+|новое\s+)?"
    r"(?:задач[ауи]?|задачу|задание|to-?do|task)\b"
    r"|^\s*(?:новая\s+)?(?:задача|задание|task|todo)\b"
    r")"
)

TASK_TRIGGER_PREFIX_RE = re.compile(
    r"^\s*(?:пожалуйста\s+)?"
    r"(?:(?:создай|создать|добавь|добавить|запиши|записать|поставь|поставить|"
    r"заведи|завести)\s+)?"
    r"(?:мне\s+)?(?:новая\s+|новую\s+|новое\s+)?"
    r"(?:задач[ауи]?|задачу|задание|to-?do|task)"
    r"(?:\s+мне)?\b[\s:,-]*",
    re.IGNORECASE,
)

PRIORITY_PREFIX_RE = re.compile(r"^\s*!([^\s]+)\s*")

TASK_PREFIX_RE = re.compile(r"^\s*TASK\s*:\s*(.*?)\s*$", re.IGNORECASE)

TASK_DIRECTIVE = (
    "[Системно (ClawSaaS): планировщик задач. Если пользователь просит создать "
    "задачу, составить план на день/неделю, разбить большую цель на шаги или "
    "расставить приоритеты — добавь в конец ответа отдельные строки строго в "
    "формате:\n"
    "TASK: <название> | priority=<low|medium|high|urgent> | "
    "due=<ISO-8601 с часовым поясом или -> | goal=<цель или ->\n"
    "Правила:\n"
    "• Для большой цели (например, «организовать запуск проекта за 30 дней») "
    "составь 3–10 конкретных небольших шагов с реалистичными сроками.\n"
    "• priority — один из low, medium, high, urgent.\n"
    "• due — дата-время ISO-8601 с часовым поясом пользователя или «-», если "
    "срок не задан.\n"
    "• goal — общая цель для группировки шагов (одинаковая для всех шагов "
    "одной цели) или «-».\n"
    "• Не добавляй строки TASK, если пользователь не просит задачи/план/"
    "приоритеты.\n"
    "• Не дублируй строки TASK в видимом тексте ответа.\n"
    "Текущее время (UTC): {now_utc}\n"
    "Часовой пояс пользователя: {tz}\n"
    "Текущее локальное время пользователя: {now_local}\n"
    "Пример: TASK: позвонить маме | priority=high | "
    "due=2026-12-26T09:00:00+03:00 | goal=-\n"
    "Не добавляй эти строки, если пользователь не просит задачи или план.]"
)


@dataclass
class TaskSpec:
    title: str
    priority: str = "medium"
    due: str | None = None
    goal: str | None = None
    description: str | None = None


def _lookup_priority(value: str | None) -> str | None:
    if value is None:
        return None
    return _PRIORITY_ALIASES.get(str(value).strip().lower())


def normalize_priority(value: str | None, default: str = "medium") -> str:
    return _lookup_priority(value) or default


def looks_like_task_request(text: str) -> bool:
    """Cheap intent check used to attach the task directive to a request."""
    return bool(TASK_TRIGGER_RE.search(text or ""))


def looks_like_explicit_task_creation(text: str) -> bool:
    return bool(EXPLICIT_TASK_RE.search(text or ""))


def strip_task_trigger(text: str) -> str:
    """Remove a leading "создай задачу"/"task" trigger for the fallback parser."""
    return TASK_TRIGGER_PREFIX_RE.sub("", text or "", count=1).strip()


def parse_priority_prefix(text: str) -> tuple[str, str]:
    raw = text or ""
    match = PRIORITY_PREFIX_RE.match(raw)
    if not match:
        return "medium", raw.strip()
    priority = _lookup_priority(match.group(1))
    if priority is None:
        return "medium", raw.strip()
    return priority, raw[match.end():].strip()


def build_task_directive(tz_name: str, now: datetime | None = None) -> str:
    now_utc = as_utc(now) if now is not None else datetime.now(timezone.utc)
    tz = get_timezone(tz_name)
    now_local = now_utc.astimezone(tz)
    return TASK_DIRECTIVE.format(
        now_utc=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        tz=tz_name or "UTC",
        now_local=now_local.strftime("%Y-%m-%d %H:%M"),
    )


def _clean_optional(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _EMPTY_VALUES:
        return None
    return text


def _parse_json_task(payload: str) -> TaskSpec | None:
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    title = str(data.get("title") or data.get("название") or "").strip()
    if not title:
        return None
    priority = normalize_priority(
        data.get("priority") or data.get("приоритет"), "medium"
    )
    due = _clean_optional(
        data.get("due")
        or data.get("due_at")
        or data.get("when")
        or data.get("deadline")
        or data.get("срок")
    )
    goal = _clean_optional(data.get("goal") or data.get("цель"))
    description = _clean_optional(
        data.get("description") or data.get("описание")
    )
    return TaskSpec(
        title=title,
        priority=priority,
        due=due,
        goal=goal,
        description=description,
    )


def _parse_pipe_task(payload: str) -> TaskSpec | None:
    parts = [part.strip() for part in payload.split("|")]
    if not parts:
        return None
    title = parts[0].strip()
    priority = "medium"
    due: str | None = None
    goal: str | None = None
    description: str | None = None
    for part in parts[1:]:
        if not part or part.lower() in _EMPTY_VALUES:
            continue
        if "=" in part:
            key, _, value = part.partition("=")
            key = key.strip().lower()
            value = value.strip()
            if key in {"priority", "приоритет"}:
                priority = normalize_priority(value, priority)
            elif key in {"due", "due_at", "срок", "when", "deadline"}:
                due = _clean_optional(value)
            elif key in {"goal", "цель"}:
                goal = _clean_optional(value)
            elif key in {"description", "описание"}:
                description = _clean_optional(value)
            elif key in {"title", "название"} and value:
                title = value
            continue
        looked = _lookup_priority(part)
        if looked is not None:
            priority = looked
            continue
        if parse_when(part) is not None:
            due = part
            continue
        if goal is None:
            goal = _clean_optional(part)
    title = title.strip()
    if not title:
        return None
    return TaskSpec(
        title=title,
        priority=priority,
        due=due,
        goal=goal,
        description=description,
    )


def extract_task_directives(reply_text: str) -> tuple[str, list[TaskSpec]]:
    """Extract ``TASK:`` lines from an agent reply.

    Returns ``(cleaned_reply, [TaskSpec, ...])``. Directive lines are removed
    from the visible reply; malformed TASK lines are dropped.
    """
    tasks: list[TaskSpec] = []
    cleaned_lines: list[str] = []
    for line in (reply_text or "").splitlines():
        match = TASK_PREFIX_RE.match(line)
        if not match:
            cleaned_lines.append(line)
            continue
        payload = match.group(1).strip()
        spec: TaskSpec | None = None
        if payload.startswith("{"):
            spec = _parse_json_task(payload)
        elif "|" in payload:
            spec = _parse_pipe_task(payload)
        if spec is not None:
            tasks.append(spec)
    cleaned = "\n".join(cleaned_lines).strip()
    return cleaned, tasks
