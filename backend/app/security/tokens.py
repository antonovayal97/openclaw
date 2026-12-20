"""Signed, expiring session tokens for admin panel authentication."""

from __future__ import annotations

import json

from itsdangerous import BadSignature, SignatureExpired, TimestampSigner


class SessionSigner:
    def __init__(self, secret_key: str, ttl_hours: int = 12) -> None:
        self._signer = TimestampSigner(secret_key)
        self._max_age_seconds = ttl_hours * 3600

    def sign(self, payload: dict) -> str:
        return self._signer.sign(json.dumps(payload, sort_keys=True)).decode()

    def unsign(self, token: str) -> dict | None:
        try:
            raw = self._signer.unsign(token, max_age=self._max_age_seconds)
            return json.loads(raw)
        except (BadSignature, SignatureExpired, ValueError):
            return None