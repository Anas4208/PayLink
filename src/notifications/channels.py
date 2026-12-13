"""The channels a message can leave through.

A channel only delivers. It raises NotificationError when it cannot, and it never
decides what to say or what to do about a failure: the attempts, the backoff and
the undelivered record belong to the notifier above it (brief section 2.6).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod

from src.notifications.models import Message

logger = logging.getLogger(__name__)


class Channel(ABC):
    """One provider. Send, or raise NotificationError."""

    @abstractmethod
    def send(self, message: Message) -> None:
        """Deliver the message. Raises NotificationError when it cannot."""


class LoggingChannel(Channel):
    """No real provider is wired yet, so the log line is the delivery."""

    def send(self, message: Message) -> None:
        logger.info(
            "notification %s by %s to %s: %s",
            message.template.value,
            message.channel.value,
            message.to,
            message.body,
        )


__all__ = ["Channel", "LoggingChannel"]
