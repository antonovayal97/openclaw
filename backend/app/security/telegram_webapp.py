"""Validation of Telegram Mini App ``initData``."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl


def validate_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age_seconds: int = 86400,
    now: int | None = None,
) -> dict | None:
    if not init_data or not bot_token:
        return None

    try:
        pairs = parse_qsl(init_data, strict_parsing=True)
    except ValueError:
        return None

    parsed = dict(pairs)
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(parsed.items())
    )
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
    ).digest()
    calculated = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None

    try:
        auth_date = int(parsed.get("auth_date", ""))
    except (TypeError, ValueError):
        return None

    now_ts = int(now) if now is not None else int(time.time())
    if max_age_seconds > 0 and now_ts - auth_date > max_age_seconds:
        return None
    if auth_date > now_ts + 300:
        return None

    raw_user = parsed.get("user")
    if not raw_user:
        return None
    try:
        user = json.loads(raw_user)
    except (TypeError, ValueError):
        return None
    if not isinstance(user, dict) or "id" not in user:
        return None

    parsed["user"] = user
    return parsed
