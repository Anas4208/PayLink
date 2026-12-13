"""Hard case 2: ElectroCo takes 12 seconds, the deadline is 10.

Brief section 2.7, case 2: "ElectroCo takes 12 seconds to answer -> Payment
becomes Unknown, customer is told it is being processed, money stays held."

Section 2.5 adds the rule that goes with it: a payment in Unknown is never
refunded automatically, and section 2.6 fixes the deadline at 10 seconds and the
re-query at 1, 5 and 15 minutes.

The first test below is the case as written and takes about ten seconds. The
rest use the same fake with a short deadline so they stay fast.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest
from conftest import (
    AMOUNT,
    ELECTROCO_FEE,
    ELECTROCO_TOTAL,
    REFERENCE,
    count,
    fund_wallet,
    payment_row,
    payment_state,
    set_next_check,
)

from src.billers import (
    DEFAULT_DEADLINE_SECONDS,
    BillerOutcome,
    BillerUnavailable,
    ElectroCoBiller,
)
from src.billers.models import PaymentResult
from src.core import payments, polling
from src.core.types import NewPayment, PaymentState
from src.notifications import (
    ChannelKind,
    DeliveryStatus,
    Notifier,
    RetryPolicy,
    SmsProvider,
    Template,
)

SHORT_DEADLINE = 0.05


def new_payment(seeded, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": seeded.electroco_service_id,
        "amount": AMOUNT,
        "account": "EL-100010",
        "idempotency_key": "key-deadline-1",
        "request_hash": "hash-deadline-1",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


def slow_electroco(seconds: float = 5.0) -> ElectroCoBiller:
    """ElectroCo in slow mode: the fake the brief uses for this case (12 s by default)."""
    return ElectroCoBiller(mode="slow", slow_delay_seconds=seconds)


class UnreachableBiller(ElectroCoBiller):
    """The request may or may not have reached the biller."""

    def __init__(self) -> None:
        super().__init__(mode="normal")

    def pay(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise BillerUnavailable("connection refused")


class RecordingBiller(ElectroCoBiller):
    """ElectroCo that records the deadline the core gave it."""

    def __init__(self) -> None:
        super().__init__(mode="normal")
        self.deadlines: list[float] = []

    def pay(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        self.deadlines.append(deadline_seconds)
        return super().pay(request, deadline_seconds=deadline_seconds)


class ScriptedBiller(ElectroCoBiller):
    """A biller whose check_status answer the test decides, per reference."""

    def __init__(self, results: dict[str, PaymentResult]) -> None:
        super().__init__(mode="normal")
        self.results = results

    def check_status(self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        return self.results[reference]


def answer(outcome: BillerOutcome, reference: str = REFERENCE) -> PaymentResult:
    return PaymentResult(
        biller="ELECTROCO",
        reference=reference,
        outcome=outcome,
        amount=AMOUNT,
        biller_reference="EL-F093C93015",
    )


@pytest.fixture()
def channel() -> SmsProvider:
    return SmsProvider()


@pytest.fixture()
def notifier(channel) -> Notifier:
    # One attempt and no waiting: this file is about the deadline, not the retry.
    return Notifier(
        {ChannelKind.SMS: channel},
        policy=RetryPolicy(attempts=1, base_delay_seconds=0.0),
        sleep=lambda _seconds: None,
    )


def release_rows(conn) -> int:
    return conn.execute(
        "SELECT count(*) FROM ledger_entries WHERE entry_type = 'HOLD_RELEASE'"
    ).fetchone()[0]


# --- the case as the brief writes it ---------------------------------------


def test_electroco_taking_twelve_seconds_leaves_the_payment_unknown(conn, seeded, ledger, notifier):
    """12 s biller, 10 s deadline: Unknown, held, and the customer is told."""
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    started = time.monotonic()

    payment = payments.pay_bill(conn, new_payment(seeded), slow_electroco(12.0), notifier=notifier)

    elapsed = time.monotonic() - started
    assert payment.state is PaymentState.UNKNOWN
    assert elapsed < 12.0, "the core waited for the biller instead of enforcing the deadline"
    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert release_rows(conn) == 0


def test_the_customer_is_told_the_payment_is_being_processed(conn, seeded, notifier, channel):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payment = payments.pay_bill(
        conn, new_payment(seeded, deadline_seconds=SHORT_DEADLINE), slow_electroco(), notifier=notifier
    )

    assert notifier.wait_until_idle()
    assert len(channel.sent) == 1
    message = channel.sent[0]
    assert message.template is Template.PAYMENT_PROCESSING
    assert message.to == "+201000000001"  # the customer's phone
    assert message.reference == payment.reference
    assert "being processed" in message.body.lower()


def test_the_money_stays_held_and_nothing_is_released(conn, seeded, ledger, notifier):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payments.pay_bill(
        conn, new_payment(seeded, deadline_seconds=SHORT_DEADLINE), slow_electroco(), notifier=notifier
    )

    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == Decimal("0.00")
    assert release_rows(conn) == 0


def test_a_timeout_records_why_on_the_payment_and_arms_the_re_query(conn, seeded, notifier):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payment = payments.pay_bill(
        conn, new_payment(seeded, deadline_seconds=SHORT_DEADLINE), slow_electroco(), notifier=notifier
    )

    row = payment_row(conn, payment.id)
    assert row["error_code"] == "BILLER_TIMEOUT"
    assert row["error_message"]
    assert row["next_check_at"] is not None
    assert row["check_attempts"] == 0


def test_the_deadline_is_enforced_so_the_caller_is_not_held_for_the_biller(conn, seeded, notifier):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    started = time.monotonic()

    payments.pay_bill(
        conn, new_payment(seeded, deadline_seconds=SHORT_DEADLINE), slow_electroco(5.0), notifier=notifier
    )

    assert time.monotonic() - started < 1.0


def test_the_default_deadline_is_the_briefs_ten_seconds(conn, seeded, notifier):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    biller = RecordingBiller()

    payments.pay_bill(conn, new_payment(seeded), biller, notifier=notifier)

    assert DEFAULT_DEADLINE_SECONDS == 10.0
    assert biller.deadlines == [10.0]


def test_an_unreachable_biller_is_unknown_and_the_customer_is_told(conn, seeded, ledger, notifier, channel):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payment = payments.pay_bill(conn, new_payment(seeded), UnreachableBiller(), notifier=notifier)

    assert payment.state is PaymentState.UNKNOWN
    assert payment_row(conn, payment.id)["error_code"] == "BILLER_UNAVAILABLE"
    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL
    assert notifier.wait_until_idle()
    assert len(channel.sent) == 1


def test_a_failed_notification_does_not_change_the_payment(conn, seeded, ledger, channel):
    """A dead SMS provider must never turn a payment into something else."""
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    notifier = Notifier({ChannelKind.SMS: SmsProvider(failures=99)})

    payment = payments.pay_bill(
        conn, new_payment(seeded, deadline_seconds=SHORT_DEADLINE), slow_electroco(), notifier=notifier
    )

    assert payment.state is PaymentState.UNKNOWN
    assert payment_state(conn, payment.id) == PaymentState.UNKNOWN.value
    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL
    assert notifier.wait_until_idle()
    delivery = notifier.deliveries[0]
    assert delivery.status is DeliveryStatus.UNDELIVERED
    assert delivery.attempts == 4  # the first send plus three retries, then undelivered


# --- and Unknown is never refunded on its own ------------------------------


def test_an_unknown_payment_is_never_refunded_by_the_re_query(conn, seeded, ledger, notifier):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    payment = payments.pay_bill(
        conn, new_payment(seeded, deadline_seconds=SHORT_DEADLINE), slow_electroco(), notifier=notifier
    )
    biller = ScriptedBiller({payment.reference: answer(BillerOutcome.NOT_FOUND, payment.reference)})

    for _ in range(3):  # the three re-query rungs from section 2.6
        attempts = payment_row(conn, payment.id)["check_attempts"]
        set_next_check(conn, payment.id, minutes=-1, attempts=attempts)
        polling.poll_due(conn, {"ELECTROCO": biller})

    row = payment_row(conn, payment.id)
    assert row["state"] == PaymentState.UNKNOWN.value
    assert row["check_attempts"] == 3
    assert row["next_check_at"] is None  # only the settlement file can settle it now
    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL
    assert release_rows(conn) == 0


def test_the_re_query_completes_the_payment_when_the_biller_later_confirms(
    conn, seeded, ledger, notifier
):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    payment = payments.pay_bill(
        conn, new_payment(seeded, deadline_seconds=SHORT_DEADLINE), slow_electroco(), notifier=notifier
    )
    biller = ScriptedBiller({payment.reference: answer(BillerOutcome.ACCEPTED, payment.reference)})

    set_next_check(conn, payment.id, minutes=-1, attempts=0)
    summary = polling.poll_due(conn, {"ELECTROCO": biller})

    assert summary.completed == 1
    assert payment_state(conn, payment.id) == PaymentState.COMPLETED.value
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == ELECTROCO_FEE
    assert count(conn, "processed_callbacks") == 0
