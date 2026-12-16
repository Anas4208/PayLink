"""The message broker: what the app and the workers say to each other.

Notifications and reconciliation used to be one process talking to itself: the
notifier was a thread inside the API and the re-query was a script someone ran.
This package is the seam between them (brief section 3.1, "evolve Notifications
and Reconciliation through a message broker or event bus").

- ``events``   what travels, and how it is written down.
- ``base``     the two things a broker has to do: publish an event, consume a queue.
- ``amqp``     the real one, RabbitMQ over AMQP 0-9-1.
- ``memory``   the same contract with the queue in memory, for tests and for a
               local run that has no RabbitMQ.
- ``publisher`` the app's side: publish without ever making the caller wait.
"""

from src.broker.base import Broker
from src.broker.events import (
    EXCHANGE,
    NOTIFICATION_QUEUE,
    NOTIFICATION_REQUESTED,
    RECONCILIATION_QUEUE,
    RECONCILIATION_REQUESTED,
    Event,
    InvalidEvent,
    notification_requested,
    reconciliation_requested,
)
from src.broker.publisher import BrokerPublisher, default_publisher

__all__ = [
    "Broker",
    "BrokerPublisher",
    "EXCHANGE",
    "Event",
    "InvalidEvent",
    "NOTIFICATION_QUEUE",
    "NOTIFICATION_REQUESTED",
    "RECONCILIATION_QUEUE",
    "RECONCILIATION_REQUESTED",
    "default_publisher",
    "notification_requested",
    "reconciliation_requested",
]
