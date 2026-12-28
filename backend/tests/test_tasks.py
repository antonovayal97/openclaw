"""AI task planner tests."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from sqlalchemy import select

from app.bot.handlers.chat import _create_tasks_from_ai
from app.config import get_settings
from app.database import async_session_factory
from app.models import Task, TaskPriority, TaskStatus, User
from app.services.digest_service import DigestService
from app.services.memory_service import MemoryService
from app.services.payment_provider import get_payment_provider
from app.services.reminder_service import ReminderService
from app.services.scheduler_service import SchedulerService
from app.services.subscription_service import SubscriptionService
from app.services.task_service import TaskService
from app.services.usage_service import UsageService
from app.utils.task_text import (
    TaskSpec,
    build_task_directive,
    extract_task_directives,
    looks_like_explicit_task_creation,
    looks_like_task_request,
    normalize_priority,
    parse_priority_prefix,
    strip_task_trigger,
)
from tests.conftest import make_mock_service
from tests.helpers import next_telegram_id

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str, dict]] = []
        self.fail = False

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail:
            raise RuntimeError("telegram unavailable")
        self.messages.append((chat_id, text, kwargs))


def _scheduler(bot) -> SchedulerService:
    settings = get_settings()
    provider = get_payment_provider(settings)
    return SchedulerService(
        bot=bot,
        db_session_factory=async_session_factory,
        settings=settings,
        reminders=ReminderService(),
        digests=DigestService(settings),
        usage=UsageService(settings),
        subscriptions=SubscriptionService(settings, provider),
        tasks=TaskService(),
    )


# ----------------------------------------------------------------------
# Task text helpers
# ----------------------------------------------------------------------


def test_looks_like_task_request_positive():
    assert looks_like_task_request(
        "Помоги организовать запуск моего проекта за 30 дней"
    )
    assert looks_like_task_request("составь план на день")
    assert looks_like_task_request("разбей цель на шаги")
    assert looks_like_task_request("создай задачу купить хлеб")
    assert looks_like_task_request("расставь приоритеты на неделю")
    assert looks_like_task_request("какой дедлайн у проекта?")
    assert looks_like_task_request("сделай todo список")


def test_looks_like_task_request_negative():
    assert not looks_like_task_request("расскажи анекдот")
    assert not looks_like_task_request("который час?")


def test_build_task_directive_contains_time_and_tz():
    directive = build_task_directive("Europe/Moscow", NOW)
    assert "TASK:" in directive
    assert "2026-12-25T12:00:00Z" in directive
    assert "Europe/Moscow" in directive
    assert "2026-12-25 15:00" in directive
    assert "priority=" in directive
    assert "due=" in directive
    assert "goal=" in directive


def test_extract_task_directives_pipe():
    reply = (
        "Хорошо, составил план.\n"
        "TASK: позвонить маме | priority=high | "
        "due=2026-12-26T09:00:00+03:00 | goal=Запуск"
    )
    cleaned, tasks = extract_task_directives(reply)
    assert cleaned == "Хорошо, составил план."
    assert len(tasks) == 1
    spec = tasks[0]
    assert spec.title == "позвонить маме"
    assert spec.priority == "high"
    assert spec.due == "2026-12-26T09:00:00+03:00"
    assert spec.goal == "Запуск"


def test_extract_task_directives_json():
    reply = (
        "Готово.\n"
        'TASK: {"title": "встреча", "priority": "urgent", '
        '"due": "2026-12-26T09:00:00+03:00", "goal": "Проект", '
        '"description": "обсудить запуск"}'
    )
    cleaned, tasks = extract_task_directives(reply)
    assert cleaned == "Готово."
    assert len(tasks) == 1
    spec = tasks[0]
    assert spec.title == "встреча"
    assert spec.priority == "urgent"
    assert spec.due == "2026-12-26T09:00:00+03:00"
    assert spec.goal == "Проект"
    assert spec.description == "обсудить запуск"


def test_extract_task_directives_multiple_and_bare_parts():
    reply = (
        "План на неделю:\n"
        "TASK: купить хлеб | high | завтра 09:00 | Запуск\n"
        "TASK: оплатить счёт | priority=low | due=- | goal=-"
    )
    cleaned, tasks = extract_task_directives(reply)
    assert cleaned == "План на неделю:"
    assert len(tasks) == 2
    assert tasks[0].priority == "high"
    assert tasks[0].due == "завтра 09:00"
    assert tasks[0].goal == "Запуск"
    assert tasks[1].priority == "low"
    assert tasks[1].due is None
    assert tasks[1].goal is None


def test_extract_task_directives_drops_malformed_and_keeps_russian():
    cleaned, tasks = extract_task_directives(
        "Текст\nTASK: без разделителя\nЗадача: купить хлеб"
    )
    assert cleaned == "Текст\nЗадача: купить хлеб"
    assert tasks == []


def test_priority_normalization_and_prefix():
    assert normalize_priority("срочно") == "urgent"
    assert normalize_priority("HIGH") == "high"
    assert normalize_priority("l") == "low"
    assert normalize_priority("unknown") == "medium"
    assert parse_priority_prefix("!high купить хлеб") == ("high", "купить хлеб")
    assert parse_priority_prefix("!срочно позвонить") == ("urgent", "позвонить")
    assert parse_priority_prefix("!foo купить хлеб") == (
        "medium",
        "!foo купить хлеб",
    )


def test_explicit_task_creation_and_trigger():
    assert looks_like_explicit_task_creation("создай задачу купить хлеб")
    assert not looks_like_explicit_task_creation("расскажи анекдот")
    assert strip_task_trigger("создай задачу купить хлеб") == "купить хлеб"
    assert strip_task_trigger("новая задача оплатить счёт") == "оплатить счёт"


# ----------------------------------------------------------------------
# Task service
# ----------------------------------------------------------------------


async def test_task_service_create_list_complete_cycle_delete(db, user):
    svc = TaskService()
    now = datetime.now(timezone.utc)
    low = await svc.create(
        db, user, "low task", priority="low", due_at=now + timedelta(days=2)
    )
    urgent = await svc.create(
        db, user, "urgent task", priority="urgent", due_at=now + timedelta(days=1)
    )
    medium = await svc.create(db, user, "medium no due", priority="medium")

    assert low.status == TaskStatus.TODO.value
    assert low.priority == TaskPriority.LOW.value
    assert await svc.count_active(db, user) == 3

    active = await svc.list_active(db, user)
    assert [t.id for t in active] == [urgent.id, medium.id, low.id]

    done = await svc.complete(db, user, str(urgent.id))
    assert done is not None
    assert done.status == TaskStatus.DONE.value
    assert done.completed_at is not None
    assert await svc.complete(db, user, str(urgent.id)) is None
    assert [t.id for t in await svc.list_completed(db, user)] == [urgent.id]

    cycled = await svc.cycle_priority(db, user, str(low.id))
    assert cycled.priority == "medium"
    cycled = await svc.cycle_priority(db, user, str(low.id))
    assert cycled.priority == "high"
    cycled = await svc.cycle_priority(db, user, str(low.id))
    assert cycled.priority == "urgent"
    cycled = await svc.cycle_priority(db, user, str(low.id))
    assert cycled.priority == "low"

    assert await svc.delete(db, user, str(medium.id)) is True
    assert await svc.delete(db, user, str(medium.id)) is False
    assert await svc.delete(db, user, "not-a-uuid") is False


async def test_task_service_isolation(db, user):
    other = User(telegram_id=next_telegram_id(), username="other")
    db.add(other)
    await db.commit()
    await db.refresh(other)
    svc = TaskService()
    task = await svc.create(db, user, "secret")
    assert await svc.complete(db, other, str(task.id)) is None
    assert await svc.cycle_priority(db, other, str(task.id)) is None
    assert await svc.delete(db, other, str(task.id)) is False
    assert len(await svc.list_active(db, user)) == 1


async def test_task_service_list_today_and_week_timezone(db, user):
    svc = TaskService()
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    overdue = await svc.create(
        db, user, "overdue", due_at=now - timedelta(hours=1)
    )
    today_late = await svc.create(
        db,
        user,
        "today late",
        due_at=datetime(2026, 12, 25, 20, 0, tzinfo=timezone.utc),
    )
    tomorrow = await svc.create(
        db,
        user,
        "tomorrow",
        due_at=datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc),
    )
    day7 = await svc.create(
        db,
        user,
        "day7",
        due_at=datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc),
    )
    beyond = await svc.create(
        db,
        user,
        "beyond",
        due_at=datetime(2026, 12, 31, 21, 30, tzinfo=timezone.utc),
    )
    await svc.create(db, user, "no due")

    today = await svc.list_today(db, user, now, "Europe/Moscow")
    assert [t.id for t in today] == [overdue.id, today_late.id]
    week = await svc.list_week(db, user, now, "Europe/Moscow")
    assert [t.id for t in week] == [
        overdue.id,
        today_late.id,
        tomorrow.id,
        day7.id,
    ]
    assert beyond.id not in {t.id for t in week}


async def test_task_service_goal_summary(db, user):
    svc = TaskService()
    t1 = await svc.create(db, user, "step 1", goal="Запуск")
    await svc.create(db, user, "step 2", goal="Запуск")
    await svc.create(db, user, "step 3", goal="Запуск")
    await svc.create(db, user, "other", goal="Другое")
    await svc.complete(db, user, str(t1.id))
    summary = await svc.goal_summary(db, user)
    assert summary[0] == {"goal": "Запуск", "total": 3, "done": 1, "active": 2}
    assert summary[1] == {"goal": "Другое", "total": 1, "done": 0, "active": 1}


async def test_task_service_overdue_and_cleanup(db, user):
    svc = TaskService()
    now = datetime.now(timezone.utc)
    past = await svc.create(
        db, user, "past", due_at=now - timedelta(hours=1)
    )
    await svc.create(db, user, "future", due_at=now + timedelta(hours=1))
    done = await svc.create(
        db, user, "done", due_at=now - timedelta(hours=1)
    )
    await svc.complete(db, user, str(done.id))

    overdue = await svc.overdue(db, now)
    user_overdue = [t for t in overdue if t.user_id == user.id]
    assert [t.id for t in user_overdue] == [past.id]
    await svc.mark_overdue_notified(db, user_overdue, now)
    await db.refresh(past)
    assert past.overdue_notified_at is not None
    assert [t for t in await svc.overdue(db, now) if t.user_id == user.id] == []

    old = await svc.create(db, user, "old done")
    await svc.complete(db, user, str(old.id))
    old.completed_at = now - timedelta(days=60)
    old.created_at = now - timedelta(days=60)
    await db.commit()
    deleted = await svc.cleanup(db, older_than_days=30)
    assert deleted >= 1
    remaining = (
        await db.execute(select(Task).where(Task.id == old.id))
    ).scalar_one_or_none()
    assert remaining is None


# ----------------------------------------------------------------------
# Chat fallback / AI specs
# ----------------------------------------------------------------------


async def test_create_tasks_from_ai_specs(db, user):
    services = SimpleNamespace(tasks=TaskService(), settings=get_settings())
    specs = [
        TaskSpec(
            title="Шаг 1",
            priority="high",
            due="2026-12-26T09:00:00+00:00",
            goal="Запуск",
        ),
        TaskSpec(title="Шаг 2", priority="low", due=None, goal="Запуск"),
    ]
    created, errors = await _create_tasks_from_ai(db, services, user, "план", specs)
    assert len(created) == 2
    assert errors == []
    assert created[0].title == "Шаг 1"
    assert created[0].priority == "high"
    assert created[0].goal == "Запуск"
    assert created[0].due_at is not None
    assert created[1].due_at is None


async def test_create_tasks_from_ai_fallback(db, user):
    services = SimpleNamespace(tasks=TaskService(), settings=get_settings())
    created, errors = await _create_tasks_from_ai(
        db,
        services,
        user,
        "создай задачу !high завтра 09:00 купить хлеб",
        [],
    )
    assert len(created) == 1
    assert created[0].title == "купить хлеб"
    assert created[0].priority == "high"
    assert created[0].due_at is not None
    assert errors == []


async def test_create_tasks_from_ai_invalid_due(db, user):
    services = SimpleNamespace(tasks=TaskService(), settings=get_settings())
    created, errors = await _create_tasks_from_ai(
        db, services, user, "план", [TaskSpec(title="x", due="когда-нибудь")]
    )
    assert created == []
    assert errors and "Не удалось разобрать срок" in errors[0]


async def test_create_tasks_from_ai_limit(db, user):
    settings = get_settings().model_copy(update={"task_max_per_user": 1})
    services = SimpleNamespace(tasks=TaskService(), settings=settings)
    created, errors = await _create_tasks_from_ai(
        db, services, user, "план", [TaskSpec(title="a"), TaskSpec(title="b")]
    )
    assert len(created) == 1
    assert errors and "лимит" in errors[0].lower()


# ----------------------------------------------------------------------
# OpenClaw directive
# ----------------------------------------------------------------------


async def test_send_message_appends_task_directive(db, user):
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)
    result = await service.send_message(
        db, user, "Помоги организовать запуск моего проекта за 30 дней"
    )
    assert result.ok
    content = captured["body"]["messages"][0]["content"]
    assert "TASK:" in content
    await service.aclose()


async def test_send_message_omits_task_directive_for_normal_text(db, user):
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)
    result = await service.send_message(db, user, "расскажи анекдот")
    assert result.ok
    content = captured["body"]["messages"][0]["content"]
    assert "TASK:" not in content
    await service.aclose()


# ----------------------------------------------------------------------
# Scheduler
# ----------------------------------------------------------------------


async def test_scheduler_sends_overdue_task_notification_once(db, user):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = TaskService()
    task = await svc.create(
        db,
        user,
        "Просроченная задача",
        due_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    await scheduler.run_once()
    messages = [
        m
        for m in bot.messages
        if m[0] == user.telegram_id and "Просроченные задачи" in m[1]
    ]
    assert len(messages) == 1
    assert "Просроченная задача" in messages[0][1]
    await db.refresh(task)
    assert task.overdue_notified_at is not None

    await scheduler.run_once()
    messages = [
        m
        for m in bot.messages
        if m[0] == user.telegram_id and "Просроченные задачи" in m[1]
    ]
    assert len(messages) == 1


async def test_scheduler_overdue_task_blocked_user_skipped(db, user):
    user.is_blocked = True
    await db.commit()
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = TaskService()
    task = await svc.create(
        db,
        user,
        "blocked task",
        due_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    await scheduler.run_once()
    assert not any(m[0] == user.telegram_id for m in bot.messages)
    await db.refresh(task)
    assert task.overdue_notified_at is not None


async def test_scheduler_overdue_task_done_not_notified(db, user):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = TaskService()
    task = await svc.create(
        db,
        user,
        "done task",
        due_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    await svc.complete(db, user, str(task.id))
    await scheduler.run_once()
    assert not any(
        m[0] == user.telegram_id and "Просроченные задачи" in m[1]
        for m in bot.messages
    )
    await db.refresh(task)
    assert task.overdue_notified_at is None


async def test_scheduler_overdue_task_failure_still_marks_notified(db, user):
    bot = FakeBot()
    bot.fail = True
    scheduler = _scheduler(bot)
    svc = TaskService()
    task = await svc.create(
        db,
        user,
        "will fail",
        due_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    await scheduler.run_once()
    await db.refresh(task)
    assert task.overdue_notified_at is not None


# ----------------------------------------------------------------------
# GDPR / Admin
# ----------------------------------------------------------------------


async def test_gdpr_deletion_removes_tasks(db, user):
    svc = TaskService()
    await svc.create(db, user, "secret task")
    result = await MemoryService().delete_all_data(db, user)
    assert result["tasks_deleted"] >= 1
    assert await svc.list_active(db, user) == []


async def test_admin_tasks_endpoint(admin_client, db, user):
    svc = TaskService()
    await svc.create(db, user, "admin visible task", goal="Цель", priority="high")
    response = await admin_client.get("/api/admin/tasks")
    assert response.status_code == 200
    data = response.json()["tasks"]
    assert any(t["title"] == "admin visible task" for t in data)
