"""The two things a broker has to do, and the one rule a consumer follows.

``publish`` puts an event on the exchange. ``consume`` hands every event on one
queue to a handler until it is told to stop.

The rule is the handler's return value: True acknowledges the event and it is
gone; False (or an exception) puts it back on the queue for the next consumer.
That is what makes a worker restart harmless, and it is why the handler must
return True only when the work it was given is really finished - a delivery
recorded, a pass completed.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Protocol

from src.broker.events import Event

# True: ack, the event is done. False: nack, put it back for the next consumer.
Handler = Callable[[Event], bool]


class Broker(Protocol):
    """What the app and the workers need from a message broker."""

    def publish(self, event: Event) -> None:
        """Put one event on the exchange. Raises when the broker cannot take it."""

    def consume(self, queue: str, handler: Handler, *, stop: threading.Event) -> None:
        """Hand every event on ``queue`` to ``handler`` until ``stop`` is set.

        Blocks. Returns once ``stop`` is set, after the event in hand has been
        acked or requeued, so a shutdown never leaves a half-finished delivery.
        """


__all__ = ["Broker", "Handler"]
