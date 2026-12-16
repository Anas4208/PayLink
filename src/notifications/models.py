"""What a notification is, and the ways it can fail.

One message is one thing said to one person over one channel. The body is
already rendered from a template before it reaches a provider, so a provider only
has to deliver it, and a Delivery is the record of how that went.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


def _now() -> datetime:
    """One clock for the whole module, so every record is stamped the same way."""
    return datetime.now(timezone.utc)


class ChannelKind(str, Enum):
    """The three channels the brief names (section 3.1): SMS, email and push."""

    SMS = "sms"
    EMAIL = "email"
    PUSH = "push"


class Template(str, Enum):
    """The messages this system sends: one value per thing a customer is told."""

    PAYMENT_PROCESSING = "payment_processing"
    PAYMENT_COMPLETED = "payment_completed"
    PAYMENT_FAILED = "payment_failed"
    # A payment refused before it was made: over a limit, too fast, or from a
    # blocked account. It is its own template because there is no payment to
    # point at and nothing was held, so the wording must not promise a refund.
    PAYMENT_REFUSED = "payment_refused"


class DeliveryStatus(str, Enum):
    # PENDING exists for the delivery record the worker writes down before it
    # tries (src/notifications/store.py): a message with attempts still to come.
    # A Delivery object, which is what happened to one message, is only ever SENT
    # or UNDELIVERED - the two outcomes the brief names in section 2.6.
    PENDING = "pending"
    SENT = "sent"
    UNDELIVERED = "undelivered"


class NotificationError(Exception):
    """The provider refused the message, or could not be reached."""


@dataclass(frozen=True)
class Message:
    """One rendered message, ready to send."""

    to: str  # a phone number, an email address or a device, depending on the channel
    template: Template
    body: str
    channel: ChannelKind = ChannelKind.SMS
    subject: str | None = None  # email only
    reference: str | None = None  # the payment it is about, when it is about one
    created_at: datetime = field(default_factory=_now)


@dataclass(frozen=True)
class Delivery:
    """What happened to one message: sent, or given up on after the last attempt."""

    message: Message
    status: DeliveryStatus
    attempts: int = 0
    last_error: str | None = None
    at: datetime = field(default_factory=_now)
