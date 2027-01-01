"""Task CRUD, planning queries and overdue notifications support.

Tasks are always scoped to their owner: a user can only list, complete,
reprioritize or delete their own tasks. The scheduler reads active tasks
whose ``due_at`` has passed and marks them notified.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskPriority, TaskStatus
from app.models.user import User
from app.utils.task_text import normalize_priority
from app.utils.timeparse import as_utc, get_timezone

_ACTIVE_STATUSES = (TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value)
_CLOSED_STATUSES = (TaskStatus.DONE.value, TaskStatus.CANCELLED.value)
_PRIORITY_CYCLE = (
    TaskPriority.LOW.value,
    TaskPriority.MEDIUM.value,
    TaskPriority.HIGH.value,
    TaskPriority.URGENT.value,
)
_PRIORITY_RANK = case(
    (Task.priority == TaskPriority.URGENT.value, 0),
    (Task.priority == TaskPriority.HIGH.value, 1),
    (Task.priority == TaskPriority.MEDIUM.value, 2),
    (Task.priority == TaskPriority.LOW.value, 3),
    else_=4,
)


def _parse_uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _to_utc(dt: datetime) -> datetime:
    return as_utc(dt).astimezone(timezone.utc)


def _end_of_local_day(now: datetime, tz_name: str, days_offset: int = 0) -> datetime:
    tz = get_timezone(tz_name)
    local = as_utc(now).astimezone(tz)
    target = local.date() + timedelta(days=days_offset)
    end_local = datetime(
        target.year,
        target.month,
        target.day,
        23,
        59,
        59,
        999999,
        tzinfo=tz,
    )
    return end_local.astimezone(timezone.utc)


class TaskService:
    async def create(
        self,
        db: AsyncSession,
        user: User,
        title: str,
        *,
        description: str | None = None,
        goal: str | None = None,
        priority: str = "medium",
        due_at: datetime | None = None,
    ) -> Task:
        task = Task(
            user_id=user.id,
            title=(title or "").strip()[:500],
            description=(description[:4000] if description else None),
            goal=(goal.strip()[:255] if goal else None),
            priority=normalize_priority(priority),
            status=TaskStatus.TODO.value,
            due_at=_to_utc(due_at) if due_at is not None else None,
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        return task

    async def count_active(self, db: AsyncSession, user: User) -> int:
        row = await db.execute(
            select(func.count(Task.id)).where(
                Task.user_id == user.id,
                Task.status.in_(_ACTIVE_STATUSES),
            )
        )
        return int(row.scalar() or 0)

    async def list_active(
        self, db: AsyncSession, user: User, limit: int = 100
    ) -> list[Task]:
        rows = (
            await db.execute(
                select(Task)
                .where(
                    Task.user_id == user.id,
                    Task.status.in_(_ACTIVE_STATUSES),
                )
                .order_by(
                    _PRIORITY_RANK,
                    Task.due_at.is_(None),
                    Task.due_at,
                    Task.created_at,
                )
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)

    async def list_completed(
        self, db: AsyncSession, user: User, limit: int = 100
    ) -> list[Task]:
        rows = (
            await db.execute(
                select(Task)
                .where(
                    Task.user_id == user.id,
                    Task.status == TaskStatus.DONE.value,
                )
                .order_by(
                    Task.completed_at.is_(None),
                    Task.completed_at.desc(),
                    Task.created_at.desc(),
                )
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)

    async def list_today(
        self,
        db: AsyncSession,
        user: User,
        now: datetime,
        tz_name: str,
    ) -> list[Task]:
        end = _end_of_local_day(now, tz_name, 0)
        rows = (
            await db.execute(
                select(Task)
                .where(
                    Task.user_id == user.id,
                    Task.status.in_(_ACTIVE_STATUSES),
                    Task.due_at.is_not(None),
                    Task.due_at <= end,
                )
                .order_by(Task.due_at, _PRIORITY_RANK)
            )
        ).scalars().all()
        return list(rows)

    async def list_week(
        self,
        db: AsyncSession,
        user: User,
        now: datetime,
        tz_name: str,
    ) -> list[Task]:
        end = _end_of_local_day(now, tz_name, 6)
        rows = (
            await db.execute(
                select(Task)
                .where(
                    Task.user_id == user.id,
                    Task.status.in_(_ACTIVE_STATUSES),
                    Task.due_at.is_not(None),
                    Task.due_at <= end,
                )
                .order_by(Task.due_at, _PRIORITY_RANK)
            )
        ).scalars().all()
        return list(rows)

    async def goal_summary(self, db: AsyncSession, user: User) -> list[dict]:
        rows = (
            await db.execute(
                select(Task).where(
                    Task.user_id == user.id,
                    Task.goal.is_not(None),
                )
            )
        ).scalars().all()
        groups: dict[str, dict] = {}
        for task in rows:
            goal = (task.goal or "").strip()
            if not goal:
                continue
            entry = groups.setdefault(
                goal, {"goal": goal, "total": 0, "done": 0, "active": 0}
            )
            entry["total"] += 1
            if task.status == TaskStatus.DONE.value:
                entry["done"] += 1
            elif task.status in _ACTIVE_STATUSES:
                entry["active"] += 1
        return sorted(groups.values(), key=lambda e: (-e["active"], e["goal"]))

    async def _get(
        self, db: AsyncSession, user: User, task_id
    ) -> Task | None:
        tid = _parse_uuid(task_id)
        if tid is None:
            return None
        return (
            await db.execute(
                select(Task).where(
                    Task.id == tid,
                    Task.user_id == user.id,
                )
            )
        ).scalar_one_or_none()

    async def _get_active(
        self, db: AsyncSession, user: User, task_id
    ) -> Task | None:
        task = await self._get(db, user, task_id)
        if task is None or task.status not in _ACTIVE_STATUSES:
            return None
        return task

    async def update(
        self,
        db: AsyncSession,
        user: User,
        task_id,
        *,
        title: str | None = None,
        priority: str | None = None,
        due_at: datetime | None = None,
        clear_due_at: bool = False,
    ) -> Task | None:
        task = await self._get(db, user, task_id)
        if task is None:
            return None
        if title is not None:
            clean_title = title.strip()[:500]
            if clean_title:
                task.title = clean_title
        if priority is not None:
            task.priority = normalize_priority(priority, task.priority)
        if clear_due_at:
            task.due_at = None
        elif due_at is not None:
            task.due_at = _to_utc(due_at)
        await db.commit()
        await db.refresh(task)
        return task

    async def complete(
        self, db: AsyncSession, user: User, task_id
    ) -> Task | None:
        task = await self._get_active(db, user, task_id)
        if task is None:
            return None
        task.status = TaskStatus.DONE.value
        task.completed_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(task)
        return task

    async def cycle_priority(
        self, db: AsyncSession, user: User, task_id
    ) -> Task | None:
        task = await self._get_active(db, user, task_id)
        if task is None:
            return None
        current = normalize_priority(task.priority)
        try:
            index = _PRIORITY_CYCLE.index(current)
        except ValueError:
            index = 0
        task.priority = _PRIORITY_CYCLE[(index + 1) % len(_PRIORITY_CYCLE)]
        await db.commit()
        await db.refresh(task)
        return task

    async def delete(self, db: AsyncSession, user: User, task_id) -> bool:
        tid = _parse_uuid(task_id)
        if tid is None:
            return False
        result = await db.execute(
            delete(Task).where(Task.id == tid, Task.user_id == user.id)
        )
        await db.commit()
        return bool(result.rowcount)

    async def overdue(
        self, db: AsyncSession, now: datetime, limit: int = 200
    ) -> list[Task]:
        now_utc = _to_utc(now)
        rows = (
            await db.execute(
                select(Task)
                .where(
                    Task.status.in_(_ACTIVE_STATUSES),
                    Task.due_at.is_not(None),
                    Task.due_at <= now_utc,
                    Task.overdue_notified_at.is_(None),
                )
                .order_by(Task.due_at)
                .limit(limit)
            )
        ).scalars().all()
        return list(rows)

    async def mark_overdue_notified(
        self, db: AsyncSession, tasks: list[Task], now: datetime
    ) -> None:
        if not tasks:
            return
        now_utc = _to_utc(now)
        for task in tasks:
            task.overdue_notified_at = now_utc
        await db.commit()

    async def cleanup(self, db: AsyncSession, older_than_days: int = 30) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        result = await db.execute(
            delete(Task)
            .where(
                Task.status.in_(_CLOSED_STATUSES),
                Task.created_at < cutoff,
            )
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return result.rowcount or 0
