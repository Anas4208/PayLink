"""Which broker this process talks to.

One variable, ``PAYLINK_BROKER_URL``, read in one place, so the app and the
workers cannot disagree about where the queue is. Compose sets it on every
service; ``memory://`` is the in-process one, for a local run or a test that has
no RabbitMQ.
"""

from __future__ import annotations

import os

from src.broker.base import Broker

BROKER_URL_ENV = "PAYLINK_BROKER_URL"
MEMORY_URL = "memory://"


class BrokerNotConfigured(RuntimeError):
    """PAYLINK_BROKER_URL is not set, and this component cannot work without it."""


def broker_url() -> str:
    url = os.environ.get(BROKER_URL_ENV, "").strip()
    if not url:
        raise BrokerNotConfigured(
            f"{BROKER_URL_ENV} is not set. Compose sets it for the app and both "
            "workers; outside Compose export it, for example: "
            "export PAYLINK_BROKER_URL=amqp://paylink:paylink@localhost:5672/"
        )
    return url


def build_broker(url: str | None = None) -> Broker:
    """The broker for ``url``, or for ``PAYLINK_BROKER_URL`` when none is given."""
    from src.broker.amqp import AmqpBroker
    from src.broker.memory import InMemoryBroker

    chosen = (url or broker_url()).strip()
    if chosen == MEMORY_URL:
        return InMemoryBroker()
    return AmqpBroker(chosen)


__all__ = ["BROKER_URL_ENV", "MEMORY_URL", "BrokerNotConfigured", "broker_url", "build_broker"]
