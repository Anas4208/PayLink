"""Telling the customer what happened, without ever holding up the payment.

``notify()`` only queues. A worker thread does the sending, with the retry policy
from section 2.6, and every message ends as exactly one Delivery: SENT, or
UNDELIVERED after the last attempt. That split is the rule hard case 5 is about:
a provider that is down cannot fail, roll back or delay a payment, because the
payment path never waits for a provider at all.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable, Mapping

from src.notifications.channels import Channel, LoggingChannel
from src.notifications.models import (
    ChannelKind,
    Delivery,
    DeliveryStatus,
    Message,
    NotificationError,
)
from src.notifications.retry import RetryPolicy

logger = logging.getLogger(__name__)


class _Outstanding:
    """How many messages have been handed over but not yet recorded.

    notify() marks one outstanding before the message is queued, and the worker
    marks it done after the Delivery is appended, so wait_until_idle() cannot
    return in the gap between the two.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0
        self._idle = threading.Event()
        self._idle.set()

    def add(self) -> None:
        with self._lock:
            self._count += 1
            self._idle.clear()

    def done(self) -> None:
        with self._lock:
            self._count -= 1
            if self._count == 0:
                self._idle.set()

    def wait(self, timeout: float) -> bool:
        return self._idle.wait(timeout)


class Notifier:
    """Queues messages, sends them with retries, and keeps the record of each one."""

    def __init__(
        self,
        providers: Mapping[ChannelKind, Channel],
        *,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.providers = dict(providers)
        self.policy = policy or RetryPolicy()
        self._sleep = sleep
        self._queue: queue.Queue[Message | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self._deliveries: list[Delivery] = []
        self._outstanding = _Outstanding()

    def notify(self, message: Message) -> None:
        """Hand the message over and return. Nothing here waits for a provider."""
        self._outstanding.add()
        self._start_worker()
        self._queue.put(message)

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        """Block until everything queued so far has a Delivery. For tests and shutdown."""
        return self._outstanding.wait(timeout)

    @property
    def deliveries(self) -> list[Delivery]:
        with self._lock:
            return list(self._deliveries)

    def stop(self) -> None:
        """End the worker. Anything still queued is delivered first."""
        worker = self._worker
        if worker is None:
            return
        self._queue.put(None)
        worker.join(timeout=5)

    # --- the worker ---------------------------------------------------------

    def _start_worker(self) -> None:
        with self._lock:
            if self._worker is not None:
                return
            self._worker = threading.Thread(
                target=self._work, name="notifications", daemon=True
            )
            self._worker.start()

    def _work(self) -> None:
        while True:
            message = self._queue.get()
            if message is None:
                return
            try:
                delivery = self._deliver(message)
                with self._lock:
                    self._deliveries.append(delivery)
            finally:
                self._outstanding.done()

    def _deliver(self, message: Message) -> Delivery:
        provider = self.providers.get(message.channel)
        if provider is None:
            logger.warning(
                "no %s provider: message %s to %s is undelivered",
                message.channel.value,
                message.template.value,
                message.to,
            )
            return _undelivered(
                message, attempts=0, error=f"no provider for {message.channel.value}"
            )

        last_error: str | None = None
        for attempt in range(1, self.policy.attempts + 1):
            try:
                provider.send(message)
            except NotificationError as error:
                last_error = str(error)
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
                return _sent(message, attempts=attempt)

        logger.warning(
            "message %s to %s is undelivered after %d attempts",
            message.template.value,
            message.to,
            self.policy.attempts,
        )
        return _undelivered(
            message, attempts=self.policy.attempts, error=last_error
        )


def _sent(message: Message, *, attempts: int) -> Delivery:
    return Delivery(message=message, status=DeliveryStatus.SENT, attempts=attempts)


def _undelivered(message: Message, *, attempts: int, error: str | None) -> Delivery:
    return Delivery(
        message=message,
        status=DeliveryStatus.UNDELIVERED,
        attempts=attempts,
        last_error=error,
    )


_default: Notifier | None = None


def default_notifier() -> Notifier:
    """What the core uses when a caller does not supply one.

    Logging channels for all three kinds: no credentials, nothing leaves the
    machine, and a local run still shows what the customer would have been sent.
    """
    global _default
    if _default is None:
        _default = Notifier(
            {
                ChannelKind.SMS: LoggingChannel(),
                ChannelKind.EMAIL: LoggingChannel(),
                ChannelKind.PUSH: LoggingChannel(),
            }
        )
    return _default
