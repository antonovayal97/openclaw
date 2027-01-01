"""Pydantic schemas for the Telegram Mini App API."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    text: str = ""
    chat_id: str | None = None
    images: list[str] = Field(default_factory=list)
    audio_base64: str | None = None
    audio_mime: str | None = None
    document_base64: str | None = None
    document_name: str | None = None
    document_mime: str | None = None


class ChatCreateRequest(BaseModel):
    title: str | None = None


class ChatUpdateRequest(BaseModel):
    title: str


class TaskCreateRequest(BaseModel):
    title: str
    priority: str = "medium"
    due_at_local: str | None = None
    goal: str | None = None
    description: str | None = None


class TaskUpdateRequest(BaseModel):
    title: str | None = None
    priority: str | None = None
    due_at_local: str | None = None


class ReminderCreateRequest(BaseModel):
    text: str
    due_at_local: str
    recurrence: str | None = None


class CheckoutRequest(BaseModel):
    plan_code: str


class SettingsUpdateRequest(BaseModel):
    language_code: str | None = None
    timezone: str | None = None
    digest_enabled: bool | None = None
    digest_frequency: str | None = None
    digest_hour: int | None = None
    personal_instructions: str | None = None


class VideoRequest(BaseModel):
    prompt: str
    chat_id: str | None = None
    image: str | None = None
    duration: int | None = None


class KnowledgeCategoryRequest(BaseModel):
    name: str


class KnowledgeNoteRequest(BaseModel):
    title: str = ""
    content: str
    category_id: str | None = None


class KnowledgeDocumentRequest(BaseModel):
    filename: str
    mime_type: str = "application/octet-stream"
    data_base64: str
    category_id: str | None = None
    title: str | None = None


class KnowledgeUpdateRequest(BaseModel):
    title: str | None = None
    content: str | None = None
    category_id: str | None = None


class KnowledgeAskRequest(BaseModel):
    question: str
    category_id: str | None = None
