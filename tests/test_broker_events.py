"""What goes on the wire, and what the other side gets back.

An event is a JSON document, not a Python object, because the two sides are
separate processes: everything the consumer needs has to be in the body, and
anything unreadable has to be refused rather than half-understood.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.broker.events import (
    NOTIFICATION_QUEUE,
    NOTIFICATION_REQUESTED,
    RECONCILIATION_QUEUE,
    RECONCILIATION_REQUESTED,
    Event,
    InvalidEvent,
    message_from_event,
    message_key,
    notification_requested,
    reconciliation_requested,
)
from src.notifications.models import ChannelKind, Message, Template


def a_message(**overrides) -> Message:
    fields = {
        "to": "+201000000001",
        "template": Template.PAYMENT_COMPLETED,
        "body": "Your payment of 250.00 EGP (reference PL7F3A9C2E4B18) is complete.",
        "channel": ChannelKind.SMS,
        "reference": "PL7F3A9C2E4B18",
    }
    fields.update(overrides)
    return Message(**fields)


def test_a_notification_event_survives_the_round_trip():
    message = a_message()
    event = notification_requested(message)

    back = Event.decode(event.encode())

    assert back.type == NOTIFICATION_REQUESTED
    assert back.event_id == event.event_id
    assert message_from_event(back) == message


def test_an_email_keeps_its_subject_across_the_wire():
    message = a_message(
        channel=ChannelKind.EMAIL, to="sara@example.test", subject="Your receipt"
    )

    back = message_from_event(Event.decode(notification_requested(message).encode()))

    assert back.subject == "Your receipt"
    assert back.channel is ChannelKind.EMAIL


def test_the_event_id_is_the_message_identity_not_a_random_one():
    """Publishing the same fact twice has to be visible to the consumer."""
    first = notification_requested(a_message())
    second = notification_requested(a_message())

    assert first.event_id == second.event_id == message_key(a_message())


def test_a_different_channel_or_payment_is_a_different_message():
    sms = message_key(a_message())
    email = message_key(a_message(channel=ChannelKind.EMAIL))
    other = message_key(a_message(reference="PL000000000999"))

    assert len({sms, email, other}) == 3


def test_a_reconciliation_request_is_random_because_two_requests_are_two_passes():
    first = reconciliation_requested(limit=10)
    second = reconciliation_requested(limit=10)

    assert first.event_id != second.event_id
    assert first.type == RECONCILIATION_REQUESTED
    assert first.payload == {"limit": 10}


def test_each_event_type_has_one_queue():
    assert notification_requested(a_message()).type == NOTIFICATION_REQUESTED
    assert NOTIFICATION_QUEUE.endswith("deliver")
    assert RECONCILIATION_QUEUE.endswith("poll")


def test_an_unreadable_body_is_refused():
    with pytest.raises(InvalidEvent):
        Event.decode(b"not json at all")


def test_an_unknown_event_type_is_refused():
    with pytest.raises(InvalidEvent):
        Event.decode(b'{"type":"payment.moved","event_id":"x","payload":{}}')


def test_an_event_with_no_payload_is_refused():
    with pytest.raises(InvalidEvent):
        Event.decode(b'{"type":"notification.requested","event_id":"x"}')


def test_a_reconciliation_event_carries_no_notification_message():
    with pytest.raises(InvalidEvent):
        message_from_event(reconciliation_requested())


def test_a_body_without_a_time_still_decodes():
    """A producer that forgot the timestamp is not a message the worker can refuse."""
    event = Event.decode(
        b'{"type":"notification.requested","event_id":"x",'
        b'"payload":{"to":"+201000000001","template":"payment_completed",'
        b'"body":"done","channel":"sms"}}'
    )

    assert isinstance(event.occurred_at, datetime)
    assert event.occurred_at.tzinfo is not None
    assert message_from_event(event).to == "+201000000001"


def test_the_encoded_body_is_utf8_and_compact():
    body = notification_requested(a_message()).encode()

    assert b" " not in body.split(b'"body"')[0]  # no pretty-printing padding
    assert body.decode("utf-8")
    assert Event.decode(body).occurred_at <= datetime.now(timezone.utc)
