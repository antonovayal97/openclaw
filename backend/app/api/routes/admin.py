"""Admin panel API.

Authentication: argon2-verified credentials -> signed, expiring session
cookie (HttpOnly, SameSite=Strict, Secure in production). Mutating
endpoints require the double-submit CSRF token (X-CSRF-Token header must
match the CSRF cookie). Login is rate-limited per IP.
"""

from __future__ import annotations

import secrets
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dependencies import get_db, get_openclaw_service
from app.models import (
    AdminUser,
    Payment,
    Plan,
    Reminder,
    Subscription,
    Task,
    SubscriptionStatus,
    SystemSetting,
    UsageRecord,
    User,
)
from app.security import SessionSigner, hash_password, verify_password
from app.security.csrf import csrf_tokens_match, generate_csrf_token

router = APIRouter(prefix="/api/admin", tags=["admin"])

ADMIN_COOKIE = "clawsaas_admin_session"
CSRF_COOKIE = "clawsaas_admin_csrf"

MAX_LOGIN_ATTEMPTS = 10
LOGIN_WINDOW_SECONDS = 300
_login_attempts: dict[str, list[float]] = {}


# ----------------------------------------------------------------------
# Request/response models
# ----------------------------------------------------------------------


class LoginRequest(BaseModel):
    username: str
    password: str


class SettingsUpdate(BaseModel):
    ai_model: str | None = Field(default=None, max_length=128)
    system_instructions: str | None = Field(default=None, max_length=8000)
    support_email: str | None = Field(default=None, max_length=254)
    service_name: str | None = Field(default=None, max_length=128)
    digest_enabled: bool | None = None
    subscription_reminder_days: int | None = Field(default=None, ge=0, le=30)


class PlanUpdate(BaseModel):
    price_cents: int | None = Field(default=None, ge=0)
    requests_per_month: int | None = Field(default=None, ge=0)
    daily_request_limit: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


# ----------------------------------------------------------------------
# Auth helpers
# ----------------------------------------------------------------------


def _client_ip(request: Request) -> str:
    """Resolve the real client IP behind the loopback nginx proxy.

    The backend listens on 127.0.0.1 only, so request.client.host is always
    the proxy (127.0.0.1) and would collapse every admin into one rate-limit
    bucket. nginx overwrites X-Real-IP with $remote_addr and appends to
    X-Forwarded-For, so those headers are trustworthy here.
    """
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


def _signer() -> SessionSigner:
    settings = get_settings()
    return SessionSigner(
        settings.secret_key, ttl_hours=settings.admin_session_ttl_hours
    )


async def _authenticate(request: Request, db: AsyncSession) -> AdminUser | None:
    token = request.cookies.get(ADMIN_COOKIE)
    if not token:
        return None
    payload = _signer().unsign(token)
    if not payload or "admin_id" not in payload:
        return None
    try:
        admin_id = uuid.UUID(payload["admin_id"])
    except (ValueError, KeyError):
        return None
    admin = (
        await db.execute(select(AdminUser).where(AdminUser.id == admin_id))
    ).scalar_one_or_none()
    if admin is None or not admin.is_active:
        return None
    return admin


async def require_admin(
    request: Request, db: AsyncSession = Depends(get_db)
) -> AdminUser:
    admin = await _authenticate(request, db)
    if admin is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return admin


async def require_csrf(
    request: Request, admin: AdminUser = Depends(require_admin)
) -> AdminUser:
    if not csrf_tokens_match(
        request.cookies.get(CSRF_COOKIE), request.headers.get("X-CSRF-Token")
    ):
        raise HTTPException(status_code=403, detail="CSRF validation failed")
    return admin


# ----------------------------------------------------------------------
# Auth endpoints
# ----------------------------------------------------------------------


@router.post("/login")
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    settings = get_settings()
    if not settings.secret_key:
        raise HTTPException(status_code=500, detail="SECRET_KEY is not configured")

    ip = _client_ip(request)
    now = time.time()
    # Bound the in-memory map: drop buckets whose last attempt is outside the
    # window when it grows large (many distinct IPs).
    if len(_login_attempts) > 1000:
        for key in list(_login_attempts):
            bucket = _login_attempts[key]
            if not bucket or now - bucket[-1] > LOGIN_WINDOW_SECONDS:
                _login_attempts.pop(key, None)
    attempts = _login_attempts.setdefault(ip, [])
    attempts[:] = [t for t in attempts if now - t < LOGIN_WINDOW_SECONDS]
    if len(attempts) >= MAX_LOGIN_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Too many login attempts")
    attempts.append(now)

    admin = (
        await db.execute(
            select(AdminUser).where(AdminUser.username == body.username)
        )
    ).scalar_one_or_none()
    if admin is None or not verify_password(admin.password_hash, body.password):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not admin.is_active:
        raise HTTPException(status_code=403, detail="Account disabled")

    admin.last_login_at = datetime.now(timezone.utc)
    await db.commit()

    csrf_token = generate_csrf_token()
    session_token = _signer().sign(
        {"admin_id": str(admin.id), "role": admin.role, "csrf": csrf_token}
    )
    max_age = settings.admin_session_ttl_hours * 3600
    response.set_cookie(
        ADMIN_COOKIE,
        session_token,
        max_age=max_age,
        httponly=True,
        samesite="strict",
        secure=settings.is_production,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf_token,
        max_age=max_age,
        httponly=False,
        samesite="strict",
        secure=settings.is_production,
        path="/",
    )
    return {
        "status": "ok",
        "username": admin.username,
        "role": admin.role,
        "csrf_token": csrf_token,
    }


@router.post("/logout")
async def logout(
    response: Response, admin: AdminUser = Depends(require_csrf)
):
    response.delete_cookie(ADMIN_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return {"status": "ok"}


@router.get("/me")
async def me(request: Request, admin: AdminUser = Depends(require_admin)):
    return {
        "username": admin.username,
        "role": admin.role,
        "csrf_token": request.cookies.get(CSRF_COOKIE),
    }


# ----------------------------------------------------------------------
# Dashboard
# ----------------------------------------------------------------------


@router.get("/dashboard")
async def dashboard(admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    total_users = (
        await db.execute(select(func.count(User.id)))
    ).scalar() or 0

    active_subs_stmt = select(func.count(Subscription.id)).where(
        Subscription.status == SubscriptionStatus.ACTIVE.value,
        Subscription.expires_at > now,
    )
    active_subscriptions = (await db.execute(active_subs_stmt)).scalar() or 0

    mrr_row = (
        await db.execute(
            select(func.coalesce(func.sum(Plan.price_cents), 0))
            .join(Subscription, Subscription.plan_id == Plan.id)
            .where(
                Subscription.status == SubscriptionStatus.ACTIVE.value,
                Subscription.expires_at > now,
            )
        )
    ).scalar() or 0

    revenue_total = (
        await db.execute(
            select(func.coalesce(func.sum(Payment.amount_cents), 0)).where(
                Payment.status == "succeeded"
            )
        )
    ).scalar() or 0

    revenue_month = (
        await db.execute(
            select(func.coalesce(func.sum(Payment.amount_cents), 0)).where(
                Payment.status == "succeeded",
                Payment.created_at >= month_start,
            )
        )
    ).scalar() or 0

    requests_month = (
        await db.execute(
            select(func.count(UsageRecord.id)).where(
                UsageRecord.created_at >= month_start
            )
        )
    ).scalar() or 0

    ai_cost_month = (
        await db.execute(
            select(func.coalesce(func.sum(UsageRecord.cost_cents), 0)).where(
                UsageRecord.created_at >= month_start
            )
        )
    ).scalar() or 0

    return {
        "total_users": int(total_users),
        "active_subscriptions": int(active_subscriptions),
        "mrr_cents": int(mrr_row),
        "revenue_total_cents": int(revenue_total),
        "revenue_month_cents": int(revenue_month),
        "requests_month": int(requests_month),
        "ai_cost_month_cents": int(ai_cost_month),
        "margin_month_cents": int(revenue_month) - int(ai_cost_month),
    }


# ----------------------------------------------------------------------
# Users
# ----------------------------------------------------------------------


@router.get("/users")
async def list_users(
    q: str = "",
    page: int = 1,
    page_size: int = 50,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    page = max(1, page)
    page_size = min(max(1, page_size), 200)

    stmt = select(User)
    if q:
        if q.isdigit():
            stmt = stmt.where(User.telegram_id == int(q))
        else:
            stmt = stmt.where(User.username.ilike(f"%{q}%"))

    total = (
        await db.execute(select(func.count()).select_from(stmt.subquery()))
    ).scalar() or 0

    rows = (
        await db.execute(
            stmt.order_by(User.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()

    user_ids = [u.id for u in rows]
    now = datetime.now(timezone.utc)
    subs_by_user: dict = {}
    if user_ids:
        sub_rows = (
            await db.execute(
                select(Subscription, Plan.code, Plan.name)
                .join(Plan, Subscription.plan_id == Plan.id)
                .where(Subscription.user_id.in_(user_ids))
                .order_by(Subscription.expires_at.desc())
            )
        ).all()
        for sub, code, name in sub_rows:
            if sub.user_id not in subs_by_user:
                subs_by_user[sub.user_id] = (sub, code, name)

    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    usage_by_user: dict = {}
    if user_ids:
        usage_rows = (
            await db.execute(
                select(UsageRecord.user_id, func.count(UsageRecord.id))
                .where(UsageRecord.created_at >= month_start)
                .where(UsageRecord.user_id.in_(user_ids))
                .group_by(UsageRecord.user_id)
            )
        ).all()
        usage_by_user = {uid: int(cnt) for uid, cnt in usage_rows}

    users = []
    for user in rows:
        sub_info = subs_by_user.get(user.id)
        subscription = None
        if sub_info is not None:
            sub, code, name = sub_info
            subscription = {
                "status": sub.status,
                "plan_code": code,
                "plan_name": name,
                "expires_at": sub.expires_at.isoformat(),
                "effectively_active": sub.status == SubscriptionStatus.ACTIVE.value
                and sub.expires_at > now,
            }
        users.append(
            {
                "id": str(user.id),
                "telegram_id": user.telegram_id,
                "username": user.username,
                "created_at": user.created_at.isoformat(),
                "is_blocked": user.is_blocked,
                "requests_this_month": usage_by_user.get(user.id, 0),
                "subscription": subscription,
            }
        )

    return {"users": users, "total": int(total), "page": page, "page_size": page_size}


@router.post("/users/{user_id}/block")
async def block_user(
    user_id: str, admin: AdminUser = Depends(require_csrf), db: AsyncSession = Depends(get_db)
):
    return await _set_user_blocked(db, user_id, True)


@router.post("/users/{user_id}/unblock")
async def unblock_user(
    user_id: str, admin: AdminUser = Depends(require_csrf), db: AsyncSession = Depends(get_db)
):
    return await _set_user_blocked(db, user_id, False)


async def _set_user_blocked(db: AsyncSession, user_id: str, blocked: bool):
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="User not found")
    user = (await db.execute(select(User).where(User.id == uid))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    user.is_blocked = blocked
    await db.commit()
    return {"status": "ok", "user_id": user_id, "is_blocked": blocked}


# ----------------------------------------------------------------------
# Subscriptions and payments
# ----------------------------------------------------------------------


@router.get("/subscriptions")
async def list_subscriptions(
    status: str = "active",
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    stmt = (
        select(Subscription, Plan.code, Plan.name, User.telegram_id)
        .join(Plan, Subscription.plan_id == Plan.id)
        .join(User, Subscription.user_id == User.id)
    )
    if status == "active":
        stmt = stmt.where(
            Subscription.status == SubscriptionStatus.ACTIVE.value,
            Subscription.expires_at > now,
        )
    elif status == "expired":
        stmt = stmt.where(
            (Subscription.status == SubscriptionStatus.ACTIVE.value)
            & (Subscription.expires_at <= now)
        )
    elif status == "cancelled":
        stmt = stmt.where(Subscription.status == SubscriptionStatus.CANCELLED.value)

    rows = (
        await db.execute(stmt.order_by(Subscription.expires_at.desc()).limit(500))
    ).all()

    return {
        "subscriptions": [
            {
                "id": str(sub.id),
                "telegram_id": telegram_id,
                "plan_code": code,
                "plan_name": name,
                "status": sub.status,
                "provider": sub.provider,
                "started_at": sub.started_at.isoformat(),
                "expires_at": sub.expires_at.isoformat(),
                "cancelled_at": sub.cancelled_at.isoformat() if sub.cancelled_at else None,
            }
            for sub, code, name, telegram_id in rows
        ]
    }


@router.get("/payments")
async def list_payments(
    user_id: str = "",
    limit: int = 100,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Payment).order_by(Payment.created_at.desc()).limit(
        max(1, min(limit, 500))
    )
    if user_id:
        try:
            stmt = stmt.where(Payment.user_id == uuid.UUID(user_id))
        except ValueError:
            raise HTTPException(status_code=404, detail="User not found")
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "payments": [
            {
                "id": str(p.id),
                "user_id": str(p.user_id),
                "provider": p.provider,
                "plan_code": p.plan_code,
                "external_id": p.external_id,
                "amount_cents": p.amount_cents,
                "currency": p.currency,
                "status": p.status,
                "created_at": p.created_at.isoformat(),
            }
            for p in rows
        ]
    }


@router.get("/reminders")
async def list_reminders(
    status: str = "",
    limit: int = 200,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Reminder).order_by(Reminder.due_at.desc()).limit(
        max(1, min(limit, 500))
    )
    if status:
        stmt = stmt.where(Reminder.status == status)
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "reminders": [
            {
                "id": str(r.id),
                "telegram_id": r.user.telegram_id if r.user else None,
                "text": r.text,
                "due_at": r.due_at.isoformat() if r.due_at else None,
                "status": r.status,
                "recurrence": r.recurrence,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "sent_at": r.sent_at.isoformat() if r.sent_at else None,
            }
            for r in rows
        ]
    }


@router.get("/tasks")
async def list_tasks(
    status: str = "",
    limit: int = 200,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Task).order_by(Task.created_at.desc()).limit(
        max(1, min(limit, 500))
    )
    if status:
        stmt = stmt.where(Task.status == status)
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "tasks": [
            {
                "id": str(t.id),
                "telegram_id": t.user.telegram_id if t.user else None,
                "title": t.title,
                "goal": t.goal,
                "priority": t.priority,
                "status": t.status,
                "due_at": t.due_at.isoformat() if t.due_at else None,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "completed_at": (
                    t.completed_at.isoformat() if t.completed_at else None
                ),
            }
            for t in rows
        ]
    }


# ----------------------------------------------------------------------
# System
# ----------------------------------------------------------------------


@router.get("/system")
async def system_status(
    request: Request, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    openclaw = await get_openclaw_service(request).health_check()

    postgres = {"ok": False, "detail": "error"}
    try:
        version = (await db.execute(select(func.current_date()))).scalar()
        postgres = {"ok": True, "detail": str(version)}
    except Exception as exc:  # noqa: BLE001
        postgres = {"ok": False, "detail": exc.__class__.__name__}

    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None:
        redis_status = {"ok": False, "detail": "not configured"}
    else:
        try:
            await redis_client.ping()
            redis_status = {"ok": True, "detail": "pong"}
        except Exception as exc:  # noqa: BLE001
            redis_status = {"ok": False, "detail": exc.__class__.__name__}

    started_at = getattr(request.app.state, "started_at", None)
    uptime = (
        int((datetime.now(timezone.utc) - started_at).total_seconds())
        if started_at
        else None
    )

    return {
        "openclaw": openclaw,
        "postgres": postgres,
        "redis": redis_status,
        "backend": {"ok": True, "uptime_seconds": uptime, "version": "1.0.0"},
    }


@router.get("/errors")
async def recent_errors(
    limit: int = 20,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(UsageRecord, User.telegram_id)
            .join(User, UsageRecord.user_id == User.id)
            .where(UsageRecord.status == "error")
            .order_by(UsageRecord.created_at.desc())
            .limit(max(1, min(limit, 200)))
        )
    ).all()
    return {
        "errors": [
            {
                "telegram_id": telegram_id,
                "created_at": rec.created_at.isoformat(),
                "model": rec.model,
                "latency_ms": rec.latency_ms,
            }
            for rec, telegram_id in rows
        ]
    }


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------


@router.get("/settings")
async def get_all_settings(
    admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    plans = (
        await db.execute(select(Plan).order_by(Plan.price_cents))
    ).scalars().all()
    settings_rows = (
        await db.execute(select(SystemSetting))
    ).scalars().all()
    return {
        "plans": [
            {
                "id": str(p.id),
                "code": p.code,
                "name": p.name,
                "price_cents": p.price_cents,
                "currency": p.currency,
                "requests_per_month": p.requests_per_month,
                "daily_request_limit": p.daily_request_limit,
                "is_active": p.is_active,
            }
            for p in plans
        ],
        "settings": {row.key: row.value for row in settings_rows},
    }


@router.post("/settings")
async def update_settings(
    body: SettingsUpdate, admin: AdminUser = Depends(require_csrf), db: AsyncSession = Depends(get_db)
):
    updates = body.model_dump(exclude_none=True)
    for key, value in updates.items():
        await _upsert_setting(db, key, str(value))
    return {"status": "ok", "updated": list(updates.keys())}


@router.post("/plans/{plan_id}")
async def update_plan(
    plan_id: str,
    body: PlanUpdate,
    admin: AdminUser = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
):
    try:
        pid = uuid.UUID(plan_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Plan not found")
    plan = (await db.execute(select(Plan).where(Plan.id == pid))).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found")

    for field, value in body.model_dump(exclude_none=True).items():
        setattr(plan, field, value)
    await db.commit()
    return {"status": "ok", "plan_id": plan_id}


async def _upsert_setting(db: AsyncSession, key: str, value: str) -> None:
    row = (
        await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    ).scalar_one_or_none()
    if row is None:
        db.add(SystemSetting(key=key, value=value))
    else:
        row.value = value
    await db.commit()