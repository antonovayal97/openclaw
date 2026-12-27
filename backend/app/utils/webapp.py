"""Telegram Mini App URL and keyboard helpers."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.config import Settings


def webapp_url(settings: Settings) -> str:
    domain = (settings.domain or "").strip().strip("/")
    if not domain or domain == "example.com":
        return ""
    if not domain.startswith(("http://", "https://")):
        domain = f"https://{domain}"
    return f"{domain}/app/"


def open_app_keyboard(settings: Settings) -> InlineKeyboardMarkup | None:
    url = webapp_url(settings)
    if not url:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚀 Открыть приложение",
                    web_app=WebAppInfo(url=url),
                )
            ]
        ]
    )
