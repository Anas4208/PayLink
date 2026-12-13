"""Fake providers for the three channels.

No credentials and no network: every provider here keeps what it was given and
can be told to refuse. They are what the tests and a local run use, so nothing
needs a real SMS, email or push account to run the system.
"""

from __future__ import annotations

from src.notifications.channels import Channel
from src.notifications.models import ChannelKind, Message, NotificationError


class FakeProvider(Channel):
    """A provider that records everything and can refuse the next ``failures`` sends."""

    channel: ChannelKind

    def __init__(self, *, failures: int = 0) -> None:
        self.failures = failures
        self.sent: list[Message] = []
        self.refused: list[Message] = []

    def send(self, message: Message) -> None:
        if self.failures > 0:
            self.failures -= 1
            self.refused.append(message)
            raise NotificationError(f"the {self.channel.value} provider is down")
        self.sent.append(message)


class SmsProvider(FakeProvider):
    channel = ChannelKind.SMS


class EmailProvider(FakeProvider):
    channel = ChannelKind.EMAIL


class PushProvider(FakeProvider):
    channel = ChannelKind.PUSH


__all__ = ["EmailProvider", "FakeProvider", "PushProvider", "SmsProvider"]
