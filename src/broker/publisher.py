"""The app's side of the broker: publish without making the caller wait.

The rule this keeps is the one hard case 5 is about (brief section 2.7 case 5):
a provider that is down cannot fail, roll back or delay a payment. The provider
is no longer in this process, but the rule is the same for the broker that now
stands between them - so ``notify()`` only puts the event on an in-process queue
and returns, and a daemon thread does the network work.

What that costs, said plainly: an event accepted by ``notify()`` but not yet on
the broker is lost if the process dies first. Closing that gap needs the event
row written inside the payment's own transaction, which is the money core's
transaction, and this step does not touch it. The worker's side is not affected:
once the broker has the event it survives the worker restarting, which is what
this step set out to fix.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from typing import Protocol

from src.broker.base import Broker
from src.broker.events import Event, notification_requested
from src.broker.factory import BROKER_URL_ENV, build_broker
from src.notifications.models import Message
from src.notifications.service import Notifier, default_notifier

logger = logging.getLogger(__name__)

MAX_PUBLISH_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 0.2
QUEUE_SIZE = 10_000


class MessagePublisher(Protocol):
    """What the money core needs from whatever publishes for it.

    One method, no return value, no exception: hand the message over and carry
    on. Both implementations satisfy it - ``BrokerPublisher`` (the broker) and
    ``Notifier`` (the in-process notifier this step replaced) - which is why the
    core's injection point did not have to change shape.
    """

    def notify(self, message: Message) -> None:
        """Take the message. Nothing here may make the caller wait."""


class BrokerPublisher:
    """Publishes events on a background thread, so no caller ever waits."""

    def __init__(
        self,
        broker: Broker,
        *,
        max_attempts: int = MAX_PUBLISH_ATTEMPTS,
        retry_delay_seconds: float = RETRY_DELAY_SECONDS,
        queue_size: int = QUEUE_SIZE,
        sleep=time.sleep,
    ) -> None:
        self.broker = broker
        self.max_attempts = max_attempts
        self.retry_delay_seconds = retry_delay_seconds
        self._sleep = sleep
        self._queue: queue.Queue[Event | None] = queue.Queue(maxsize=queue_size)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._outstanding = _Outstanding()
        self.published = 0
        self.dropped = 0

    # --- what the money core calls ------------------------------------------

    def notify(self, message: Message) -> None:
        """Queue a customer message and return. Nothing here waits for the broker."""
        self.publish(notification_requested(message))

    def publish(self, event: Event) -> None:
        """Queue any event and return."""
        self._outstanding.add()
        self._start()
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            # The broker has been unreachable long enough to fill the queue.
            # Dropping here is the same trade as dropping after the last retry:
            # the payment must not be the thing that breaks.
            self._outstanding.done()
            self.dropped += 1
            logger.error("publish queue is full; dropped %s", event.event_id)

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        """Block until everything queued so far has been published or dropped."""
        return self._outstanding.wait(timeout)

    def close(self) -> None:
        """Publish what is queued, then end the thread."""
        thread = self._thread
        if thread is None:
            return
        self._queue.put(None)
        thread.join(timeout=5)
        close = getattr(self.broker, "close", None)
        if callable(close):
            close()

    # --- the thread ---------------------------------------------------------

    def _start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._work, name="broker-publisher", daemon=True
            )
            self._thread.start()

    def _work(self) -> None:
        while True:
            event = self._queue.get()
            if event is None:
                return
            try:
                self._publish(event)
            finally:
                self._outstanding.done()

    def _publish(self, event: Event) -> None:
        for attempt in range(1, self.max_attempts + 1):
            try:
                self.broker.publish(event)
            except Exception as error:  # noqa: BLE001 - a broker that is down is not a payment failure
                logger.warning(
                    "publish of %s attempt %d of %d failed: %s",
                    event.type,
                    attempt,
                    self.max_attempts,
                    error,
                )
                if attempt < self.max_attempts:
                    self._sleep(self.retry_delay_seconds)
            else:
                self.published += 1
                return
        self.dropped += 1
        logger.error(
            "dropped %s (%s) after %d attempts: the broker is not taking events",
            event.event_id,
            event.type,
            self.max_attempts,
        )


class _Outstanding:
    """How many events were handed over but not yet published or dropped."""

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


_default: BrokerPublisher | Notifier | None = None


def default_publisher() -> BrokerPublisher | Notifier:
    """What the payment path publishes through when a caller supplies nothing.

    With ``PAYLINK_BROKER_URL`` set (Compose always sets it) that is the broker.
    Without it - a laptop running the API directly, or the test suite - the
    message stays in-process exactly as it did before this step, and the warning
    says so, because a stack that silently kept notifications inside the API
    container would look identical to a working one.
    """
    global _default
    if _default is None:
        url = os.environ.get(BROKER_URL_ENV, "").strip()
        if url:
            _default = BrokerPublisher(build_broker(url))
            logger.info("notifications are published to %s", url)
        else:
            logger.warning(
                "%s is not set: notifications stay in-process in this API process. "
                "Compose sets it for the app and the notification worker.",
                BROKER_URL_ENV,
            )
            _default = default_notifier()
    return _default


def reset_default_publisher() -> None:
    """Forget the cached publisher. For tests, and for a process that reloads config."""
    global _default
    if isinstance(_default, BrokerPublisher):
        _default.close()
    _default = None


__all__ = [
    "BrokerPublisher",
    "MessagePublisher",
    "default_publisher",
    "reset_default_publisher",
]
