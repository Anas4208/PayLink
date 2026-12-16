"""The notification worker: the process that actually sends.

One job: take ``notification.requested`` events off the queue and turn each one
into exactly one delivery record - SENT, or UNDELIVERED after the four attempts
(brief section 2.6, the first send plus three retries, the count Anas settled on
2026-12-13).

What changed from the in-process Notifier (``src/notifications/service.py``, still
there and still what a caller can inject): the retry and the outcome live in a
row, not in a list on an object. A worker that is replaced half way through the
four attempts picks up at the attempt it reached; before, the new worker would
have started again from one, and a message that had already been given up on
would have been forgotten as sent or lost.

Delivery is at least once. The broker redelivers an event whose worker died
before acking, and the store is keyed on the message, so the second attempt sees
the record and does not send again - unless the worker died between the provider
accepting the message and the outcome being written. Nothing here can close that
window; it is the standard at-least-once trade, and the record is what makes it
visible.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping

from src.broker.base import Broker
from src.broker.events import (
    NOTIFICATION_QUEUE,
    NOTIFICATION_REQUESTED,
    InvalidEvent,
    message_from_event,
)
from src.notifications.channels import Channel, LoggingChannel
from src.notifications.models import (
    ChannelKind,
    DeliveryStatus,
    Message,
    NotificationError,
)
from src.notifications.retry import RetryPolicy
from src.notifications.store import DeliveryRejected, DeliveryStore

logger = logging.getLogger(__name__)


def default_providers() -> dict[ChannelKind, Channel]:
    """Logging channels for all three kinds: nothing leaves the machine.

    The same default the in-process notifier uses, so a local run still shows
    what the customer would have been sent without a real SMS or email account.
    """
    return {
        ChannelKind.SMS: LoggingChannel(),
        ChannelKind.EMAIL: LoggingChannel(),
        ChannelKind.PUSH: LoggingChannel(),
    }


class NotificationWorker:
    """Consumes ``notification.requested`` and delivers each message once."""

    def __init__(
        self,
        store: DeliveryStore,
        providers: Mapping[ChannelKind, Channel] | None = None,
        *,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.store = store
        self.providers = dict(providers if providers is not None else default_providers())
        self.policy = policy or RetryPolicy()
        self._sleep = sleep

    def handle(self, event) -> bool:
        """One event. True acknowledges it; False puts it back on the queue."""
        if event.type != NOTIFICATION_REQUESTED:
            logger.warning("ignoring a %s event on the notification queue", event.type)
            return True
        try:
            message = message_from_event(event)
        except InvalidEvent as error:
            logger.error("dropping an unusable notification event: %s", error)
            return True

        try:
            record = self.store.claim(message)
        except DeliveryRejected as error:
            # The four attempts below are counted on the delivery row, and this is
            # the row that cannot be written, so no attempt can ever be counted and
            # the retry policy never starts. Acknowledging is the only answer that
            # ends it: a nack puts the event back at the head of the queue, and at
            # prefetch 1 nothing behind it is delivered either. The ERROR line is
            # the record of the message that was dropped, and it names it.
            logger.error("dropping a notification the database will not store: %s", error)
            return True

        if record.status is not DeliveryStatus.PENDING:
            # A redelivery, or the same fact published twice. The answer is
            # already known, and saying it twice is worse than saying it once.
            logger.info(
                "message %s was already %s after %d attempt(s); not sending again",
                record.message_key,
                record.status.value,
                record.attempts,
            )
            return True

        return self._deliver(message, record.message_key, from_attempt=record.attempts)

    def run(self, broker: Broker, *, stop: threading.Event) -> None:
        """Consume until ``stop`` is set."""
        broker.consume(NOTIFICATION_QUEUE, self.handle, stop=stop)

    # --- the four attempts --------------------------------------------------

    def _deliver(self, message: Message, key: str, *, from_attempt: int) -> bool:
        provider = self.providers.get(message.channel)
        if provider is None:
            # Nothing can deliver this channel, so no number of attempts will.
            self.store.finish(
                key,
                status=DeliveryStatus.UNDELIVERED,
                attempts=from_attempt,
                error=f"no provider for {message.channel.value}",
            )
            logger.warning(
                "no %s provider: message %s to %s is undelivered",
                message.channel.value,
                message.template.value,
                message.to,
            )
            return True

        last_error: str | None = None
        attempt = from_attempt
        while attempt < self.policy.attempts:
            attempt += 1
            try:
                provider.send(message)
            except NotificationError as error:
                last_error = str(error)
                # Saved before the wait, so a worker that dies during the backoff
                # is not a worker that never tried.
                self.store.record_attempt(key, attempts=attempt, error=last_error)
                logger.warning(
                    "attempt %d of %d for %s to %s failed: %s",
                    attempt,
                    self.policy.attempts,
                    message.template.value,
                    message.to,
                    error,
                )
                if attempt < self.policy.attempts:
                    self._sleep(self.policy.delay_for(attempt))
            else:
                self.store.finish(key, status=DeliveryStatus.SENT, attempts=attempt)
                return True

        logger.warning(
            "message %s to %s is undelivered after %d attempts",
            message.template.value,
            message.to,
            attempt,
        )
        self.store.finish(
            key,
            status=DeliveryStatus.UNDELIVERED,
            attempts=attempt,
            error=last_error,
        )
        return True


__all__ = ["NotificationWorker", "default_providers"]
