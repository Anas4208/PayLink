"""FR-22 (US-27, a Must): a completed payment and a failed one are told twice.

The requirement, in the brief's own words: "As a customer, I want an SMS and a
push message when my payment completes or fails." Until this file existed the
system sent the SMS and nothing else - ``notice_for`` defaults to
``ChannelKind.SMS``, every notice the payment path raised was one SMS, and the
push provider in ``src/notifications/providers.py`` was a class nothing ever
dispatched to.

One test per clause of the requirement:

* a completed payment produces exactly one SMS and exactly one push;
* a failed payment produces exactly one SMS and exactly one push;
* a push provider that is down neither fails nor delays the payment, is retried
  on the same schedule as an SMS (the first send plus three retries, then
  undelivered - the count section 2.6 fixes and the SMS already had), and the
  SMS still goes out beside it;
* the push is a row in ``notification_deliveries`` with channel ``push``, which
  is what a demo or a marker can query to show that it happened.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import psycopg
import pytest
from conftest import (
    AMOUNT,
    ELECTROCO_TOTAL,
    fund_wallet,
    payment_state,
)
from psycopg.types.json import Jsonb

from src.billers import AquaCoBiller, ElectroCoBiller
from src.broker.events import NOTIFICATION_QUEUE, message_from_event
from src.broker.publisher import default_publisher, reset_default_publisher
from src.core import payments
from src.core.types import NewPayment, PaymentState
from src.notifications import (
    ChannelKind,
    DeliveryStatus,
    Notifier,
    PushProvider,
    RetryPolicy,
    SmsProvider,
    Template,
)
from src.notifications.store import PostgresDeliveryStore
from src.notifications.worker import NotificationWorker

CUSTOMER_PHONE = "+201000000001"

# The seeded Water service is priced FIXED 2.50 (docs/requirements.md US-18), so
# a 90.00 water bill holds 92.50. AquaCo in refuse mode is the refusal of
# section 2.7 case 3: the payment fails, the money comes back, and the customer
# is told why. The fixture is the one tests/test_hard_case_3_refusal.py uses, for
# the same reason: tests/seed_data.py seeds only the services the other cases pay
# for, and adding a third service to it would change a seed every test reads.
WATER_AMOUNT = Decimal("90.00")
WATER_FEE = Decimal("2.50")
WATER_TOTAL = WATER_AMOUNT + WATER_FEE
WATER_ACCOUNT = "AQ-100010"


@pytest.fixture()
def water(conn) -> UUID:
    """The Water service AquaCo sells, priced the way db/seeds/0001 prices it."""
    biller_id = conn.execute(
        "INSERT INTO billers (code, name, protocol) "
        "VALUES ('AQUACO', 'AquaCo', 'SOAP_XML') RETURNING id"
    ).fetchone()[0]
    service_id = conn.execute(
        "INSERT INTO biller_services (biller_id, name, min_amount, max_amount) "
        "VALUES (%s, 'Water', 5.00, 10000.00) RETURNING id",
        (biller_id,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO fee_rules (service_id, kind, params, effective_from) "
        "VALUES (%s, 'FIXED', %s, current_date)",
        (service_id, Jsonb({"fee": "2.50"})),
    )
    return service_id


def new_payment(seeded, **overrides) -> NewPayment:
    """A 250.00 electricity payment, the one the other cases use."""
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": seeded.electroco_service_id,
        "amount": AMOUNT,
        "account": "EL-100010",
        "idempotency_key": "key-fr22",
        "request_hash": "hash-fr22",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


def new_water_payment(seeded, service_id: UUID, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": service_id,
        "amount": WATER_AMOUNT,
        "account": WATER_ACCOUNT,
        "idempotency_key": "key-fr22-water",
        "request_hash": "hash-fr22-water",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


def a_notifier(*, sms: SmsProvider, push: PushProvider, sleeps: list[float] | None = None):
    """Both providers wired, on the real attempt count and backoff, not slept."""
    recorded = sleeps if sleeps is not None else []
    return Notifier(
        {ChannelKind.SMS: sms, ChannelKind.PUSH: push},
        policy=RetryPolicy(),
        sleep=recorded.append,
    )


def channels(notifier: Notifier) -> list[str]:
    """The channel of every delivery, in the order the worker finished them."""
    assert notifier.wait_until_idle(timeout=5), "the notifier did not finish its queue"
    return [delivery.message.channel.value for delivery in notifier.deliveries]


# --- a completed payment ----------------------------------------------------


def test_a_completed_payment_sends_exactly_one_sms_and_one_push(conn, seeded):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    sms, push = SmsProvider(), PushProvider()
    notifier = a_notifier(sms=sms, push=push)

    payment = payments.pay_bill(
        conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier
    )

    assert payment.state is PaymentState.COMPLETED
    # One message per channel, and nothing else: not two SMS, not a retry.
    assert channels(notifier) == ["sms", "push"]
    assert len(sms.sent) == 1
    assert len(push.sent) == 1
    assert all(
        delivery.status is DeliveryStatus.SENT for delivery in notifier.deliveries
    )

    pushed = push.sent[0]
    assert pushed.template is Template.PAYMENT_COMPLETED
    assert pushed.reference == payment.reference, "the push is about this payment"
    assert pushed.to == CUSTOMER_PHONE, "the same handset the SMS went to"
    assert "250.00" in pushed.body, "the same receipt the SMS carries"
    assert pushed.body == sms.sent[0].body, "one template, two channels"
    notifier.stop()


# --- a failed payment -------------------------------------------------------


def test_a_failed_payment_sends_exactly_one_sms_and_one_push(conn, seeded, water):
    fund_wallet(conn, seeded.customer_wallet, WATER_TOTAL)
    sms, push = SmsProvider(), PushProvider()
    notifier = a_notifier(sms=sms, push=push)

    payment = payments.pay_bill(
        conn,
        new_water_payment(seeded, water),
        AquaCoBiller(mode="refuse"),
        notifier=notifier,
    )

    assert payment.state is PaymentState.REFUNDED
    assert channels(notifier) == ["sms", "push"]
    assert len(sms.sent) == 1
    assert len(push.sent) == 1
    assert all(
        delivery.status is DeliveryStatus.SENT for delivery in notifier.deliveries
    )

    pushed = push.sent[0]
    assert pushed.template is Template.PAYMENT_FAILED
    assert pushed.reference == payment.reference
    assert "AquaCo" in pushed.body, "the push says which provider refused it"
    assert "92.50" in pushed.body, "and that the money came back"
    assert pushed.body == sms.sent[0].body
    notifier.stop()


# --- the push provider is down ---------------------------------------------


def test_a_push_provider_that_is_down_does_not_stop_the_payment(conn, seeded):
    """Hard case 5, for the channel FR-22 added: the payment completes anyway."""
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    sms = SmsProvider()
    push = PushProvider(failures=99)  # down for every attempt
    notifier = a_notifier(sms=sms, push=push)

    payment = payments.pay_bill(
        conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier
    )

    assert payment.state is PaymentState.COMPLETED
    assert payment_state(conn, payment.id) == PaymentState.COMPLETED.value

    assert notifier.wait_until_idle(timeout=5)
    assert len(sms.sent) == 1, "the SMS is unaffected by a push provider that is down"

    pushed = [
        delivery
        for delivery in notifier.deliveries
        if delivery.message.channel is ChannelKind.PUSH
    ]
    assert len(pushed) == 1
    assert pushed[0].status is DeliveryStatus.UNDELIVERED
    # The first send plus three retries, the count section 2.6 fixes and the SMS
    # already had (src/notifications/retry.py).
    assert pushed[0].attempts == RetryPolicy().attempts == 4
    assert len(push.refused) == 4
    assert push.sent == []
    notifier.stop()


def test_the_push_is_retried_on_the_same_schedule_as_the_sms(conn, seeded):
    """Three waits per channel, and the same three lengths in the same order."""
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    sleeps: list[float] = []
    notifier = a_notifier(
        sms=SmsProvider(failures=99), push=PushProvider(failures=99), sleeps=sleeps
    )

    payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier)
    assert notifier.wait_until_idle(timeout=5)

    assert [delivery.attempts for delivery in notifier.deliveries] == [4, 4]
    assert [delivery.status for delivery in notifier.deliveries] == [
        DeliveryStatus.UNDELIVERED,
        DeliveryStatus.UNDELIVERED,
    ]
    policy = RetryPolicy()
    one_channel = [policy.delay_for(1), policy.delay_for(2), policy.delay_for(3)]
    assert sleeps == one_channel * 2, "the push waits exactly as long as the SMS"
    notifier.stop()


# --- the push is a row a person can query -----------------------------------


def test_the_push_is_a_row_in_the_notification_table(conn, seeded, db_url, monkeypatch):
    """What a demo shows: channel ``push``, SENT, against this payment's reference.

    The payment publishes both messages to the broker (Compose always sets
    ``PAYLINK_BROKER_URL``); the notification worker is what turns each event
    into a delivery row, and it is the row that makes the push visible.
    """
    monkeypatch.setenv("PAYLINK_BROKER_URL", "memory://")
    reset_default_publisher()
    publisher = default_publisher()
    try:
        fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
        payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller())
        assert publisher.wait_until_idle(5.0)

        events = [publisher.broker.take(NOTIFICATION_QUEUE) for _ in range(2)]
        assert None not in events, "the payment published fewer than two messages"
        assert [message_from_event(event).channel for event in events] == [
            ChannelKind.SMS,
            ChannelKind.PUSH,
        ]

        sms, push = SmsProvider(), PushProvider()
        store = PostgresDeliveryStore(
            connect=lambda: psycopg.connect(db_url, autocommit=True)
        )
        worker = NotificationWorker(
            store,
            {ChannelKind.SMS: sms, ChannelKind.PUSH: push},
            sleep=lambda _seconds: None,
        )
        for event in events:
            assert worker.handle(event) is True

        rows = conn.execute(
            "SELECT channel, status, attempts FROM notification_deliveries "
            "WHERE payment_reference = %s ORDER BY channel",
            (payment.reference,),
        ).fetchall()
        assert rows == [("push", "SENT", 1), ("sms", "SENT", 1)]
        assert len(push.sent) == 1
    finally:
        reset_default_publisher()
