"""ORM models package. Importing this module registers all tables."""

from app.models.user import AdminUser, User
from app.models.subscription import Plan, Subscription, SubscriptionStatus
from app.models.usage import UsageDaily, UsageRecord
from app.models.payment import Payment, PaymentStatus, WebhookEvent
from app.models.chat import Chat
from app.models.message import Message
from app.models.system_setting import SystemSetting
from app.models.reminder import Reminder, ReminderStatus
from app.models.task import Task, TaskPriority, TaskStatus
from app.models.knowledge import (
    KnowledgeCategory,
    KnowledgeChunk,
    KnowledgeItem,
    KnowledgeKind,
)

__all__ = [
    "AdminUser",
    "User",
    "Plan",
    "Subscription",
    "SubscriptionStatus",
    "UsageDaily",
    "UsageRecord",
    "Payment",
    "PaymentStatus",
    "WebhookEvent",
    "Chat",
    "Message",
    "SystemSetting",
    "Reminder",
    "ReminderStatus",
    "Task",
    "TaskPriority",
    "TaskStatus",
    "KnowledgeCategory",
    "KnowledgeChunk",
    "KnowledgeItem",
    "KnowledgeKind",
]