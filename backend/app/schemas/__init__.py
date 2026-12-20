"""Pydantic schemas for API responses."""

from pydantic import BaseModel


class HealthCheck(BaseModel):
    status: str
    checks: dict


class PlanOut(BaseModel):
    code: str
    name: str
    price_cents: int
    currency: str
    requests_per_month: int
    daily_request_limit: int


class SubscriptionOut(BaseModel):
    status: str
    plan_code: str
    plan_name: str
    started_at: str
    expires_at: str
    cancelled_at: str | None = None


class UsageOut(BaseModel):
    requests_this_month: int
    requests_limit: int
    requests_today: int
    daily_limit: int
    input_tokens: int
    output_tokens: int
    cost_cents: int


class UserOut(BaseModel):
    telegram_id: int
    username: str | None = None
    language_code: str
    created_at: str
    is_blocked: bool
    subscription: SubscriptionOut | None = None