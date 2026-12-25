"""Usage tracking, monthly/daily limits and rate limiting.

Billing unit is the server-side request counter (see docs/ARCHITECTURE.md
section 1.6). Token figures are best-effort and never trusted from clients.

Rate limiting and parallel-request locks use Redis when available, with an
in-memory fallback so the system degrades gracefully.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.subscription import Plan
from app.models.usage import UsageDaily, UsageRecord
from app.models.user import User


@dataclass
class LimitCheck:
    allowed: bool
    reason: str | None = None  # monthly_limit | daily_limit | None


class UsageService:
    def __init__(self, settings: Settings, redis=None) -> None:
        self._settings = settings
        self._redis = redis
        self._memory_rate: dict[int, list[float]] = {}
        self._memory_locks: dict[int, float] = {}

    # ------------------------------------------------------------------
    # Rate limiting (per user, per minute)
    # ------------------------------------------------------------------

    async def check_rate_limit(self, user_id: int) -> bool:
        limit = self._settings.bot_rate_limit_per_minute
        now = time.time()

        if self._redis is not None:
            key = f"clawsaas:rl:{user_id}:{int(now // 60)}"
            try:
                count = await self._redis.incr(key)
                if count == 1:
                    await self._redis.expire(key, 61)
                return count <= limit
            except Exception:  # noqa: BLE001 — fall back to memory
                pass

        bucket = self._memory_rate.setdefault(user_id, [])
        bucket[:] = [t for t in bucket if now - t < 60]
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    # ------------------------------------------------------------------
    # Parallel request lock (one in-flight AI request per user)
    # ------------------------------------------------------------------

    async def acquire_parallel_lock(self, user_id: int, ttl_seconds: int = 300) -> bool:
        key = f"clawsaas:lock:{user_id}"
        if self._redis is not None:
            try:
                acquired = await self._redis.set(key, "1", nx=True, ex=ttl_seconds)
                return bool(acquired)
            except Exception:  # noqa: BLE001
                pass
        expires = self._memory_locks.get(user_id, 0)
        if expires > time.time():
            return False
        self._memory_locks[user_id] = time.time() + ttl_seconds
        return True

    async def release_parallel_lock(self, user_id: int) -> None:
        if self._redis is not None:
            try:
                await self._redis.delete(f"clawsaas:lock:{user_id}")
                return
            except Exception:  # noqa: BLE001
                pass
        self._memory_locks.pop(user_id, None)

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    async def record(
        self,
        db: AsyncSession,
        user_id,
        status: str = "ok",
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_cents: int = 0,
        tool_calls: int = 0,
        model: str | None = None,
        latency_ms: int | None = None,
    ) -> UsageRecord:
        record = UsageRecord(
            user_id=user_id,
            status=status,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_cents=cost_cents,
            tool_calls=tool_calls,
            model=model,
            latency_ms=latency_ms,
        )
        db.add(record)

        day = datetime.now(timezone.utc).date()
        daily = (
            await db.execute(
                select(UsageDaily).where(
                    UsageDaily.user_id == user_id, UsageDaily.day == day
                )
            )
        ).scalar_one_or_none()
        if daily is None:
            daily = UsageDaily(
                user_id=user_id,
                day=day,
                requests=1,
                input_tokens=input_tokens or 0,
                output_tokens=output_tokens or 0,
                cost_cents=cost_cents,
            )
            db.add(daily)
        else:
            daily.requests += 1
            daily.input_tokens += input_tokens or 0
            daily.output_tokens += output_tokens or 0
            daily.cost_cents += cost_cents

        await db.commit()
        return record

    # ------------------------------------------------------------------
    # Counters and limits
    # ------------------------------------------------------------------

    async def month_requests(self, db: AsyncSession, user_id) -> int:
        month_start = datetime.now(timezone.utc).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        row = await db.execute(
            select(func.count(UsageRecord.id)).where(
                UsageRecord.user_id == user_id,
                UsageRecord.created_at >= month_start,
            )
        )
        return int(row.scalar() or 0)

    async def day_requests(self, db: AsyncSession, user_id) -> int:
        day = datetime.now(timezone.utc).date()
        row = await db.execute(
            select(func.coalesce(func.sum(UsageDaily.requests), 0)).where(
                UsageDaily.user_id == user_id, UsageDaily.day == day
            )
        )
        return int(row.scalar() or 0)

    async def requests_since(
        self, db: AsyncSession, user_id, since: datetime
    ) -> int:
        """Count requests recorded at or after ``since`` (used by digests)."""
        row = await db.execute(
            select(func.count(UsageRecord.id)).where(
                UsageRecord.user_id == user_id,
                UsageRecord.created_at >= since,
            )
        )
        return int(row.scalar() or 0)

    async def check_limits(self, db: AsyncSession, user: User, plan: Plan) -> LimitCheck:
        month = await self.month_requests(db, user.id)
        if month >= plan.requests_per_month:
            return LimitCheck(False, "monthly_limit")
        day = await self.day_requests(db, user.id)
        if day >= plan.daily_request_limit:
            return LimitCheck(False, "daily_limit")
        return LimitCheck(True)

    async def summary(self, db: AsyncSession, user: User, plan: Plan | None) -> dict:
        month = await self.month_requests(db, user.id)
        day = await self.day_requests(db, user.id)
        row = (
            await db.execute(
                select(
                    func.coalesce(func.sum(UsageRecord.input_tokens), 0),
                    func.coalesce(func.sum(UsageRecord.output_tokens), 0),
                    func.coalesce(func.sum(UsageRecord.cost_cents), 0),
                ).where(UsageRecord.user_id == user.id)
            )
        ).one()
        return {
            "requests_this_month": month,
            "requests_limit": plan.requests_per_month if plan else 0,
            "requests_today": day,
            "daily_limit": plan.daily_request_limit if plan else 0,
            "input_tokens": int(row[0] or 0),
            "output_tokens": int(row[1] or 0),
            "cost_cents": int(row[2] or 0),
        }