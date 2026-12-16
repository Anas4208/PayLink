"""Notifications: what the customer is told, and through which channel.

The brief's Notifications module (section 3.1): SMS, email and push messages,
templates, and a bounded retry with backoff that marks a message undelivered when
every attempt fails (section 2.6).

Public interface: ``Notifier.notify(message)`` to send, ``wait_until_idle()`` and
``deliveries`` to see what happened, and the template functions to build a
message - ``notices_for`` for every message one payment owes, which is two on a
completion or a failure (FR-22: SMS and push). Every provider is a fake, so
nothing here needs a credential.
"""

from src.notifications.channels import Channel, LoggingChannel
from src.notifications.models import (
    ChannelKind,
    Delivery,
    DeliveryStatus,
    Message,
    NotificationError,
    Template,
)
from src.notifications.providers import (
    EmailProvider,
    FakeProvider,
    PushProvider,
    SmsProvider,
)
from src.notifications.retry import RetryPolicy
from src.notifications.service import Notifier, default_notifier
from src.notifications.templates import (
    notice_for,
    notices_for,
    payment_completed,
    payment_failed,
    payment_processing,
    payment_refused,
)

__all__ = [
    "Channel",
    "ChannelKind",
    "Delivery",
    "DeliveryStatus",
    "EmailProvider",
    "FakeProvider",
    "LoggingChannel",
    "Message",
    "NotificationError",
    "Notifier",
    "PushProvider",
    "RetryPolicy",
    "SmsProvider",
    "Template",
    "default_notifier",
    "notice_for",
    "notices_for",
    "payment_completed",
    "payment_failed",
    "payment_processing",
    "payment_refused",
]
