"""Hard case 3: AquaCo refuses the payment with an error code.

Brief section 2.7, case 3, and US-16: "AquaCo rejects an amount above the bill,
Then the payment becomes Failed with a mapped, clear reason." US-13 adds the
money rule that goes with it: the hold goes back to the available balance and
the payment becomes Refunded. Section 3.1's Notifications module is what tells
the customer, and the sequence diagram for a failed payment
(docs/design/sequence-refund-failed.mmd) ends with exactly that: release the
hold, Failed to Refunded, then "notify failure and refund" and an "SMS with
clear reason".

The last test is the contrast the brief draws in section 2.7. The same biller
saying nothing at all is a different case: that payment is Unknown with the money
still held, and the customer is told it is being processed.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from conftest import (
    event_states,
    fund_wallet,
    ledger_balance,
    payment_row,
    payment_state,
    rows,
)
from psycopg.types.json import Jsonb

from src.billers import DEFAULT_DEADLINE_SECONDS, AquaCoBiller, BillerTimeout
from src.core import payments
from src.core.types import NewPayment, Payment, PaymentState
from src.notifications import (
    ChannelKind,
    DeliveryStatus,
    Notifier,
    RetryPolicy,
    SmsProvider,
    Template,
    templates,
)

# The seeded Water service is priced FIXED 2.50 (docs/requirements.md US-18), so
# a 90.00 water bill holds 92.50.
WATER_AMOUNT = Decimal("90.00")
WATER_FEE = Decimal("2.50")
WATER_TOTAL = WATER_AMOUNT + WATER_FEE
WATER_ACCOUNT = "AQ-100010"
CUSTOMER_PHONE = "+201000000001"
REFUSAL_CODE = "AQUACO_AMOUNT_ABOVE_BILL"


@pytest.fixture()
def water(conn) -> UUID:
    """The Water service AquaCo sells, priced the way db/seeds/0001 prices it.

    tests/seed_data.py seeds only the two services the other cases pay for, so
    the water row is created here instead of changing a seed every other test
    reads. The fee is the FIXED 2.50 that US-18 gives electricity and water.
    """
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


def new_water_payment(seeded, service_id: UUID, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": service_id,
        "amount": WATER_AMOUNT,
        "account": WATER_ACCOUNT,
        "idempotency_key": "key-refusal-1",
        "request_hash": "hash-refusal-1",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


class SilentAquaCo(AquaCoBiller):
    """AquaCo that never answers: the timeout path of section 2.7 case 2."""

    def __init__(self) -> None:
        super().__init__(mode="normal")

    def pay(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise BillerTimeout(f"AquaCo did not answer within {deadline_seconds:g}s")


class ThreadRecordingSms(SmsProvider):
    """Records which thread sent each message, to show where the send happened."""

    def __init__(self) -> None:
        super().__init__()
        self.threads: list[str] = []

    def send(self, message) -> None:
        self.threads.append(threading.current_thread().name)
        super().send(message)


@pytest.fixture()
def channel() -> ThreadRecordingSms:
    return ThreadRecordingSms()


@pytest.fixture()
def notifier(channel) -> Notifier:
    # One attempt and no waiting: this file is about the refusal, not the retry.
    return Notifier(
        {ChannelKind.SMS: channel},
        policy=RetryPolicy(attempts=1, base_delay_seconds=0.0),
        sleep=lambda _seconds: None,
    )


def a_refused_payment(
    *,
    error_code: str | None = REFUSAL_CODE,
    error_message: str | None = "The amount is above the outstanding bill for this meter.",
) -> Payment:
    """The payment row a refusal leaves behind, without a database."""
    now = datetime.now(timezone.utc)
    return Payment(
        id=uuid4(),
        reference="PL7F3A9C2E4B18",
        idempotency_key="key-refusal-1",
        customer_id=uuid4(),
        agent_id=None,
        service_id=uuid4(),
        account=WATER_ACCOUNT,
        amount=WATER_AMOUNT,
        fee=WATER_FEE,
        total=WATER_TOTAL,
        currency="EGP",
        state=PaymentState.REFUNDED,
        biller_reference=None,
        error_code=error_code,
        error_message=error_message,
        created_at=now,
        updated_at=now,
    )


def messages(notifier: Notifier):
    assert notifier.wait_until_idle(), "the notifier did not finish its queue"
    return [delivery.message for delivery in notifier.deliveries]


# --- the case as the brief writes it ---------------------------------------


def test_aquaco_refusing_the_payment_fails_it_and_gives_the_money_back(
    conn, seeded, water, notifier
):
    """A refusal is Failed and then Refunded, and the wallet is whole again."""
    fund_wallet(conn, seeded.customer_wallet, WATER_TOTAL)
    before = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")

    payment = payments.pay_bill(
        conn,
        new_water_payment(seeded, water),
        AquaCoBiller(mode="refuse"),
        notifier=notifier,
    )

    assert payment.state is PaymentState.REFUNDED
    assert payment_state(conn, payment.id) == "REFUNDED"
    # A set, not a sequence: the two events are written in one transaction, so
    # they share a timestamp and the schema has nothing to break the tie with
    # (see event_states in conftest.py).
    assert set(event_states(conn, payment.id)) == {
        "INITIATED",
        "FUNDS_HELD",
        "SENT_TO_BILLER",
        "FAILED",
        "REFUNDED",
    }
    # The biller's own code is kept on the payment, for support and for the audit
    # trail; it is the message to the customer that is written in plain words.
    assert payment_row(conn, payment.id)["error_code"] == REFUSAL_CODE
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == before
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")


def test_the_hold_is_released_in_the_ledger_and_not_only_marked(conn, seeded, water, notifier):
    """Held down and available up, by the total that was held; nothing charged."""
    fund_wallet(conn, seeded.customer_wallet, WATER_TOTAL)
    before = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")

    payment = payments.pay_bill(
        conn,
        new_water_payment(seeded, water),
        AquaCoBiller(mode="refuse"),
        notifier=notifier,
    )

    releases = rows(
        conn,
        "SELECT bucket, amount FROM ledger_entries "
        "WHERE payment_id = %s AND entry_type = 'HOLD_RELEASE' ORDER BY bucket",
        (payment.id,),
    )
    assert releases == [("AVAILABLE", WATER_TOTAL), ("HELD", -WATER_TOTAL)]
    assert payments.get_wallet_balance(conn, seeded.customer_wallet).available == before
    # US-19: a payment that fails earns nobody a commission and charges no fee.
    assert rows(
        conn,
        "SELECT entry_type FROM ledger_entries WHERE payment_id = %s "
        "AND entry_type IN ('CHARGE', 'FEE_INCOME', 'COMMISSION')",
        (payment.id,),
    ) == []


# --- the customer hears why ------------------------------------------------


def test_the_customer_gets_an_sms_that_says_why_in_words(conn, seeded, water, notifier, channel):
    """One SMS, to the customer's phone, with the reason and the money back.

    A failure is told over SMS and push (FR-22), so the customer gets two
    messages; this test is about the SMS, and the push that comes with it is
    asserted here and in tests/test_fr22_push_notifications.py.
    """
    fund_wallet(conn, seeded.customer_wallet, WATER_TOTAL)

    payment = payments.pay_bill(
        conn,
        new_water_payment(seeded, water),
        AquaCoBiller(mode="refuse"),
        notifier=notifier,
    )

    sent = messages(notifier)
    assert [message.channel for message in sent] == [ChannelKind.SMS, ChannelKind.PUSH]
    message = sent[0]
    assert message.template is Template.PAYMENT_FAILED
    assert message.channel is ChannelKind.SMS
    assert message.to == CUSTOMER_PHONE
    assert message.reference == payment.reference
    assert channel.sent == [message]
    assert notifier.deliveries[0].status is DeliveryStatus.SENT

    pushed = sent[1]
    assert pushed.template is Template.PAYMENT_FAILED
    assert pushed.reference == payment.reference
    assert pushed.body == message.body, "the push carries the same words as the SMS"

    body = message.body
    assert "AquaCo" in body, "the customer is told which provider refused it"
    assert "92.50" in body, "the amount that came back is named"
    assert payment.reference in body, "the reference is quoted, so it can be looked up"
    assert "wallet" in body
    assert "more than the outstanding bill" in body
    assert REFUSAL_CODE not in body, "the biller's code is not the customer's reason"


def test_the_sms_is_sent_by_the_notification_module_not_inline(conn, seeded, water, notifier, channel):
    """The payment path queues the message; the module's worker is what sends it."""
    fund_wallet(conn, seeded.customer_wallet, WATER_TOTAL)

    payments.pay_bill(
        conn,
        new_water_payment(seeded, water),
        AquaCoBiller(mode="refuse"),
        notifier=notifier,
    )

    assert [message.channel for message in messages(notifier)] == [
        ChannelKind.SMS,
        ChannelKind.PUSH,
    ]
    assert channel.threads == ["notifications"]


def test_a_code_the_template_does_not_know_still_reads_plainly():
    """An unmapped code gets the general sentence, never the biller's own text."""
    payment = a_refused_payment(
        error_code="AQUACO_METER_LOCKED",
        error_message="HTTP 422 AQUACO_METER_LOCKED: valve closed on this meter",
    )

    message = templates.payment_failed(payment, to=CUSTOMER_PHONE, biller="AquaCo")

    assert "AquaCo" in message.body
    assert "AQUACO_METER_LOCKED" not in message.body
    assert "422" not in message.body
    assert "valve" not in message.body
    assert "could not accept" in message.body


def test_the_mapped_reason_is_the_one_for_that_code():
    message = templates.payment_failed(a_refused_payment(), to=CUSTOMER_PHONE, biller="AquaCo")

    assert message.template is Template.PAYMENT_FAILED
    assert "more than the outstanding bill" in message.body
    assert "92.50" in message.body
    assert "PL7F3A9C2E4B18" in message.body


# --- the other side of section 2.7 -----------------------------------------


def test_a_refusal_is_not_the_timeout_path(conn, seeded, water, notifier):
    """An error is Failed with the money back; a timeout is Unknown, still held."""
    fund_wallet(conn, seeded.customer_wallet, WATER_TOTAL * 2)
    service_id = water

    refused = payments.pay_bill(
        conn,
        new_water_payment(seeded, service_id),
        AquaCoBiller(mode="refuse"),
        notifier=notifier,
    )
    held_back = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")
    silent = payments.pay_bill(
        conn,
        new_water_payment(
            seeded, service_id, idempotency_key="key-refusal-2", request_hash="hash-refusal-2"
        ),
        SilentAquaCo(),
        notifier=notifier,
    )

    assert refused.state is PaymentState.REFUNDED
    assert "FAILED" in event_states(conn, refused.id)
    assert silent.state is PaymentState.UNKNOWN
    assert "FAILED" not in event_states(conn, silent.id)

    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == WATER_TOTAL
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == held_back - WATER_TOTAL
    assert payments.get_wallet_balance(conn, seeded.customer_wallet).held == WATER_TOTAL

    sent = messages(notifier)
    # The refusal is told over SMS and push (FR-22); the timeout is one SMS.
    assert [message.template for message in sent] == [
        Template.PAYMENT_FAILED,
        Template.PAYMENT_FAILED,
        Template.PAYMENT_PROCESSING,
    ]
    assert [message.channel for message in sent] == [
        ChannelKind.SMS,
        ChannelKind.PUSH,
        ChannelKind.SMS,
    ]
    assert sent[2].reference == silent.reference
