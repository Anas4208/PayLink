"""The notification worker: an event in, one delivery out, and what a restart keeps.

Four things this file has to prove, because they are what the broker step was
for:

- a published event results in a delivery;
- a failed send is retried the same number of times as before (four attempts,
  brief section 2.6) and ends UNDELIVERED;
- a message waits for a worker, so a worker that is not running yet loses nothing;
- the attempt count is a record, not a variable, so a replaced worker carries on
  instead of starting the four attempts again.

The broker here is the in-memory one (``src/broker/memory.py``): same contract,
same manual ack and requeue. The AMQP round trip is ``test_broker_amqp.py``.
"""

from __future__ import annotations

import threading
import time

from src.broker.events import (
    NOTIFICATION_QUEUE,
    notification_requested,
    reconciliation_requested,
)
from src.broker.memory import InMemoryBroker
from src.notifications.models import (
    ChannelKind,
    DeliveryStatus,
    Message,
    NotificationError,
    Template,
)
from src.notifications.retry import RetryPolicy
from src.notifications.store import DeliveryRejected, InMemoryDeliveryStore
from src.notifications.worker import NotificationWorker


def a_message(channel: ChannelKind = ChannelKind.SMS, **overrides) -> Message:
    fields = {
        "to": "+201000000001",
        "template": Template.PAYMENT_COMPLETED,
        "body": "Your payment of 250.00 EGP is complete.",
        "channel": channel,
        "reference": "PL7F3A9C2E4B18",
    }
    fields.update(overrides)
    return Message(**fields)


class RecordingProvider:
    """A provider that records what it was given and can refuse a number of sends."""

    def __init__(self, *, failures: int = 0) -> None:
        self.failures = failures
        self.sent: list[Message] = []
        self.attempts = 0

    def send(self, message: Message) -> None:
        self.attempts += 1
        if self.failures > 0:
            self.failures -= 1
            raise NotificationError("the provider is down")
        self.sent.append(message)


def a_worker(store, providers, *, sleeps=None) -> NotificationWorker:
    """The real policy and the real attempt count, with the backoff recorded."""
    recorded = sleeps if sleeps is not None else []
    return NotificationWorker(
        store,
        providers,
        policy=RetryPolicy(base_delay_seconds=0.5, factor=2.0),
        sleep=recorded.append,
    )


def run_until(broker, worker, done, *, timeout: float = 5.0) -> None:
    """Run the worker on a thread until ``done()`` says the work has landed."""
    stop = threading.Event()
    thread = threading.Thread(
        target=worker.run, kwargs={"broker": broker, "stop": stop}, daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + timeout
        while not done():
            assert time.monotonic() < deadline, "the worker never finished the event"
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(timeout=5)


# --- (a) a published event becomes a delivery -------------------------------


def test_a_published_event_results_in_a_delivery():
    broker = InMemoryBroker()
    store = InMemoryDeliveryStore()
    sms = RecordingProvider()
    worker = a_worker(store, {ChannelKind.SMS: sms})

    broker.publish(notification_requested(a_message()))
    run_until(broker, worker, lambda: store.get(key_of(a_message())) is not None and
              store.get(key_of(a_message())).status is DeliveryStatus.SENT)

    record = store.get(key_of(a_message()))
    assert record.status is DeliveryStatus.SENT
    assert record.attempts == 1
    assert [message.to for message in sms.sent] == ["+201000000001"]
    assert broker.depth(NOTIFICATION_QUEUE) == 0  # acked, not left on the queue


def key_of(message: Message) -> str:
    """The delivery row this message lands in."""
    from src.broker.events import message_key

    return message_key(message)


def test_the_delivery_is_written_down_before_it_is_sent():
    """PENDING is a row: a worker that dies mid-send leaves the attempt visible."""
    store = InMemoryDeliveryStore()
    sms = RecordingProvider(failures=99)
    worker = a_worker(store, {ChannelKind.SMS: sms})

    worker.handle(notification_requested(a_message()))

    record = store.get(key_of(a_message()))
    assert record.status is DeliveryStatus.UNDELIVERED
    assert record.attempts == 4
    assert "down" in (record.last_error or "")


# --- (b) the same four attempts, then UNDELIVERED --------------------------


def test_a_failed_send_is_retried_four_times_and_ends_undelivered():
    sleeps: list[float] = []
    store = InMemoryDeliveryStore()
    sms = RecordingProvider(failures=99)
    worker = a_worker(store, {ChannelKind.SMS: sms}, sleeps=sleeps)

    worker.handle(notification_requested(a_message()))

    record = store.get(key_of(a_message()))
    assert record.status is DeliveryStatus.UNDELIVERED
    assert record.attempts == 4  # the first send plus three retries
    assert sms.attempts == 4
    assert sms.sent == []
    assert sleeps == [0.5, 1.0, 2.0]  # no wait after the last attempt


def test_a_provider_that_recovers_gets_the_message_out():
    sleeps: list[float] = []
    store = InMemoryDeliveryStore()
    sms = RecordingProvider(failures=1)
    worker = a_worker(store, {ChannelKind.SMS: sms}, sleeps=sleeps)

    worker.handle(notification_requested(a_message()))

    record = store.get(key_of(a_message()))
    assert record.status is DeliveryStatus.SENT
    assert record.attempts == 2
    assert len(sms.sent) == 1
    assert sleeps == [0.5]


def test_a_channel_with_no_provider_is_undelivered_without_retrying():
    store = InMemoryDeliveryStore()
    worker = a_worker(store, {ChannelKind.SMS: RecordingProvider()})

    worker.handle(notification_requested(a_message(ChannelKind.PUSH)))

    record = store.get(key_of(a_message(ChannelKind.PUSH)))
    assert record.status is DeliveryStatus.UNDELIVERED
    assert record.attempts == 0
    assert "push" in (record.last_error or "")


def test_the_same_message_twice_is_one_delivery():
    """A broker redelivery, or the same fact published twice, must not send twice."""
    store = InMemoryDeliveryStore()
    sms = RecordingProvider()
    worker = a_worker(store, {ChannelKind.SMS: sms})

    worker.handle(notification_requested(a_message()))
    worker.handle(notification_requested(a_message()))

    assert len(sms.sent) == 1
    assert store.get(key_of(a_message())).status is DeliveryStatus.SENT


# --- (d) a restart loses nothing -------------------------------------------


def test_a_message_waits_for_a_worker_that_is_not_running_yet():
    """The message is the broker's, not the process's: publish first, consume later."""
    broker = InMemoryBroker()
    store = InMemoryDeliveryStore()

    broker.publish(notification_requested(a_message()))
    assert broker.depth(NOTIFICATION_QUEUE) == 1  # nothing has consumed it

    sms = RecordingProvider()
    worker = a_worker(store, {ChannelKind.SMS: sms})
    run_until(
        broker,
        worker,
        lambda: store.get(key_of(a_message())) is not None
        and store.get(key_of(a_message())).status is DeliveryStatus.SENT,
    )

    assert len(sms.sent) == 1


def test_a_worker_that_dies_before_acking_leaves_the_message_for_the_next_one():
    """No ack, no loss: the broker puts it back, exactly as RabbitMQ does."""
    broker = InMemoryBroker()
    store = InMemoryDeliveryStore()

    class Dying(NotificationWorker):
        def handle(self, event):
            raise RuntimeError("the worker was killed mid-delivery")

    dying = Dying(store, {ChannelKind.SMS: RecordingProvider()})
    broker.publish(notification_requested(a_message()))
    # One consume pass over a queue that never empties: the handler raises, the
    # broker requeues, and we stop as soon as we know it did not ack.
    stop = threading.Event()
    thread = threading.Thread(
        target=dying.run, kwargs={"broker": broker, "stop": stop}, daemon=True
    )
    thread.start()
    time.sleep(0.1)
    stop.set()
    thread.join(timeout=5)

    assert broker.depth(NOTIFICATION_QUEUE) == 1, "the event was lost with the worker"

    sms = RecordingProvider()
    worker = a_worker(store, {ChannelKind.SMS: sms})
    run_until(
        broker,
        worker,
        lambda: store.get(key_of(a_message())) is not None
        and store.get(key_of(a_message())).status is DeliveryStatus.SENT,
    )
    assert len(sms.sent) == 1


def test_the_attempt_count_survives_a_worker_restart():
    """A worker replaced after two failed attempts makes two more, not four."""
    store = InMemoryDeliveryStore()
    message = a_message()
    # What the first worker left behind: two attempts made, neither of them good.
    store.claim(message)
    store.record_attempt(key_of(a_message()), attempts=2, error="the provider is down")

    sleeps: list[float] = []
    sms = RecordingProvider(failures=99)
    worker = a_worker(store, {ChannelKind.SMS: sms}, sleeps=sleeps)
    worker.handle(notification_requested(message))

    record = store.get(key_of(a_message()))
    assert sms.attempts == 2, "the new worker started the four attempts again"
    assert record.attempts == 4
    assert record.status is DeliveryStatus.UNDELIVERED
    assert sleeps == [2.0]  # the wait after attempt 3, the only one left


# --- everything else is somebody else's queue -------------------------------


def test_an_event_for_another_queue_is_ignored_and_acked():
    store = InMemoryDeliveryStore()
    worker = a_worker(store, {ChannelKind.SMS: RecordingProvider()})

    assert worker.handle(reconciliation_requested()) is True
    assert store.recent() == []


def test_a_message_the_database_will_not_store_is_acked_not_requeued():
    """A constraint the message violates is permanent: the four attempts cannot help.

    The attempts are counted on the delivery row, so when the row itself is refused
    there is nothing to count and every redelivery fails the same way. The event
    has to be acknowledged, or it spins at the head of the queue and, at prefetch
    1, nothing behind it is delivered either.
    """

    class Refusing(InMemoryDeliveryStore):
        def claim(self, message):
            raise DeliveryRejected("payment_refused:sms:-:+201000000001 refused")

    store = Refusing()
    sms = RecordingProvider()
    worker = NotificationWorker(store, {ChannelKind.SMS: sms})

    assert worker.handle(notification_requested(a_message())) is True
    assert sms.attempts == 0, "a message the schema refuses is not a provider failure"
    assert store.recent() == []


def test_an_unreadable_notification_is_dropped_not_retried_forever():
    from src.broker.events import Event

    store = InMemoryDeliveryStore()
    worker = a_worker(store, {ChannelKind.SMS: RecordingProvider()})
    broken = Event(
        type="notification.requested",
        event_id="broken",
        occurred_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        payload={"to": "+201000000001"},  # no template, no body
    )

    assert worker.handle(broken) is True
    assert store.recent() == []
