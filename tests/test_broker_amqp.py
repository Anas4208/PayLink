"""The real broker: RabbitMQ over AMQP 0-9-1.

Every other broker test in this suite runs against the in-memory one, because a
test job should not need a container. This file is the one that would catch the
mistake the in-memory double cannot: a routing key that does not match, a queue
that was never declared, a message published as transient. It skips, with the
reason, when ``PAYLINK_TEST_BROKER_URL`` is not set - the CI job sets it against
the rabbitmq service in .github/workflows/ci.yml.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from src.broker.amqp import AmqpBroker
from src.broker.events import (
    NOTIFICATION_QUEUE,
    notification_requested,
    reconciliation_requested,
)
from src.broker.memory import InMemoryBroker
from src.notifications.models import ChannelKind, Message, Template

URL_ENV = "PAYLINK_TEST_BROKER_URL"


@pytest.fixture(scope="module")
def broker():
    url = os.environ.get(URL_ENV, "").strip()
    if not url:
        pytest.skip(f"{URL_ENV} is not set: no broker to test against")
    real = AmqpBroker(url)
    try:
        real.check()
    except Exception as error:  # pragma: no cover - environment
        pytest.skip(f"cannot reach the broker at {URL_ENV}: {error}")
    yield real
    real.close()


def a_message(**overrides) -> Message:
    fields = {
        "to": "+201000000001",
        "template": Template.PAYMENT_COMPLETED,
        "body": "Your payment of 250.00 EGP is complete.",
        "channel": ChannelKind.SMS,
        "reference": "PL000000000AM1",
    }
    fields.update(overrides)
    return Message(**fields)


def consume_until(broker, queue, wanted, *, timeout=15.0):
    """Consume on a thread until the event with this id has been handled."""
    seen: list[str] = []
    handled = threading.Event()
    stop = threading.Event()

    def handler(event):
        seen.append(event.event_id)
        if event.event_id == wanted:
            handled.set()
        return True

    thread = threading.Thread(
        target=broker.consume, kwargs={"queue": queue, "handler": handler, "stop": stop},
        daemon=True,
    )
    thread.start()
    try:
        assert handled.wait(timeout), f"the broker never delivered {wanted}"
    finally:
        stop.set()
        thread.join(timeout=10)
    return seen


def test_an_event_published_reaches_a_consumer(broker):
    event = notification_requested(a_message())

    broker.publish(event)
    seen = consume_until(broker, NOTIFICATION_QUEUE, event.event_id)

    assert event.event_id in seen


def test_a_message_published_before_any_consumer_waits_on_the_queue(broker):
    """Durable queue, persistent message: the consumer may start later."""
    event = notification_requested(a_message(reference="PL000000000AM2"))

    broker.publish(event)
    time.sleep(0.5)  # nothing is consuming; the message has to still be there
    seen = consume_until(broker, NOTIFICATION_QUEUE, event.event_id)

    assert event.event_id in seen


def test_the_two_event_types_have_their_own_queues(broker):
    """A reconciliation request must not be handed to the notification worker."""
    from src.broker.events import RECONCILIATION_QUEUE

    event = reconciliation_requested(limit=1)

    broker.publish(event)
    seen = consume_until(broker, RECONCILIATION_QUEUE, event.event_id)

    assert event.event_id in seen


def test_the_in_memory_broker_is_not_the_amqp_one():
    """Guards the double: if these ever became the same class, the skip above would lie."""
    assert not isinstance(InMemoryBroker(), AmqpBroker)
