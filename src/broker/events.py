"""What travels on the broker, and how it is written down.

Two events, both of them a fact rather than an instruction to a specific process:

``notification.requested``   the customer has something to be told: the receipt
                             for a completed payment (section 2.2 step 8) or
                             "being processed" for one whose answer is not known
                             yet (section 2.7 case 2). Published by the payment
                             path once the payment is committed, and by
                             reconciliation when a re-query settles one.
``reconciliation.requested`` one re-query pass is due. Published by the
                             reconciliation worker's ticker and by
                             ``scripts/poll.py --enqueue``.

The body is JSON and nothing else. The two sides are separate processes, usually
separate images, and possibly on different machines: an event is not a Python
object handed across a wire, it is a document that has to say everything the
other side needs.

Every event carries an ``event_id`` that is derived from what the event is about,
not from when it was published, so publishing the same fact twice is visible to
the consumer instead of being two messages. For a notification that id is
:func:`message_key`, which is also the unique key of the delivery row the worker
writes: two publishes, one delivery.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from src.notifications.models import ChannelKind, Message, Template

# The exchange is a plain fanout-by-key (AMQP "direct"): one routing key per
# event type, one queue bound to each. A direct exchange with declared bindings
# keeps the wiring readable in the RabbitMQ management UI, and an event nobody
# bound a queue to is dropped instead of piling up in a queue no one reads.
EXCHANGE = "paylink.events"

NOTIFICATION_REQUESTED = "notification.requested"
RECONCILIATION_REQUESTED = "reconciliation.requested"

NOTIFICATION_QUEUE = "paylink.notifications.deliver"
RECONCILIATION_QUEUE = "paylink.reconciliation.poll"

# The queues each event type is delivered to. Declared by both sides, because
# either side may start first: the app publishes before a worker exists, and a
# worker starts before anything has been published.
ROUTING_KEYS: dict[str, str] = {
    NOTIFICATION_REQUESTED: NOTIFICATION_QUEUE,
    RECONCILIATION_REQUESTED: RECONCILIATION_QUEUE,
}


class InvalidEvent(ValueError):
    """The body is not an event this system publishes."""


@dataclass(frozen=True)
class Event:
    """One event, in the shape both sides agree on."""

    type: str
    event_id: str
    occurred_at: datetime
    payload: dict[str, Any]

    def encode(self) -> bytes:
        """The body as it goes on the wire."""
        return json.dumps(
            {
                "type": self.type,
                "event_id": self.event_id,
                "occurred_at": self.occurred_at.isoformat(),
                "payload": self.payload,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @classmethod
    def decode(cls, body: bytes) -> "Event":
        """Read a body back. Anything unrecognised is refused, not guessed at."""
        try:
            document = json.loads(body)
        except (ValueError, TypeError) as error:
            raise InvalidEvent(f"the body is not JSON: {error}") from error
        if not isinstance(document, dict):
            raise InvalidEvent("the body is not an object")
        event_type = document.get("type")
        if event_type not in ROUTING_KEYS:
            raise InvalidEvent(f"unknown event type: {event_type!r}")
        event_id = document.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise InvalidEvent("the event has no event_id")
        payload = document.get("payload")
        if not isinstance(payload, dict):
            raise InvalidEvent("the event has no payload object")
        return cls(
            type=event_type,
            event_id=event_id,
            occurred_at=_parse_time(document.get("occurred_at")),
            payload=payload,
        )


def message_key(message: Message) -> str:
    """The identity of one message: who, through which channel, about what.

    It is deliberately not random. The worker upserts its delivery row on this
    key, so a second publish of the same fact (a retried payment, a re-query
    settling the same payment twice, a broker redelivering an unacked message)
    finds the row that already exists instead of sending a second SMS.
    """
    reference = message.reference or "-"
    return (
        f"{message.template.value}:{message.channel.value}:{reference}:{message.to}"
    )


def notification_requested(message: Message) -> Event:
    """A customer needs to be told something. The event a payment publishes."""
    return Event(
        type=NOTIFICATION_REQUESTED,
        event_id=message_key(message),
        occurred_at=datetime.now(timezone.utc),
        payload={
            "message_key": message_key(message),
            "to": message.to,
            "template": message.template.value,
            "body": message.body,
            "channel": message.channel.value,
            "subject": message.subject,
            "reference": message.reference,
            "created_at": message.created_at.isoformat(),
        },
    )


def reconciliation_requested(*, limit: int = 100) -> Event:
    """One re-query pass is due, for at most ``limit`` payments.

    Random id on purpose: asking for a pass twice is asking for two passes, and
    the re-query clock lives on the payment row, so a pass that never runs
    leaves nothing lost but time.
    """
    return Event(
        type=RECONCILIATION_REQUESTED,
        event_id=f"reconciliation-{uuid4()}",
        occurred_at=datetime.now(timezone.utc),
        payload={"limit": int(limit)},
    )


def message_from_event(event: Event) -> Message:
    """The message a ``notification.requested`` event carries."""
    if event.type != NOTIFICATION_REQUESTED:
        raise InvalidEvent(f"a {event.type} event carries no notification message")
    payload = event.payload
    try:
        return Message(
            to=str(payload["to"]),
            template=Template(payload["template"]),
            body=str(payload["body"]),
            channel=ChannelKind(payload["channel"]),
            subject=payload.get("subject"),
            reference=payload.get("reference"),
            created_at=_parse_time(payload.get("created_at")),
        )
    except (KeyError, ValueError, TypeError) as error:
        raise InvalidEvent(f"the notification message is incomplete: {error}") from error


def _parse_time(value: Any) -> datetime:
    """An ISO 8601 timestamp, or now if the producer did not send one."""
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


__all__ = [
    "EXCHANGE",
    "NOTIFICATION_QUEUE",
    "NOTIFICATION_REQUESTED",
    "RECONCILIATION_QUEUE",
    "RECONCILIATION_REQUESTED",
    "ROUTING_KEYS",
    "Event",
    "InvalidEvent",
    "message_from_event",
    "message_key",
    "notification_requested",
    "reconciliation_requested",
]
