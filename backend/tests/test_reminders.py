"""Reminders, scheduler and digest tests."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlalchemy import delete, select

from app.bot.handlers.chat import _create_reminders_from_ai
from app.config import get_settings
from app.database import async_session_factory
from app.models import Reminder, Subscription, SubscriptionStatus, SystemSetting, User
from app.models.reminder import ReminderStatus
from app.services.digest_service import DigestService
from app.services.memory_service import MemoryService
from app.services.payment_provider import get_payment_provider
from app.services.reminder_service import ReminderService
from app.services.scheduler_service import SchedulerService
from app.services.subscription_service import SubscriptionService
from app.services.usage_service import UsageService
from app.utils.recurrence import (
    describe_recurrence,
    next_occurrence,
    normalize_recurrence,
    parse_recurrence_from_text,
)
from app.utils.reminder_text import (
    build_reminder_directive,
    extract_reminder_directives,
    looks_like_reminder_request,
    strip_reminder_trigger,
)
from app.utils.timeparse import (
    as_utc,
    format_local,
    format_local_date,
    get_timezone,
    is_valid_timezone,
    next_default_time,
    parse_when,
    parse_when_prefix,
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
    )


# ----------------------------------------------------------------------
# Time parsing
# ----------------------------------------------------------------------


def test_parse_relative_minutes():
    assert parse_when("через 10 минут", "UTC", NOW) == NOW + timedelta(minutes=10)


def test_parse_relative_compact():
    assert parse_when("2h", "UTC", NOW) == NOW + timedelta(hours=2)
    assert parse_when("1d", "UTC", NOW) == NOW + timedelta(days=1)


def test_parse_relative_with_text():
    due, text = parse_when_prefix("через 30 минут позвонить маме", "UTC", NOW)
    assert due == NOW + timedelta(minutes=30)
    assert text == "позвонить маме"


def test_parse_relative_without_number():
    assert parse_when("через час", "UTC", NOW) == NOW + timedelta(hours=1)


def test_parse_tomorrow_time_in_user_timezone():
    # 2026-12-25 12:00 UTC = 15:00 MSK; tomorrow 09:00 MSK = 06:00 UTC.
    due = parse_when("завтра 09:00", "Europe/Moscow", NOW)
    assert due == datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)


def test_parse_dmy_with_year():
    due = parse_when("26.12.2026 18:30", "UTC", NOW)
    assert due == datetime(2026, 12, 26, 18, 30, tzinfo=timezone.utc)


def test_parse_dmy_without_year_rolls_to_next_year():
    due = parse_when("25.12 10:00", "UTC", NOW)
    assert due == datetime(2027, 12, 25, 10, 0, tzinfo=timezone.utc)


def test_parse_time_with_v_prefix():
    assert parse_when("в 9", "UTC", NOW) == datetime(
        2026, 12, 26, 9, 0, tzinfo=timezone.utc
    )
    assert parse_when("в 18:30", "UTC", NOW) == datetime(
        2026, 12, 25, 18, 30, tzinfo=timezone.utc
    )
    due, text = parse_when_prefix("в 9 часов позвонить", "UTC", NOW)
    assert due == datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
    assert text == "позвонить"


def test_parse_dayword_with_time_suffix():
    due, text = parse_when_prefix("завтра в 9 утра позвонить", "UTC", NOW)
    assert due == datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
    assert text == "позвонить"


def test_parse_time_only_rolls_to_tomorrow():
    due = parse_when("10:30", "UTC", NOW)
    assert due == datetime(2026, 12, 26, 10, 30, tzinfo=timezone.utc)


def test_parse_iso_datetime():
    due = parse_when("2026-12-26T10:00:00Z", "UTC", NOW)
    assert due == datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)


def test_parse_dayword_with_v_and_single_digit_hour():
    assert parse_when("завтра в 9", "UTC", NOW) == datetime(
        2026, 12, 26, 9, 0, tzinfo=timezone.utc
    )
    assert parse_when("сегодня в 18:30", "UTC", NOW) == datetime(
        2026, 12, 25, 18, 30, tzinfo=timezone.utc
    )


def test_parse_dayword_defaults():
    assert parse_when("завтра", "UTC", NOW) == datetime(
        2026, 12, 26, 9, 0, tzinfo=timezone.utc
    )
    # "сегодня" without a time means one hour from now.
    assert parse_when("сегодня", "UTC", NOW) == NOW + timedelta(hours=1)


def test_parse_invalid_returns_none():
    assert parse_when("когда-нибудь", "UTC", NOW) is None
    assert parse_when("", "UTC", NOW) is None
    assert parse_when("25:99", "UTC", NOW) is None


def test_timezone_validation_and_fallback():
    assert is_valid_timezone("Europe/Moscow")
    assert not is_valid_timezone("Mars/Olympus")
    assert not is_valid_timezone("")
    assert get_timezone("bad").key == "UTC"


def test_reminder_text_helpers():
    assert looks_like_reminder_request("напомни завтра в 9 про встречу")
    assert looks_like_reminder_request("Remind me in 10 minutes")
    assert looks_like_reminder_request("поставь будильник на 7")
    assert not looks_like_reminder_request("расскажи анекдот")

    assert (
        strip_reminder_trigger("напомни мне завтра в 9 про встречу")
        == "завтра в 9 про встречу"
    )
    assert strip_reminder_trigger("remind me in 10 minutes") == "in 10 minutes"


def test_extract_reminder_directives_pipe():
    reply = (
        "Хорошо, напомню.\n"
        "REMINDER: 2026-12-26T09:00:00+03:00 | позвонить маме"
    )
    cleaned, reminders = extract_reminder_directives(reply)
    assert cleaned == "Хорошо, напомню."
    assert reminders == [("2026-12-26T09:00:00+03:00", "позвонить маме", None)]


def test_extract_reminder_directives_json_and_multiple():
    reply = (
        "Готово.\n"
        'REMINDER: {"when": "2026-12-26T09:00:00+03:00", "text": "встреча"}\n'
        "REMINDER: завтра 10:00 | позвонить"
    )
    cleaned, reminders = extract_reminder_directives(reply)
    assert cleaned == "Готово."
    assert reminders == [
        ("2026-12-26T09:00:00+03:00", "встреча", None),
        ("завтра 10:00", "позвонить", None),
    ]


def test_extract_reminder_directives_json_with_pipe():
    reply = 'REMINDER: {"when": "2026-12-26T09:00:00+03:00", "text": "a | b"}'
    cleaned, reminders = extract_reminder_directives(reply)
    assert cleaned == ""
    assert reminders == [("2026-12-26T09:00:00+03:00", "a | b", None)]


def test_extract_reminder_directives_drops_malformed_english():
    cleaned, reminders = extract_reminder_directives(
        "Текст\nREMINDER: завтра в 9 без разделителя"
    )
    assert cleaned == "Текст"
    assert reminders == []


def test_extract_reminder_directives_keeps_russian_prose():
    cleaned, reminders = extract_reminder_directives(
        "Напоминание: не забудь позвонить"
    )
    assert cleaned == "Напоминание: не забудь позвонить"
    assert reminders == []


def test_build_reminder_directive_contains_time_and_tz():
    directive = build_reminder_directive("Europe/Moscow", NOW)
    assert "REMINDER:" in directive
    assert "2026-12-25T12:00:00Z" in directive
    assert "Europe/Moscow" in directive
    assert "2026-12-25 15:00" in directive
    assert "repeat=" in directive


def test_extract_reminder_directives_with_repeat_pipe():
    reply = (
        "Хорошо.\n"
        "REMINDER: 2026-12-26T09:00:00+03:00 | принять витамины | repeat=daily\n"
        "REMINDER: завтра 10:00 | вынести мусор | repeat=every:2d"
    )
    cleaned, reminders = extract_reminder_directives(reply)
    assert cleaned == "Хорошо."
    assert reminders == [
        ("2026-12-26T09:00:00+03:00", "принять витамины", "daily"),
        ("завтра 10:00", "вынести мусор", "every:2d"),
    ]


def test_extract_reminder_directives_with_repeat_json():
    reply = (
        'REMINDER: {"when": "2026-12-26T09:00:00+03:00", '
        '"text": "зарядка", "repeat": "по будням"}'
    )
    cleaned, reminders = extract_reminder_directives(reply)
    assert cleaned == ""
    assert reminders == [("2026-12-26T09:00:00+03:00", "зарядка", "weekdays")]


def test_extract_reminder_directives_keeps_pipe_in_repeating_text():
    reply = "REMINDER: завтра 10:00 | a | b | repeat=weekly"
    cleaned, reminders = extract_reminder_directives(reply)
    assert cleaned == ""
    assert reminders == [("завтра 10:00", "a | b", "weekly")]


# ----------------------------------------------------------------------
# Recurrence
# ----------------------------------------------------------------------


def test_normalize_recurrence_aliases():
    assert normalize_recurrence("каждый день") == "daily"
    assert normalize_recurrence("daily") == "daily"
    assert normalize_recurrence("через день") == "every:2d"
    assert normalize_recurrence("every other day") == "every:2d"
    assert normalize_recurrence("каждые 3 дня") == "every:3d"
    assert normalize_recurrence("every 2 weeks") == "every:2w"
    assert normalize_recurrence("по будням") == "weekdays"
    assert normalize_recurrence("каждую неделю") == "weekly"
    assert normalize_recurrence("каждый месяц") == "monthly"
    assert normalize_recurrence("ежегодно") == "yearly"
    assert normalize_recurrence("repeat=daily") == "daily"
    assert normalize_recurrence("none") is None
    assert normalize_recurrence("") is None
    assert normalize_recurrence("каждый час") is None


def test_parse_recurrence_from_text():
    rule, rest = parse_recurrence_from_text("каждый день в 9 принимать витамины")
    assert rule == "daily"
    assert rest == "в 9 принимать витамины"

    rule, rest = parse_recurrence_from_text("через день в 10 вынести мусор")
    assert rule == "every:2d"
    assert rest == "в 10 вынести мусор"

    rule, rest = parse_recurrence_from_text("по будням 08:30 зарядка")
    assert rule == "weekdays"
    assert rest == "08:30 зарядка"

    rule, rest = parse_recurrence_from_text("каждые 3 недели позвонить")
    assert rule == "every:3w"
    assert rest == "позвонить"

    # "через 10 минут" is a one-off relative time, not a recurrence.
    rule, rest = parse_recurrence_from_text("через 10 минут позвонить")
    assert rule is None
    assert rest == "через 10 минут позвонить"


def test_next_occurrence_daily_and_every_other_day():
    due = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)  # 09:00 MSK
    nxt = next_occurrence(due, "daily", "Europe/Moscow", now=due)
    assert nxt == datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)

    nxt = next_occurrence(
        due, "every:2d", "Europe/Moscow", now=due + timedelta(hours=1)
    )
    assert nxt == datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)


def test_next_occurrence_skips_missed_days():
    due = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    nxt = next_occurrence(due, "daily", "UTC", now=now)
    assert nxt == datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)


def test_next_occurrence_weekdays_skips_weekend():
    friday = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)
    assert friday.weekday() == 4
    nxt = next_occurrence(friday, "weekdays", "UTC", now=friday)
    assert nxt == datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)


def test_next_occurrence_monthly_clamps_and_keeps_anchor_day():
    jan31 = datetime(2026, 1, 31, 9, 0, tzinfo=timezone.utc)
    feb28 = next_occurrence(jan31, "monthly", "UTC", now=jan31)
    assert feb28 == datetime(2026, 2, 28, 9, 0, tzinfo=timezone.utc)
    # The clamped February date must not shift March to the 28th.
    mar31 = next_occurrence(
        feb28, "monthly", "UTC", now=feb28, anchor_at=jan31
    )
    assert mar31 == datetime(2026, 3, 31, 9, 0, tzinfo=timezone.utc)


def test_next_occurrence_yearly_leap_day():
    leap = datetime(2028, 2, 29, 9, 0, tzinfo=timezone.utc)
    nxt = next_occurrence(leap, "yearly", "UTC", now=leap)
    assert nxt == datetime(2029, 2, 28, 9, 0, tzinfo=timezone.utc)


def test_next_occurrence_one_off_is_none():
    due = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)
    assert next_occurrence(due, None, "UTC", now=due) is None


def test_describe_recurrence():
    assert describe_recurrence("daily") == "каждый день"
    assert describe_recurrence("every:2d") == "через день"
    assert describe_recurrence("every:5d") == "каждые 5 дней"
    assert describe_recurrence("weekdays") == "по будням"
    assert describe_recurrence("every:2w") == "каждые 2 недели"
    assert describe_recurrence(None) == ""


def test_next_default_time():
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    assert next_default_time("UTC", now) == datetime(
        2026, 12, 26, 9, 0, tzinfo=timezone.utc
    )
    # 12:00 UTC = 15:00 MSK, so the next 09:00 local is tomorrow.
    assert next_default_time("Europe/Moscow", now) == datetime(
        2026, 12, 26, 6, 0, tzinfo=timezone.utc
    )


def test_migration_revision_ids_fit_alembic_version():
    versions_dir = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    for path in versions_dir.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        match = re.search(r'^revision:\s*str\s*=\s*"([^"]+)"', text, re.M)
        if match:
            revision = match.group(1)
            assert len(revision) <= 32, (
                f"{path.name}: revision {revision!r} is {len(revision)} chars "
                "(alembic_version.version_num is varchar(32))"
            )


def test_format_local():
    assert (
        format_local(datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc), "Europe/Moscow")
        == "25.12.2026 15:00"
    )


def test_format_local_date():
    # 23:30 UTC is already the next day in Moscow.
    assert (
        format_local_date(
            datetime(2026, 12, 25, 23, 30, tzinfo=timezone.utc), "Europe/Moscow"
        )
        == "26.12.2026"
    )


# ----------------------------------------------------------------------
# Reminder service
# ----------------------------------------------------------------------


async def test_create_list_cancel(db, user):
    svc = ReminderService()
    due = datetime.now(timezone.utc) + timedelta(hours=1)
    reminder = await svc.create(db, user, "test reminder", due)

    assert reminder.status == ReminderStatus.PENDING.value
    pending = await svc.list_pending(db, user)
    assert [r.id for r in pending] == [reminder.id]

    cancelled = await svc.cancel(db, user, str(reminder.id))
    assert cancelled is not None
    assert cancelled.status == ReminderStatus.CANCELLED.value
    assert await svc.list_pending(db, user) == []


async def test_cancel_other_users_reminder_is_denied(db, user):
    other = User(telegram_id=next_telegram_id(), username="other")
    db.add(other)
    await db.commit()
    await db.refresh(other)

    svc = ReminderService()
    reminder = await svc.create(
        db, user, "secret", datetime.now(timezone.utc) + timedelta(hours=1)
    )
    assert await svc.cancel(db, other, str(reminder.id)) is None
    assert len(await svc.list_pending(db, user)) == 1


async def test_gdpr_deletion_removes_reminders_and_digest_prefs(db, user):
    svc = ReminderService()
    await svc.create(
        db, user, "secret", datetime.now(timezone.utc) + timedelta(hours=1)
    )
    user.digest_enabled = True
    user.timezone = "Europe/Moscow"
    await db.commit()

    result = await MemoryService().delete_all_data(db, user)

    assert result["reminders_deleted"] >= 1
    assert await svc.list_pending(db, user) == []
    assert user.digest_enabled is False
    assert user.timezone == "UTC"


async def test_send_message_appends_reminder_directive(db, user):
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)
    result = await service.send_message(
        db, user, "напомни завтра в 9 про встречу"
    )
    assert result.ok
    content = captured["body"]["messages"][0]["content"]
    assert "REMINDER:" in content
    assert "Часовой пояс пользователя: UTC" in content
    await service.aclose()


async def test_send_message_omits_reminder_directive_for_normal_text(db, user):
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
    assert "REMINDER:" not in content
    await service.aclose()


async def test_send_message_includes_user_timezone_and_local_time(db, user):
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    service = await make_mock_service(handler)
    await service.create_user_session(db, user)
    result = await service.send_message(db, user, "который час?")
    assert result.ok
    content = captured["body"]["messages"][0]["content"]
    assert "Часовой пояс пользователя: UTC" in content
    assert "Текущее локальное время пользователя:" in content
    await service.aclose()


async def test_create_reminders_from_ai_specs(db, user):
    services = SimpleNamespace(
        reminders=ReminderService(), settings=get_settings()
    )
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    created, errors = await _create_reminders_from_ai(
        db,
        services,
        user,
        "напомни завтра в 9 про встречу",
        [(future, "позвонить маме")],
    )
    assert len(created) == 1
    assert created[0].text == "позвонить маме"
    assert created[0].recurrence is None
    assert errors == []


async def test_create_reminders_from_ai_with_recurrence(db, user):
    services = SimpleNamespace(
        reminders=ReminderService(), settings=get_settings()
    )
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    created, errors = await _create_reminders_from_ai(
        db,
        services,
        user,
        "напоминай каждый день пить воду",
        [(future, "пить воду", "daily")],
    )
    assert len(created) == 1
    assert created[0].recurrence == "daily"
    assert created[0].anchor_at is not None
    assert errors == []


async def test_create_reminders_from_ai_fallback_recurrence(db, user):
    services = SimpleNamespace(
        reminders=ReminderService(), settings=get_settings()
    )
    created, errors = await _create_reminders_from_ai(
        db,
        services,
        user,
        "напомни через день в 10 вынести мусор",
        [],
    )
    assert len(created) == 1
    assert created[0].recurrence == "every:2d"
    assert created[0].text == "вынести мусор"
    assert errors == []


async def test_create_reminders_from_ai_recurrence_without_time(db, user):
    services = SimpleNamespace(
        reminders=ReminderService(), settings=get_settings()
    )
    created, errors = await _create_reminders_from_ai(
        db,
        services,
        user,
        "напоминай каждый день принимать витамины",
        [],
    )
    assert len(created) == 1
    assert created[0].recurrence == "daily"
    assert created[0].text == "принимать витамины"
    assert errors == []


async def test_create_reminders_from_ai_fallback(db, user):
    services = SimpleNamespace(
        reminders=ReminderService(), settings=get_settings()
    )
    created, errors = await _create_reminders_from_ai(
        db, services, user, "напомни через 10 минут позвонить маме", []
    )
    assert len(created) == 1
    assert created[0].text == "позвонить маме"
    assert errors == []


async def test_create_reminders_from_ai_invalid_time(db, user):
    services = SimpleNamespace(
        reminders=ReminderService(), settings=get_settings()
    )
    created, errors = await _create_reminders_from_ai(
        db, services, user, "напомни когда-нибудь", [("когда-нибудь", "текст")]
    )
    assert created == []
    assert errors and "Не удалось разобрать время" in errors[0]


async def test_due_returns_only_pending_past_due(db, user):
    svc = ReminderService()
    now = datetime.now(timezone.utc)
    past = await svc.create(db, user, "past", now - timedelta(minutes=1))
    future = await svc.create(db, user, "future", now + timedelta(hours=1))

    due_ids = {r.id for r in await svc.due(db, now)}
    assert past.id in due_ids
    assert future.id not in due_ids


# ----------------------------------------------------------------------
# Digest service
# ----------------------------------------------------------------------


def test_digest_is_due_daily():
    svc = DigestService(get_settings())
    user = User(
        telegram_id=1,
        digest_enabled=True,
        digest_frequency="daily",
        digest_hour=9,
        timezone="UTC",
    )
    due_time = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
    assert svc.is_due(user, due_time)
    user.last_digest_at = due_time
    assert not svc.is_due(user, due_time + timedelta(minutes=30))
    assert svc.is_due(user, due_time + timedelta(days=1))


def test_digest_is_due_weekly_monday():
    svc = DigestService(get_settings())
    user = User(
        telegram_id=1,
        digest_enabled=True,
        digest_frequency="weekly",
        digest_hour=9,
        timezone="UTC",
    )
    monday = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)
    assert monday.weekday() == 0
    assert svc.is_due(user, monday)
    assert not svc.is_due(user, monday + timedelta(days=1))
    user.last_digest_at = monday
    assert not svc.is_due(user, monday + timedelta(minutes=30))
    assert svc.is_due(user, monday + timedelta(days=7))


def test_digest_not_due_when_disabled():
    svc = DigestService(get_settings())
    user = User(telegram_id=1, digest_enabled=False, digest_hour=9, timezone="UTC")
    assert not svc.is_due(user, datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc))


async def test_build_digest_contains_usage_and_subscription(db, user, plan):
    subscription = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE.value,
        expires_at=datetime.now(timezone.utc) + timedelta(days=10),
    )
    db.add(subscription)
    await db.commit()

    usage = UsageService(get_settings())
    await usage.record(db, user.id)
    subscriptions = SubscriptionService(
        get_settings(), get_payment_provider(get_settings())
    )
    digests = DigestService(get_settings())

    text = await digests.build(db, user, usage, subscriptions)
    assert "Дайджест" in text
    assert plan.name in text
    assert "Запросов за сегодня: 1" in text
    assert "Осталось в месяце: 299" in text


async def test_build_weekly_digest(db, user):
    user.digest_frequency = "weekly"
    await db.commit()
    usage = UsageService(get_settings())
    await usage.record(db, user.id)
    subscriptions = SubscriptionService(
        get_settings(), get_payment_provider(get_settings())
    )
    digests = DigestService(get_settings())

    text = await digests.build(db, user, usage, subscriptions)
    assert "за неделю" in text
    assert "Запросов за неделю: 1" in text


async def test_renewal_resets_expiry_reminder_flag(db, user, plan):
    subscriptions = SubscriptionService(
        get_settings(), get_payment_provider(get_settings())
    )
    subscription = await subscriptions.activate_from_webhook(
        db, user=user, plan_code=plan.code, external_ref="ref-1"
    )
    subscription.expiry_reminder_sent_at = datetime.now(timezone.utc)
    subscription.expired_notified_at = datetime.now(timezone.utc)
    await db.commit()

    renewed = await subscriptions.activate_from_webhook(
        db, user=user, plan_code=plan.code, external_ref="ref-2"
    )
    assert renewed.expiry_reminder_sent_at is None
    assert renewed.expired_notified_at is None


async def test_send_digest_updates_last_digest_at(db, user):
    bot = FakeBot()
    usage = UsageService(get_settings())
    subscriptions = SubscriptionService(
        get_settings(), get_payment_provider(get_settings())
    )
    digests = DigestService(get_settings())
    now = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)

    assert await digests.send(bot, db, user, usage, subscriptions, now=now)
    assert len(bot.messages) == 1
    assert bot.messages[0][0] == user.telegram_id
    assert user.last_digest_at == now


async def test_send_digest_failure_still_marks_last_digest_at(db, user):
    bot = FakeBot()
    bot.fail = True
    usage = UsageService(get_settings())
    subscriptions = SubscriptionService(
        get_settings(), get_payment_provider(get_settings())
    )
    digests = DigestService(get_settings())
    now = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)

    assert not await digests.send(bot, db, user, usage, subscriptions, now=now)
    assert user.last_digest_at == now


# ----------------------------------------------------------------------
# Scheduler
# ----------------------------------------------------------------------


async def test_scheduler_delivers_due_reminder(db, user):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = ReminderService()
    reminder = await svc.create(
        db, user, "Позвонить маме", datetime.now(timezone.utc) - timedelta(seconds=5)
    )

    await scheduler.run_once()

    assert any(
        chat_id == user.telegram_id and "Позвонить маме" in text
        for chat_id, text, _ in bot.messages
    )
    await db.refresh(reminder)
    assert reminder.status == ReminderStatus.SENT.value
    assert reminder.sent_at is not None


async def test_scheduler_reschedules_repeating_reminder(db, user):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = ReminderService()
    due = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
    reminder = await svc.create(
        db,
        user,
        "принять витамины",
        due,
        recurrence="daily",
    )

    await scheduler.run_once(now=due + timedelta(seconds=5))

    assert any(
        chat_id == user.telegram_id
        and "принять витамины" in text
        and "каждый день" in text
        for chat_id, text, _ in bot.messages
    )
    await db.refresh(reminder)
    assert reminder.status == ReminderStatus.PENDING.value
    assert as_utc(reminder.due_at) == datetime(
        2026, 12, 26, 9, 0, tzinfo=timezone.utc
    )
    assert reminder.sent_at is not None

    # The next tick before the new due time must not resend.
    await scheduler.run_once(now=due + timedelta(hours=1))
    assert (
        len(
            [
                m
                for m in bot.messages
                if m[0] == user.telegram_id and "принять витамины" in m[1]
            ]
        )
        == 1
    )

    # Once the next due time arrives it is delivered again.
    next_due = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
    await scheduler.run_once(now=next_due + timedelta(seconds=1))
    assert (
        len(
            [
                m
                for m in bot.messages
                if m[0] == user.telegram_id and "принять витамины" in m[1]
            ]
        )
        == 2
    )
    await db.refresh(reminder)
    assert as_utc(reminder.due_at) == datetime(
        2026, 12, 27, 9, 0, tzinfo=timezone.utc
    )


async def test_scheduler_keeps_monthly_anchor_day(db, user):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = ReminderService()
    jan31 = datetime(2026, 1, 31, 9, 0, tzinfo=timezone.utc)
    reminder = await svc.create(
        db, user, "оплатить счёт", jan31, recurrence="monthly"
    )

    feb28 = datetime(2026, 2, 28, 9, 0, tzinfo=timezone.utc)
    await scheduler.run_once(now=feb28)
    await db.refresh(reminder)
    assert as_utc(reminder.due_at) == datetime(
        2026, 3, 31, 9, 0, tzinfo=timezone.utc
    )
    assert reminder.status == ReminderStatus.PENDING.value


async def test_scheduler_marks_failed_for_blocked_user(db, user):
    user.is_blocked = True
    await db.commit()
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = ReminderService()
    reminder = await svc.create(
        db, user, "blocked", datetime.now(timezone.utc) - timedelta(seconds=1)
    )

    await scheduler.run_once()

    assert not any(chat_id == user.telegram_id for chat_id, _, _ in bot.messages)
    await db.refresh(reminder)
    assert reminder.status == ReminderStatus.FAILED.value


async def test_scheduler_reminder_failure_marks_failed(db, user):
    bot = FakeBot()
    bot.fail = True
    scheduler = _scheduler(bot)
    svc = ReminderService()
    reminder = await svc.create(
        db, user, "will fail", datetime.now(timezone.utc) - timedelta(seconds=1)
    )

    await scheduler.run_once()

    await db.refresh(reminder)
    assert reminder.status == ReminderStatus.FAILED.value


async def test_scheduler_sends_subscription_expiry_once(db, user, plan):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    subscription = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE.value,
        expires_at=datetime.now(timezone.utc) + timedelta(days=2),
    )
    db.add(subscription)
    await db.commit()
    await db.refresh(subscription)

    await scheduler.run_once()
    messages = [
        m
        for m in bot.messages
        if m[0] == user.telegram_id and "Подписка" in m[1]
    ]
    assert len(messages) == 1
    await db.refresh(subscription)
    assert subscription.expiry_reminder_sent_at is not None

    await scheduler.run_once()
    messages = [
        m
        for m in bot.messages
        if m[0] == user.telegram_id and "Подписка" in m[1]
    ]
    assert len(messages) == 1


async def test_scheduler_sends_expired_notification_once(db, user, plan):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    subscription = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE.value,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    db.add(subscription)
    await db.commit()
    await db.refresh(subscription)

    await scheduler.run_once()
    messages = [
        m for m in bot.messages if m[0] == user.telegram_id and "истекла" in m[1]
    ]
    assert len(messages) == 1
    await db.refresh(subscription)
    assert subscription.expired_notified_at is not None

    await scheduler.run_once()
    messages = [
        m for m in bot.messages if m[0] == user.telegram_id and "истекла" in m[1]
    ]
    assert len(messages) == 1


async def test_scheduler_skips_expired_notice_if_renewed(db, user, plan):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    expired = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE.value,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    active = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE.value,
        expires_at=datetime.now(timezone.utc) + timedelta(days=10),
    )
    db.add_all([expired, active])
    await db.commit()
    await db.refresh(expired)

    await scheduler.run_once()
    assert not any(
        m[0] == user.telegram_id and "истекла" in m[1] for m in bot.messages
    )
    await db.refresh(expired)
    assert expired.expired_notified_at is not None


async def test_scheduler_ignores_old_expired_subscription(db, user, plan):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    old = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE.value,
        expires_at=datetime.now(timezone.utc) - timedelta(days=30),
    )
    db.add(old)
    await db.commit()

    await scheduler.run_once()
    assert not any(
        m[0] == user.telegram_id and "истекла" in m[1] for m in bot.messages
    )


async def test_scheduler_respects_subscription_reminder_days_setting(db, user, plan):
    db.add(SystemSetting(key="subscription_reminder_days", value="0"))
    await db.commit()
    bot = FakeBot()
    scheduler = _scheduler(bot)
    subscription = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE.value,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.add(subscription)
    await db.commit()

    await scheduler.run_once()

    assert not any(
        m[0] == user.telegram_id and "Подписка" in m[1] for m in bot.messages
    )
    await db.execute(
        delete(SystemSetting).where(SystemSetting.key == "subscription_reminder_days")
    )
    await db.commit()


async def test_scheduler_sends_digest_once(db, user):
    user.digest_enabled = True
    user.digest_frequency = "daily"
    user.digest_hour = 9
    user.timezone = "UTC"
    await db.commit()

    bot = FakeBot()
    scheduler = _scheduler(bot)
    now = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)

    await scheduler.run_once(now=now)
    messages = [
        m for m in bot.messages if m[0] == user.telegram_id and "Дайджест" in m[1]
    ]
    assert len(messages) == 1
    await db.refresh(user)
    assert user.last_digest_at is not None

    await scheduler.run_once(now=now + timedelta(minutes=1))
    messages = [
        m for m in bot.messages if m[0] == user.telegram_id and "Дайджест" in m[1]
    ]
    assert len(messages) == 1


async def test_scheduler_respects_global_digest_disabled(db, user):
    db.add(SystemSetting(key="digest_enabled", value="false"))
    await db.commit()
    user.digest_enabled = True
    user.digest_frequency = "daily"
    user.digest_hour = 9
    user.timezone = "UTC"
    await db.commit()

    bot = FakeBot()
    scheduler = _scheduler(bot)
    await scheduler.run_once(now=datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc))

    assert not any(
        m[0] == user.telegram_id and "Дайджест" in m[1] for m in bot.messages
    )
    await db.execute(
        delete(SystemSetting).where(SystemSetting.key == "digest_enabled")
    )
    await db.commit()


async def test_scheduler_cleanup_removes_old_non_pending(db, user):
    bot = FakeBot()
    scheduler = _scheduler(bot)
    svc = ReminderService()
    old = await svc.create(
        db, user, "old", datetime.now(timezone.utc) - timedelta(days=60)
    )
    old.status = ReminderStatus.SENT.value
    old.created_at = datetime.now(timezone.utc) - timedelta(days=60)
    await db.commit()

    await scheduler.run_once()

    remaining = (
        await db.execute(select(Reminder).where(Reminder.id == old.id))
    ).scalar_one_or_none()
    assert remaining is None


# ----------------------------------------------------------------------
# Admin API
# ----------------------------------------------------------------------


async def test_admin_reminders_endpoint(admin_client, db, user):
    svc = ReminderService()
    await svc.create(
        db, user, "admin visible", datetime.now(timezone.utc) + timedelta(hours=1)
    )
    await svc.create(
        db,
        user,
        "admin repeating",
        datetime.now(timezone.utc) + timedelta(hours=1),
        recurrence="daily",
    )
    response = await admin_client.get("/api/admin/reminders")
    assert response.status_code == 200
    data = response.json()["reminders"]
    assert any(r["text"] == "admin visible" for r in data)
    repeating = [r for r in data if r["text"] == "admin repeating"]
    assert repeating and repeating[0]["recurrence"] == "daily"


async def test_admin_settings_digest_fields(admin_client):
    headers = {"X-CSRF-Token": admin_client.admin_csrf}
    response = await admin_client.post(
        "/api/admin/settings",
        json={"digest_enabled": False, "subscription_reminder_days": 5},
        headers=headers,
    )
    assert response.status_code == 200

    settings = (await admin_client.get("/api/admin/settings")).json()["settings"]
    assert settings["digest_enabled"] == "False"
    assert settings["subscription_reminder_days"] == "5"

    # Restore defaults so later tests are not affected.
    await admin_client.post(
        "/api/admin/settings",
        json={"digest_enabled": True, "subscription_reminder_days": 3},
        headers=headers,
    )
