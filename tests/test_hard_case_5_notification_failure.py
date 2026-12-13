"""Hard case 5: the SMS provider is down when a payment completes.

Brief section 2.7 case 5: "The SMS provider is down when a payment completes ->
The payment still completes, the SMS is retried and finally marked undelivered."
Section 2.6 fixes the retry: "An SMS or email that fails is retried 3 times, then
marked undelivered."

The rule that makes this case worth having is the one in the task that produced
it: sending is separate from the payment. A provider that is down cannot fail,
roll back or delay a payment, so the payment path only ever hands the message to
the notifications module and walks away.
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal

from conftest import (
    AMOUNT,
    ELECTROCO_FEE,
    ELECTROCO_TOTAL,
    event_states,
    fund_wallet,
    payment_row,
    payment_state,
)

from src.billers import ElectroCoBiller
from src.core import payments
from src.core.types import NewPayment, PaymentState
from src.notifications import (
    Channel,
    ChannelKind,
    DeliveryStatus,
    Message,
    Notifier,
    RetryPolicy,
    SmsProvider,
)

COMMISSION = Decimal("1.00")  # 40% of the 2.50 electricity fee


def new_payment(seeded, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": seeded.electroco_service_id,
        "amount": AMOUNT,
        "account": "EL-100010",
        "idempotency_key": "key-case-5",
        "request_hash": "hash-case-5",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


class BlockingProvider(Channel):
    """Holds the message until the test lets go, so the payment has to move on without it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.sent: list[Message] = []

    def send(self, message: Message) -> None:
        self.started.set()
        assert self.release.wait(timeout=5), "the test never released the provider"
        self.sent.append(message)


def a_notifier(provider: Channel, *, sleeps: list[float] | None = None):
    """A notifier on the real attempt limit, with the backoff recorded, not slept."""
    recorded = sleeps if sleeps is not None else []
    return Notifier(
        {ChannelKind.SMS: provider},
        policy=RetryPolicy(base_delay_seconds=0.0, factor=2.0),
        sleep=recorded.append,
    )


# --- the case ---------------------------------------------------------------


def test_a_payment_completes_even_when_the_sms_provider_is_down(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    sms = SmsProvider(failures=99)
    notifier = a_notifier(sms)

    payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier)

    # The payment is done and the money moved, provider or no provider.
    assert payment.state is PaymentState.COMPLETED
    assert payment_state(conn, payment.id) == PaymentState.COMPLETED.value
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == ELECTROCO_FEE
    assert ledger(seeded.agent_wallet, "AVAILABLE") == COMMISSION

    # And the message was tried four times (the first send plus three retries),
    # then given up on. Anas settled the count on 2026-12-13.
    assert notifier.wait_until_idle(timeout=5)
    delivery = notifier.deliveries[0]
    assert delivery.status is DeliveryStatus.UNDELIVERED
    assert delivery.attempts == 4
    assert delivery.message.reference == payment.reference
    assert len(sms.refused) == 4
    assert sms.sent == []
    notifier.stop()


def test_the_receipt_goes_out_when_the_provider_recovers(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    sms = SmsProvider(failures=1)  # down for the first attempt only
    notifier = a_notifier(sms)

    payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier)
    assert notifier.wait_until_idle(timeout=5)

    delivery = notifier.deliveries[0]
    assert delivery.status is DeliveryStatus.SENT
    assert delivery.attempts == 2
    assert len(sms.sent) == 1
    assert "250.00" in sms.sent[0].body
    notifier.stop()


def test_the_payment_does_not_wait_for_the_notification(conn, seeded):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    provider = BlockingProvider()
    notifier = a_notifier(provider)

    started = time.monotonic()
    payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier)
    elapsed = time.monotonic() - started

    assert payment.state is PaymentState.COMPLETED
    assert elapsed < 1.0, "the payment waited for a notification provider"
    assert provider.started.wait(timeout=5), "the message was never handed to the provider"
    assert notifier.deliveries == []  # still in flight while the payment is already done

    provider.release.set()
    assert notifier.wait_until_idle(timeout=5)
    assert notifier.deliveries[0].status is DeliveryStatus.SENT
    notifier.stop()


def test_an_undelivered_message_leaves_no_trace_on_the_payment(conn, seeded):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    notifier = a_notifier(SmsProvider(failures=99))

    payment = payments.pay_bill(conn, new_payment(seeded), ElectroCoBiller(), notifier=notifier)
    assert notifier.wait_until_idle(timeout=5)

    assert event_states(conn, payment.id) == [
        PaymentState.INITIATED.value,
        PaymentState.FUNDS_HELD.value,
        PaymentState.SENT_TO_BILLER.value,
        PaymentState.COMPLETED.value,
    ]
    assert payment_row(conn, payment.id)["error_code"] is None
    charges = conn.execute(
        "SELECT count(*) FROM ledger_entries WHERE payment_id = %s AND entry_type = 'CHARGE'",
        (payment.id,),
    ).fetchone()[0]
    assert charges == 1
    notifier.stop()
