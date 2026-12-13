"""The channels a message can leave through.

A channel only delivers. It raises NotificationError when it cannot, and it never
decides what to say or what to do about a failure: retrying and marking a message
undelivered belong to the notifier above it (brief section 2.6, notification
retry).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod

from src.notifications.models import Message, NotificationError

logger = logging.getLogger(__name__)


class Channel(ABC):
    """One provider. Send, or raise NotificationError."""

    @abstractmethod
    def send(self, message: Message) -> None:
        """Deliver the message. Raises NotificationError when it cannot."""


class RecordingChannel(Channel):
    """Keeps what it was asked to send, and nothing else. The tests use this."""

    def __init__(self) -> None:
        self.sent: list[Message] = []

    def send(self, message: Message) -> None:
        self.sent.append(message)


class LoggingChannel(Channel):
    """No provider is wired yet, so the log line is the delivery."""

    def send(self, message: Message) -> None:
        logger.info(
            "notification %s to %s: %s", message.template.value, message.to, message.body
        )


__all__ = ["Channel", "LoggingChannel", "NotificationError", "RecordingChannel"]
