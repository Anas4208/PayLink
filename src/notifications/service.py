"""Telling the customer what happened.

One rule shapes this module: a notification never changes a payment. The payment
is committed first, the message is sent afterwards, and a provider that is down
only means the message is recorded as failed. Retrying it three times and then
marking it undelivered is the notification retry rule in section 2.6, which hard
case 5 owns; until then a failure is logged and kept, not raised.
"""

from __future__ import annotations

import logging

from src.core.types import Payment
from src.notifications.channels import Channel, LoggingChannel
from src.notifications.models import Message, NotificationError, Template

logger = logging.getLogger(__name__)


class Notifier:
    """Sends messages through one channel and remembers what happened to them."""

    def __init__(self, channel: Channel) -> None:
        self.channel = channel
        self.attempts: list[Message] = []
        self.failures: list[Message] = []

    def notify(self, message: Message) -> bool:
        """True when the channel took it. A failure is recorded, never raised."""
        self.attempts.append(message)
        try:
            self.channel.send(message)
        except NotificationError as error:
            self.failures.append(message)
            logger.warning(
                "notification %s to %s failed: %s", message.template.value, message.to, error
            )
            return False
        return True


def payment_processing(payment: Payment, to: str) -> Message:
    """The message section 2.7 case 2 asks for: the customer is told it is being processed."""
    return Message(
        to=to,
        template=Template.PAYMENT_PROCESSING,
        body=(
            f"Your payment of {payment.amount} {payment.currency} "
            f"(reference {payment.reference}) is being processed. "
            "The biller has not answered yet; we will confirm it as soon as it does."
        ),
        reference=payment.reference,
    )


def default_notifier() -> Notifier:
    """What the core uses when a caller does not supply a notifier."""
    return Notifier(LoggingChannel())
