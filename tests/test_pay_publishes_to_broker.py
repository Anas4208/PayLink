"""The payment path publishes an event. It never sends, and it never waits.

Hard case 5 (brief section 2.7) says a provider that is down cannot fail, roll
back or delay a payment. The provider is now in another process, so the rule has
to hold for the broker that stands in between: ``pay_bill`` hands the event to a
publisher that queues it and returns.

These tests run the real default path - ``PAYLINK_BROKER_URL`` set, the factory
building the publisher, the core calling ``default_publisher()`` - rather than
injecting anything, because the point is that the shipped wiring publishes.
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal

import pytest
from conftest import AMOUNT, ELECTROCO_TOTAL, fund_wallet

from src.billers import (
    DEFAULT_DEADLINE_SECONDS,
    BillerInterface,
    BillerTimeout,
    ElectroCoBiller,
)
from src.broker.events import (
    NOTIFICATION_QUEUE,
    NOTIFICATION_REQUESTED,
    message_from_event,
)
from src.broker.publisher import (
    BrokerPublisher,
    default_publisher,
    reset_default_publisher,
)
from src.core import payments
from src.core.types import NewPayment, PaymentState
from src.notifications.models import ChannelKind, DeliveryStatus, Template
from src.notifications.store import InMemoryDeliveryStore
from src.notifications.worker import NotificationWorker


@pytest.fixture()
def publisher(monkeypatch):
    """The real default publisher, publishing to an in-memory broker."""
    monkeypatch.setenv("PAYLINK_BROKER_URL", "memory://")
    reset_default_publisher()
    yield default_publisher()
    reset_default_publisher()


def new_payment(seeded, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": seeded.electroco_service_id,
        "amount": AMOUNT,
        "account": "EL-100010",
        "idempotency_key": "key-broker",
        "request_hash": "hash-broker",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


class TimingOutBiller(BillerInterface):
    """A biller that never answers, so the payment ends UNKNOWN."""

    code = "ELECTROCO"
    name = "Never answers"

    def inquiry(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise NotImplementedError

    def pay(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise BillerTimeout("the biller did not answer in time")

    def check_status(self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise NotImplementedError


class StuckBroker:
    """A broker that accepts nothing until the test lets go."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.published = []

    def publish(self, event) -> None:
        self.started.set()
        assert self.release.wait(timeout=5), "the test never released the broker"
        self.published.append(event)


class RecordingProvider:
    def __init__(self) -> None:
        self.sent = []

    def send(self, message) -> None:
        self.sent.append(message)


# --- (c) the payment does not wait -----------------------------------------


def test_the_payment_returns_without_waiting_for_anything_downstream(conn, seeded, ledger, publisher):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    started = time.monotonic()
    payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller())
    elapsed = time.monotonic() - started

    assert payment.state is PaymentState.COMPLETED
    assert elapsed < 1.0, "the payment waited for the broker or a provider"
    # Nothing has been delivered: this process has no worker, so each message is
    # an event on a queue and not an SMS. Two of them, because a completion goes
    # out over SMS and push (FR-22).
    assert publisher.wait_until_idle(5.0)
    assert publisher.broker.depth(NOTIFICATION_QUEUE) == 2


def test_a_broker_that_never_answers_does_not_delay_the_payment(conn, seeded, ledger, monkeypatch):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    stuck = StuckBroker()
    publisher = BrokerPublisher(stuck, retry_delay_seconds=0.0)
    monkeypatch.setattr(payments, "default_publisher", lambda: publisher)

    started = time.monotonic()
    payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller())
    elapsed = time.monotonic() - started

    assert payment.state is PaymentState.COMPLETED
    assert elapsed < 1.0, "the payment waited for a broker that was not answering"
    assert stuck.started.wait(timeout=5), "the event was never handed to the broker"

    stuck.release.set()
    assert publisher.wait_until_idle(5.0)
    assert len(stuck.published) == 2  # the SMS and the push beside it (FR-22)


# --- (a) the published event becomes a delivery ----------------------------


def test_the_event_the_payment_publishes_becomes_a_delivery(conn, seeded, ledger, publisher):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller())
    assert publisher.wait_until_idle(5.0)

    event = publisher.broker.take(NOTIFICATION_QUEUE)
    assert event is not None, "the payment published nothing"
    assert event.type == NOTIFICATION_REQUESTED
    assert event.event_id  # the message identity, so a second publish is one delivery

    store = InMemoryDeliveryStore()
    sms = RecordingProvider()
    worker = NotificationWorker(store, {ChannelKind.SMS: sms}, sleep=lambda _: None)
    assert worker.handle(event) is True

    assert store.recent(1)[0].status is DeliveryStatus.SENT
    assert len(sms.sent) == 1
    assert sms.sent[0].reference == payment.reference
    assert "250.00" in sms.sent[0].body
    assert message_from_event(event).template is Template.PAYMENT_COMPLETED


def test_an_unknown_payment_publishes_the_processing_message(conn, seeded, ledger, publisher):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payment = payments.pay_bill(conn, new_payment(seeded), TimingOutBiller())
    assert payment.state is PaymentState.UNKNOWN
    assert publisher.wait_until_idle(5.0)

    event = publisher.broker.take(NOTIFICATION_QUEUE)
    assert message_from_event(event).template is Template.PAYMENT_PROCESSING


def test_a_payment_that_tells_the_customer_nothing_publishes_nothing(conn, seeded, ledger, publisher):
    """Insufficient funds is a rejection: silent, and no event either."""
    fund_wallet(conn, seeded.customer_wallet, Decimal("1.00"))

    payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller())

    assert payment.state is PaymentState.REJECTED
    assert publisher.wait_until_idle(5.0)
    assert publisher.broker.depth(NOTIFICATION_QUEUE) == 0
    assert publisher.published == 0


def test_a_caller_that_passes_a_notifier_keeps_the_old_behaviour(conn, seeded, ledger, publisher):
    """The injection point is unchanged: hard case 5's tests pass a Notifier."""
    from src.notifications import Notifier, RetryPolicy, SmsProvider

    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    sms = SmsProvider()
    notifier = Notifier(
        {ChannelKind.SMS: sms}, policy=RetryPolicy(base_delay_seconds=0.0), sleep=lambda _: None
    )

    payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier)

    assert notifier.wait_until_idle(5.0)
    assert len(sms.sent) == 1
    assert publisher.published == 0, "the injected notifier was bypassed"
