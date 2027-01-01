"""Telegram Mini App URL helper."""

from __future__ import annotations

from app.config import Settings


def webapp_url(settings: Settings) -> str:
    domain = (settings.domain or "").strip().strip("/")
    if not domain or domain == "example.com":
        return ""
    if not domain.startswith(("http://", "https://")):
        domain = f"https://{domain}"
    return f"{domain}/app/"
