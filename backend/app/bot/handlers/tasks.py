"""AI task planner: /task, /tasks, /today, /week, /goals.

Commands:
  /task <text>   create a task (optional !priority and time prefix)
  /tasks         list active tasks grouped by goal with action buttons
  /today         plan for today (including overdue)
  /week          plan for the next 7 days grouped by local date
  /goals         goal progress summary
"""

from __future__ import annotations

import html
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.bot.common import get_user_by_telegram
from app.bot.context import BotServices
from app.utils.task_text import (
    PRIORITY_LABELS,
    normalize_priority,
    parse_priority_prefix,
)
from app.utils.timeparse import (
    as_utc,
    format_local,
    format_local_date,
    get_timezone,
    parse_when_prefix,
)

router = Router()

MAX_DISPLAYED_TASKS = 20
VALID_VIEWS = {"all", "today", "week", "goals", "done"}

TASK_USAGE = (
    "📋 <b>Задачи</b>\n\n"
    "Создать: <code>/task &lt;текст&gt;</code>\n"
    "Примеры:\n"
    "• <code>/task купить хлеб</code>\n"
    "• <code>/task !high завтра 09:00 оплатить счёт</code>\n"
    "• <code>/task !urgent сегодня 18:00 позвонить</code>\n\n"
    "Список: /tasks\n"
    "План на сегодня: /today\n"
    "План на неделю: /week\n"
    "Цели: /goals"
)


def _priority_label(priority: str) -> str:
    return PRIORITY_LABELS.get(
        normalize_priority(priority), PRIORITY_LABELS["medium"]
    )


def _task_line(task, tz_name: str) -> str:
    label = _priority_label(task.priority)
    line = f"• {label} {html.escape(task.title)}"
    if task.due_at is not None:
        line += f" — до {format_local(task.due_at, tz_name)}"
    return line


def _task_buttons(task, view: str) -> list[InlineKeyboardButton]:
    tid = str(task.id)
    return [
        InlineKeyboardButton(
            text="✅ Готово", callback_data=f"task:done:{view}:{tid}"
        ),
        InlineKeyboardButton(
            text="🔥 Приоритет", callback_data=f"task:prio:{view}:{tid}"
        ),
        InlineKeyboardButton(
            text="🗑 Удалить", callback_data=f"task:del:{view}:{tid}"
        ),
    ]


def _completed_task_buttons(task, view: str) -> list[InlineKeyboardButton]:
    tid = str(task.id)
    return [
        InlineKeyboardButton(
            text="🗑 Удалить", callback_data=f"task:del:{view}:{tid}"
        ),
    ]


def _nav_rows() -> list[list[InlineKeyboardButton]]:
    return [
        [
            InlineKeyboardButton(text="📋 Все", callback_data="tasks:view:all"),
            InlineKeyboardButton(text="📅 Сегодня", callback_data="tasks:view:today"),
            InlineKeyboardButton(text="🗓 Неделя", callback_data="tasks:view:week"),
        ],
        [
            InlineKeyboardButton(text="🎯 Цели", callback_data="tasks:view:goals"),
            InlineKeyboardButton(
                text="✅ Выполненные", callback_data="tasks:view:done"
            ),
        ],
    ]


def _nav_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=_nav_rows())


def _group_by_goal(tasks: list) -> list[tuple[str | None, list]]:
    groups: dict[str | None, list] = {}
    for task in tasks:
        goal = (task.goal or "").strip() or None
        groups.setdefault(goal, []).append(task)
    ordered: list[tuple[str | None, list]] = [
        (goal, items) for goal, items in groups.items() if goal is not None
    ]
    if None in groups:
        ordered.append((None, groups[None]))
    return ordered


def _render_all(
    tasks: list, tz_name: str, view: str = "all"
) -> tuple[str, InlineKeyboardMarkup]:
    if not tasks:
        text = (
            "📋 У вас нет активных задач.\n\n"
            "Создать: <code>/task купить хлеб</code>\n"
            "Или напишите в чат: «создай задачу ...»"
        )
        return text, _nav_keyboard()
    lines = ["📋 <b>Ваши задачи</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    shown = tasks[:MAX_DISPLAYED_TASKS]
    for goal, group_tasks in _group_by_goal(shown):
        if goal:
            lines.append(f"\n🎯 <b>{html.escape(goal)}</b>")
        for task in group_tasks:
            lines.append(_task_line(task, tz_name))
            buttons.append(_task_buttons(task, view))
    remaining = len(tasks) - len(shown)
    if remaining > 0:
        lines.append(f"\n…и ещё {remaining}")
    lines.append("\nСоздать: <code>/task &lt;текст&gt;</code>")
    buttons.extend(_nav_rows())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_today(
    tasks: list, tz_name: str, view: str = "today"
) -> tuple[str, InlineKeyboardMarkup]:
    if not tasks:
        return (
            "📅 <b>План на сегодня</b>\n\nНа сегодня задач нет. 🎉",
            _nav_keyboard(),
        )
    lines = ["📅 <b>План на сегодня</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    shown = tasks[:MAX_DISPLAYED_TASKS]
    for task in shown:
        lines.append(_task_line(task, tz_name))
        buttons.append(_task_buttons(task, view))
    remaining = len(tasks) - len(shown)
    if remaining > 0:
        lines.append(f"\n…и ещё {remaining}")
    buttons.extend(_nav_rows())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_completed(
    tasks: list, tz_name: str, view: str = "done"
) -> tuple[str, InlineKeyboardMarkup]:
    if not tasks:
        return (
            "✅ <b>Выполненные задачи</b>\n\nВыполненных задач пока нет.",
            _nav_keyboard(),
        )
    lines = ["✅ <b>Выполненные задачи</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    shown = tasks[:MAX_DISPLAYED_TASKS]
    for task in shown:
        line = _task_line(task, tz_name)
        if task.completed_at is not None:
            line += f" (завершено {format_local(task.completed_at, tz_name)})"
        lines.append(line)
        buttons.append(_completed_task_buttons(task, view))
    remaining = len(tasks) - len(shown)
    if remaining > 0:
        lines.append(f"\n…и ещё {remaining}")
    buttons.extend(_nav_rows())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_week(
    tasks: list, tz_name: str, now: datetime, view: str = "week"
) -> tuple[str, InlineKeyboardMarkup]:
    if not tasks:
        return (
            "🗓 <b>План на неделю</b>\n\nНа неделю задач нет. 🎉",
            _nav_keyboard(),
        )
    tz = get_timezone(tz_name)
    now_utc = as_utc(now)
    overdue: list = []
    by_date: dict = {}
    for task in tasks:
        due = as_utc(task.due_at)
        if due < now_utc:
            overdue.append(task)
        else:
            local_date = due.astimezone(tz).date()
            by_date.setdefault(local_date, []).append(task)
    lines = ["🗓 <b>План на неделю</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    shown_count = 0

    def _add_group(header: str, group_tasks: list) -> None:
        nonlocal shown_count
        if shown_count >= MAX_DISPLAYED_TASKS:
            return
        lines.append(f"\n{header}")
        for task in group_tasks:
            if shown_count >= MAX_DISPLAYED_TASKS:
                break
            lines.append(_task_line(task, tz_name))
            buttons.append(_task_buttons(task, view))
            shown_count += 1

    if overdue:
        _add_group("⚠️ Просрочено", overdue)
    for date_obj in sorted(by_date.keys()):
        group_tasks = by_date[date_obj]
        header = f"📅 {format_local_date(group_tasks[0].due_at, tz_name)}"
        _add_group(header, group_tasks)
    remaining = len(tasks) - shown_count
    if remaining > 0:
        lines.append(f"\n…и ещё {remaining}")
    buttons.extend(_nav_rows())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_goals(summary: list[dict]) -> tuple[str, InlineKeyboardMarkup]:
    if not summary:
        text = (
            "🎯 <b>Цели</b>\n\n"
            "Целей пока нет. Попросите AI разбить большую цель на шаги, "
            "например: «Помоги организовать запуск моего проекта за 30 дней»."
        )
        return text, _nav_keyboard()
    lines = ["🎯 <b>Цели</b>\n"]
    for entry in summary:
        goal = html.escape(entry["goal"])
        lines.append(
            f"• <b>{goal}</b> — выполнено {entry['done']}/{entry['total']}, "
            f"активных {entry['active']}"
        )
    return "\n".join(lines), _nav_keyboard()


def _normalize_view(view: str) -> str:
    return view if view in VALID_VIEWS else "all"


async def _render_view(
    db, services: BotServices, user, view: str
) -> tuple[str, InlineKeyboardMarkup]:
    now = datetime.now(timezone.utc)
    if view == "today":
        tasks = await services.tasks.list_today(db, user, now, user.timezone)
        return _render_today(tasks, user.timezone, view)
    if view == "week":
        tasks = await services.tasks.list_week(db, user, now, user.timezone)
        return _render_week(tasks, user.timezone, now, view)
    if view == "goals":
        summary = await services.tasks.goal_summary(db, user)
        return _render_goals(summary)
    if view == "done":
        tasks = await services.tasks.list_completed(db, user)
        return _render_completed(tasks, user.timezone, view)
    tasks = await services.tasks.list_active(db, user)
    return _render_all(tasks, user.timezone, "all")


async def _show_view(message: Message, services: BotServices, view: str) -> None:
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        text, keyboard = await _render_view(db, services, user, view)
        await message.answer(text, reply_markup=keyboard)


async def _edit_or_answer(
    callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup
) -> None:
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception as exc:  # noqa: BLE001 — message may be too old to edit
        if "message is not modified" in str(exc).lower():
            return
        await callback.message.answer(text, reply_markup=keyboard)


@router.message(Command("task"))
async def cmd_task(message: Message, services: BotServices) -> None:
    parts = (message.text or "").split(maxsplit=1)
    args = parts[1].strip() if len(parts) > 1 else ""
    if not args:
        await message.answer(TASK_USAGE)
        return
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, message.from_user.id)
        if user is None:
            await message.answer("Сначала выполните /start")
            return
        priority, remainder = parse_priority_prefix(args)
        parsed = parse_when_prefix(remainder, user.timezone)
        due_at = None
        title = remainder
        if parsed is not None:
            due_at, title = parsed
        title = title.strip()
        if not title:
            await message.answer(
                "⚠️ Укажите название задачи. Пример:\n"
                "<code>/task !high завтра 09:00 оплатить счёт</code>"
            )
            return
        active = await services.tasks.count_active(db, user)
        if active >= services.settings.task_max_per_user:
            await message.answer(
                f"⚠️ Достигнут лимит активных задач "
                f"({services.settings.task_max_per_user}). "
                "Завершите или удалите лишние: /tasks"
            )
            return
        task = await services.tasks.create(
            db, user, title, priority=priority, due_at=due_at
        )
        label = _priority_label(task.priority)
        text = f"✅ Задача создана:\n• {label} {html.escape(task.title)}"
        if task.due_at is not None:
            text += f" — до {format_local(task.due_at, user.timezone)}"
        await message.answer(text)


@router.message(Command("tasks"))
async def cmd_tasks(message: Message, services: BotServices) -> None:
    await _show_view(message, services, "all")


@router.message(Command("today"))
async def cmd_today(message: Message, services: BotServices) -> None:
    await _show_view(message, services, "today")


@router.message(Command("week"))
async def cmd_week(message: Message, services: BotServices) -> None:
    await _show_view(message, services, "week")


@router.message(Command("goals"))
async def cmd_goals(message: Message, services: BotServices) -> None:
    await _show_view(message, services, "goals")


@router.message(F.text == "📋 Задачи")
async def menu_tasks(message: Message, services: BotServices) -> None:
    await _show_view(message, services, "all")


@router.callback_query(F.data.startswith("tasks:view:"))
async def cb_tasks_view(callback: CallbackQuery, services: BotServices) -> None:
    view = _normalize_view((callback.data or "").split(":", 2)[2])
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        text, keyboard = await _render_view(db, services, user, view)
        await _edit_or_answer(callback, text, keyboard)
    await callback.answer()


async def _handle_task_action(
    callback: CallbackQuery, services: BotServices, action: str
) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) < 4:
        await callback.answer("Некорректная команда", show_alert=True)
        return
    view = _normalize_view(parts[2])
    task_id = parts[3]
    async with services.db_session_factory() as db:
        user = await get_user_by_telegram(db, callback.from_user.id)
        if user is None:
            await callback.answer("Сначала выполните /start", show_alert=True)
            return
        if action == "done":
            task = await services.tasks.complete(db, user, task_id)
            if task is None:
                await callback.answer("Задача не найдена", show_alert=True)
                return
            answer_text = "Задача выполнена"
        elif action == "prio":
            task = await services.tasks.cycle_priority(db, user, task_id)
            if task is None:
                await callback.answer("Задача не найдена", show_alert=True)
                return
            answer_text = f"Приоритет: {_priority_label(task.priority)}"
        else:
            deleted = await services.tasks.delete(db, user, task_id)
            if not deleted:
                await callback.answer("Задача не найдена", show_alert=True)
                return
            answer_text = "Задача удалена"
        text, keyboard = await _render_view(db, services, user, view)
        await _edit_or_answer(callback, text, keyboard)
    await callback.answer(answer_text)


@router.callback_query(F.data.startswith("task:done:"))
async def cb_task_done(callback: CallbackQuery, services: BotServices) -> None:
    await _handle_task_action(callback, services, "done")


@router.callback_query(F.data.startswith("task:prio:"))
async def cb_task_prio(callback: CallbackQuery, services: BotServices) -> None:
    await _handle_task_action(callback, services, "prio")


@router.callback_query(F.data.startswith("task:del:"))
async def cb_task_del(callback: CallbackQuery, services: BotServices) -> None:
    await _handle_task_action(callback, services, "del")
