"""What a notification is, and the ways it can fail.

One message is one thing said to one person. The body is already rendered from a
template before it reaches a channel, so a channel only has to deliver it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class Template(str, Enum):
    """The messages this system sends: one value per thing a customer is told."""

    PAYMENT_PROCESSING = "payment_processing"


class NotificationError(Exception):
    """The provider refused the message, or could not be reached."""


@dataclass(frozen=True)
class Message:
    """One rendered message, ready to send."""

    to: str  # the customer's phone number
    template: Template
    body: str
    reference: str | None = None  # the payment it is about, when it is about one
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
