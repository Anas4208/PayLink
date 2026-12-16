"""A broker with its queues in memory.

Same contract as RabbitMQ and the same two guarantees that the workers depend
on: a message stays in its queue until a consumer acks it, and a consumer that
stops without acking puts the message back. That is what makes it useful in the
tests: a worker can be started, killed and replaced, and the message it never
acked is still there for the next one - the persistence the real broker provides,
without needing RabbitMQ in the test job.

What it does not do: survive the process. Nothing here is a substitute for
RabbitMQ in Compose, and ``PAYLINK_BROKER_URL=memory://`` is for a local run or
a test, never for the stack that serves customers.
"""

from __future__ import annotations

import threading
from collections import deque

from src.broker.events import Event


class InMemoryBroker:
    """Queues in this process, with manual ack and requeue-on-failure."""

    def __init__(self) -> None:
        self._queues: dict[str, deque[Event]] = {}
        self._lock = threading.Lock()
        self._arrived = threading.Condition(self._lock)

    def publish(self, event: Event) -> None:
        with self._arrived:
            self._queues.setdefault(_queue_for(event), deque()).append(event)
            self._arrived.notify_all()

    def consume(self, queue: str, handler, *, stop: threading.Event) -> None:
        while not stop.is_set():
            event = self._next(queue, stop)
            if event is None:
                continue
            try:
                acknowledged = handler(event)
            except Exception:  # noqa: BLE001 - a handler that raises has not finished
                acknowledged = False
            if not acknowledged:
                self._requeue(queue, event)
                # Not a spin: an event whose handler fails would otherwise be
                # handed to it again immediately, a thousand times a second.
                stop.wait(0.05)

    def depth(self, queue: str) -> int:
        """How many events are waiting on a queue. For tests and shutdown logs."""
        with self._lock:
            return len(self._queues.get(queue, ()))

    def take(self, queue: str) -> Event | None:
        """Pull one event off a queue without consuming it. For tests."""
        with self._lock:
            pending = self._queues.get(queue)
            return pending.popleft() if pending else None

    # --- internals ----------------------------------------------------------

    def _next(self, queue: str, stop: threading.Event) -> Event | None:
        with self._arrived:
            while not stop.is_set():
                pending = self._queues.get(queue)
                if pending:
                    return pending.popleft()
                self._arrived.wait(timeout=0.05)
        return None

    def _requeue(self, queue: str, event: Event) -> None:
        with self._arrived:
            self._queues.setdefault(queue, deque()).appendleft(event)
            self._arrived.notify_all()


def _queue_for(event: Event) -> str:
    from src.broker.events import ROUTING_KEYS

    return ROUTING_KEYS[event.type]


__all__ = ["InMemoryBroker"]
