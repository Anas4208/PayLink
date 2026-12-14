"""The rest of the money core: the hold, the biller call, refunds and balances.

Two hard cases drive this file:

  case 1  the same payment submitted twice charges once and returns the first result
  case 4  two payments arriving together when the balance covers only one: one
          succeeds, the other is rejected, and the balance never goes negative
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest
from conftest import (
    AMOUNT,
    ELECTROCO_FEE,
    ELECTROCO_TOTAL,
    REFERENCE,
    TOTAL,
    add_ledger_entry,
    count,
    create_wallet,
    event_states,
    fund_wallet,
    payment_row,
    payment_state,
)

from src.billers import DEFAULT_DEADLINE_SECONDS, ElectroCoBiller
from src.billers.models import BillerOutcome, CallbackEvent, PaymentResult
from src.core import payments
from src.core.errors import (
    InsufficientFunds,
    InvalidTransition,
    NotFoundError,
    ValidationError,
)
from src.core.types import NewPayment, PaymentState, RefundStatus


def new_payment(seeded, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": seeded.electroco_service_id,
        "amount": AMOUNT,
        "account": "EL-100010",
        "idempotency_key": "key-1",
        "request_hash": "hash-1",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


def accepted_event(event_id: str = "CB-F093C93015") -> CallbackEvent:
    return CallbackEvent(
        biller="TOPUPNET",
        reference=REFERENCE,
        biller_reference="TU-F093C93015",
        outcome=BillerOutcome.ACCEPTED,
        amount=AMOUNT,
        event_id=event_id,
        payload={"status": "SUCCESS"},
    )


def accepted_result() -> PaymentResult:
    return PaymentResult(
        biller="TOPUPNET",
        reference=REFERENCE,
        outcome=BillerOutcome.ACCEPTED,
        amount=AMOUNT,
        biller_reference="TU-F093C93015",
    )


class CountingElectroCo(ElectroCoBiller):
    """ElectroCo that counts the calls the core actually made."""

    def __init__(self) -> None:
        super().__init__(mode="normal")
        self.pay_calls = 0

    def pay(
        self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        self.pay_calls += 1
        return super().pay(request, deadline_seconds=deadline_seconds)


# --- hold_funds -------------------------------------------------------------


def test_hold_funds_moves_the_total_from_available_to_held(conn, seeded, make_payment, ledger):
    payment_id = make_payment(state="INITIATED")
    fund_wallet(conn, seeded.customer_wallet, TOTAL)

    payment = payments.hold_funds(conn, payment_id)

    assert payment.state is PaymentState.FUNDS_HELD
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "HELD") == TOTAL
    assert event_states(conn, payment_id) == ["FUNDS_HELD"]


def test_hold_funds_refuses_a_short_balance_and_moves_nothing(conn, seeded, make_payment, ledger):
    payment_id = make_payment(state="INITIATED")
    fund_wallet(conn, seeded.customer_wallet, TOTAL - Decimal("0.01"))
    entries = count(conn, "ledger_entries")

    with pytest.raises(InsufficientFunds):
        payments.hold_funds(conn, payment_id)

    assert payment_state(conn, payment_id) == PaymentState.INITIATED.value
    assert ledger(seeded.customer_wallet, "AVAILABLE") == TOTAL - Decimal("0.01")
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert count(conn, "ledger_entries") == entries
    assert event_states(conn, payment_id) == []


def test_hold_funds_refuses_a_payment_that_already_moved(conn, seeded, make_payment):
    payment_id = make_payment()  # SENT_TO_BILLER, its hold is already written
    fund_wallet(conn, seeded.customer_wallet, TOTAL)

    with pytest.raises(InvalidTransition):
        payments.hold_funds(conn, payment_id)


def test_hold_funds_refuses_an_unknown_payment(conn):
    with pytest.raises(NotFoundError):
        payments.hold_funds(conn, uuid4())


# --- mark_sent --------------------------------------------------------------


def test_mark_sent_moves_a_held_payment_and_schedules_the_first_recheck(
    conn, make_payment
):
    payment_id = make_payment(state="FUNDS_HELD")

    payment = payments.mark_sent(conn, payment_id)

    assert payment.state is PaymentState.SENT_TO_BILLER
    row = payment_row(conn, payment_id)
    assert row["check_attempts"] == 0
    assert row["next_check_at"] is not None
    seconds = (row["next_check_at"] - datetime.now(timezone.utc)).total_seconds()
    assert 0 < seconds <= 61


def test_mark_sent_refuses_a_payment_that_is_not_held(conn, make_payment):
    payment_id = make_payment(state="INITIATED")

    with pytest.raises(InvalidTransition):
        payments.mark_sent(conn, payment_id)


# --- reject_payment and release_hold ----------------------------------------


def test_reject_payment_records_the_reason(conn, make_payment):
    payment_id = make_payment(state="INITIATED")

    payment = payments.reject_payment(
        conn, payment_id, reason="insufficient funds", error_code="INSUFFICIENT_FUNDS"
    )

    assert payment.state is PaymentState.REJECTED
    row = payment_row(conn, payment_id)
    assert row["error_code"] == "INSUFFICIENT_FUNDS"
    assert row["error_message"] == "insufficient funds"
    assert event_states(conn, payment_id) == ["REJECTED"]


def test_reject_payment_refuses_a_payment_that_already_moved(conn, make_payment):
    payment_id = make_payment(state="FUNDS_HELD")

    with pytest.raises(InvalidTransition):
        payments.reject_payment(conn, payment_id, reason="too late")


def test_release_hold_puts_the_money_back_and_refunds(conn, seeded, make_payment, ledger):
    payment_id = make_payment()

    payment = payments.release_hold(conn, payment_id, reason="the biller gave up")

    assert payment.state is PaymentState.REFUNDED
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert set(event_states(conn, payment_id)) == {"FAILED", "REFUNDED"}


def test_release_hold_refuses_a_completed_payment(conn, make_payment):
    payment_id = make_payment()
    payments.record_callback(conn, accepted_event())

    with pytest.raises(InvalidTransition):
        payments.release_hold(conn, payment_id, reason="too late")


# --- balances and history ---------------------------------------------------


def test_get_wallet_balance_sums_the_two_buckets(conn):
    wallet = create_wallet(conn, "CUSTOMER", uuid4())
    add_ledger_entry(conn, wallet, None, "TOPUP_CARD", "AVAILABLE", Decimal("100.00"))
    add_ledger_entry(conn, wallet, None, "HOLD", "AVAILABLE", Decimal("-40.00"))
    add_ledger_entry(conn, wallet, None, "HOLD", "HELD", Decimal("40.00"))

    balance = payments.get_wallet_balance(conn, wallet)

    assert balance.available == Decimal("60.00")
    assert balance.held == Decimal("40.00")
    assert balance.total == Decimal("100.00")


def test_get_wallet_balance_refuses_an_unknown_wallet(conn):
    with pytest.raises(NotFoundError):
        payments.get_wallet_balance(conn, uuid4())


def test_get_payment_history_is_oldest_first(conn, make_payment):
    payment_id = make_payment(state="FUNDS_HELD")
    payments.mark_sent(conn, payment_id)
    payments.apply_biller_outcome(conn, payment_id, accepted_result())

    history = payments.get_payment_history(conn, payment_id)

    assert [event.to_state for event in history] == [
        PaymentState.SENT_TO_BILLER,
        PaymentState.COMPLETED,
    ]
    assert history[0].from_state is PaymentState.FUNDS_HELD
    assert history[0].reason
    assert history[1].from_state is PaymentState.SENT_TO_BILLER


def test_get_payment_history_refuses_an_unknown_payment(conn):
    with pytest.raises(NotFoundError):
        payments.get_payment_history(conn, uuid4())


# --- refunds ----------------------------------------------------------------


def test_a_refund_without_an_approver_only_records_the_request(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    payments.record_callback(conn, accepted_event())
    available = ledger(seeded.customer_wallet, "AVAILABLE")

    refund = payments.refund_payment(conn, payment_id, reason="customer asked")

    assert refund.status is RefundStatus.REQUESTED
    assert refund.amount == AMOUNT
    assert refund.approved_by is None
    assert refund.decided_at is None
    assert ledger(seeded.customer_wallet, "AVAILABLE") == available


def test_an_approved_refund_credits_the_customer_wallet(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    payments.record_callback(conn, accepted_event())

    refund = payments.refund_payment(
        conn, payment_id, reason="customer asked", approved_by=seeded.admin_id
    )

    assert refund.status is RefundStatus.PAID
    assert refund.decided_at is not None
    assert ledger(seeded.customer_wallet, "AVAILABLE") == -TOTAL + AMOUNT
    entry = conn.execute(
        "SELECT entry_type, bucket, amount FROM ledger_entries "
        "WHERE payment_id = %s AND entry_type = 'REFUND'",
        (payment_id,),
    ).fetchone()
    assert entry == ("REFUND", "AVAILABLE", AMOUNT)


def test_a_refund_cannot_exceed_the_payment(conn, seeded, make_payment):
    payment_id = make_payment()
    payments.record_callback(conn, accepted_event())

    with pytest.raises(ValidationError):
        payments.refund_payment(
            conn, payment_id, reason="too much", amount=AMOUNT + Decimal("0.01")
        )


def test_a_second_refund_cannot_exceed_what_is_left(conn, seeded, make_payment):
    payment_id = make_payment()
    payments.record_callback(conn, accepted_event())
    payments.refund_payment(
        conn, payment_id, reason="half", amount=Decimal("100.00"), approved_by=seeded.admin_id
    )

    with pytest.raises(ValidationError):
        payments.refund_payment(
            conn, payment_id, reason="the rest and more", amount=Decimal("200.00")
        )


def test_only_a_completed_payment_can_be_refunded(conn, make_payment):
    payment_id = make_payment()  # SENT_TO_BILLER

    with pytest.raises(InvalidTransition):
        payments.refund_payment(conn, payment_id, reason="too early")


# --- pay_bill: hard case 1 --------------------------------------------------


def test_the_same_payment_submitted_twice_charges_once(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    biller = CountingElectroCo()
    cmd = new_payment(seeded)

    first = payments.pay_bill(conn, cmd, biller)
    second = payments.pay_bill(conn, cmd, biller)

    assert first.state is PaymentState.COMPLETED
    assert second.id == first.id
    assert second.reference == first.reference
    assert second.state is PaymentState.COMPLETED
    assert biller.pay_calls == 1
    assert count(conn, "payments") == 1
    # The top-up was consumed by the hold, and the hold by the charge.
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == ELECTROCO_FEE
    assert ledger(seeded.agent_wallet, "AVAILABLE") == Decimal("1.00")


def test_pay_bill_sends_the_payment_reference_to_the_biller(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    biller = CountingElectroCo()

    payment = payments.pay_bill(conn, new_payment(seeded), biller)

    assert payment.biller_reference is not None
    assert payment.state is PaymentState.COMPLETED


def test_pay_bill_rejects_a_payment_it_cannot_fund(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL - Decimal("0.01"))
    biller = CountingElectroCo()

    payment = payments.pay_bill(conn, new_payment(seeded), biller)

    assert payment.state is PaymentState.REJECTED
    assert payment.error_code == "INSUFFICIENT_FUNDS"
    assert biller.pay_calls == 0
    assert count(conn, "ledger_entries") == 1  # only the top-up


# --- pay_bill: hard case 4 --------------------------------------------------


def test_two_payments_with_funds_for_one(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    biller = CountingElectroCo()

    first = payments.pay_bill(conn, new_payment(seeded, idempotency_key="key-a"), biller)
    second = payments.pay_bill(conn, new_payment(seeded, idempotency_key="key-b"), biller)

    assert first.state is PaymentState.COMPLETED
    assert second.state is PaymentState.REJECTED
    assert second.error_code == "INSUFFICIENT_FUNDS"
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    # The rejected payment moved no money at all, so nothing ever went below zero.
    assert (
        conn.execute(
            "SELECT count(*) FROM ledger_entries WHERE payment_id = %s", (second.id,)
        ).fetchone()[0]
        == 0
    )


def test_two_payments_racing_for_one_balance(db_url, conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}
    failures: list[BaseException] = []

    def run(key: str) -> None:
        try:
            with psycopg.connect(db_url) as connection:
                biller = CountingElectroCo()
                barrier.wait(timeout=10)
                outcomes[key] = payments.pay_bill(
                    connection, new_payment(seeded, idempotency_key=key), biller
                )
        except BaseException as error:  # noqa: BLE001 - a thread must not die silently
            failures.append(error)

    threads = [threading.Thread(target=run, args=(key,)) for key in ("key-a", "key-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert failures == []
    states = sorted(payment.state.value for payment in outcomes.values())
    assert states == ["COMPLETED", "REJECTED"]
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
