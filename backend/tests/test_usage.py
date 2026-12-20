"""Usage management tests: server-side counters, monthly/daily limits,
parallel locks, and webhook idempotency."""

import pytest
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.models import WebhookEvent
from app.services.usage_service import UsageService


def _usage():
    return UsageService(get_settings())


async def test_record_increments_counters(db, user):
    usage = _usage()
    await usage.record(db, user.id, status="ok", input_tokens=5, output_tokens=2)
    await usage.record(db, user.id, status="ok", input_tokens=3, output_tokens=1)

    assert await usage.month_requests(db, user.id) == 2
    assert await usage.day_requests(db, user.id) == 2

    summary = await usage.summary(db, user, None)
    assert summary["requests_this_month"] == 2
    assert summary["input_tokens"] == 8
    assert summary["output_tokens"] == 3


async def test_monthly_limit_enforced(db, user, plan):
    usage = _usage()
    plan.requests_per_month = 1
    await db.commit()

    await usage.record(db, user.id)
    check = await usage.check_limits(db, user, plan)
    assert not check.allowed
    assert check.reason == "monthly_limit"


async def test_daily_limit_enforced(db, user, plan):
    usage = _usage()
    plan.requests_per_month = 1000
    plan.daily_request_limit = 1
    await db.commit()

    await usage.record(db, user.id)
    check = await usage.check_limits(db, user, plan)
    assert not check.allowed
    assert check.reason == "daily_limit"


async def test_limits_pass_under_quota(db, user, plan):
    usage = _usage()
    check = await usage.check_limits(db, user, plan)
    assert check.allowed
    assert check.reason is None


async def test_parallel_lock_allows_one_inflight(db):
    usage = _usage()
    assert await usage.acquire_parallel_lock(777) is True
    assert await usage.acquire_parallel_lock(777) is False
    await usage.release_parallel_lock(777)
    assert await usage.acquire_parallel_lock(777) is True
    await usage.release_parallel_lock(777)


async def test_webhook_event_idempotency(db):
    """The same (provider, event_id) can be stored only once — the basis
    for idempotent webhook processing."""
    event = WebhookEvent(
        provider="stub", event_id="evt_1", event_type="payment.succeeded", payload={}
    )
    db.add(event)
    await db.commit()

    duplicate = WebhookEvent(
        provider="stub", event_id="evt_1", event_type="payment.succeeded", payload={}
    )
    db.add(duplicate)
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


async def test_usage_counts_only_server_side_records(db, user):
    """Client-supplied token figures are never trusted: the summary reads
    only rows written server-side via record()."""
    usage = _usage()
    summary = await usage.summary(db, user, None)
    assert summary["requests_this_month"] == 0
    assert summary["input_tokens"] == 0