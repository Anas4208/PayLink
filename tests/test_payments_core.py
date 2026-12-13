"""The money-core rules behind the callback and the payment reference.

Hard case 6, the duplicate callback, is the one that must go green: the same
event_id delivered twice charges once and changes nothing the second time.
"""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from conftest import (
    AMOUNT,
    FEE,
    REFERENCE,
    TOTAL,
    count,
    create_test_payment,
    event_states,
    payment_state,
)
from psycopg.types.json import Jsonb

from src.billers.models import BillerOutcome, CallbackEvent
from src.core import payments
from src.core.errors import (
    IdempotencyConflict,
    NotFoundError,
    ReferenceExhausted,
)
from src.core.fees import FeeRuleError
from src.core.types import NewPayment, PaymentState

REFERENCE_SHAPE = re.compile(r"PL[0-9A-F]{12}")
COMMISSION = Decimal("1.50")  # 40% of the 3.75 fee

# The status string the biller puts in the body for each outcome.
STATUS_FOR = {
    BillerOutcome.ACCEPTED: "SUCCESS",
    BillerOutcome.REJECTED: "FAILED",
    BillerOutcome.PENDING: "PENDING",
}


def callback_event(
    *,
    event_id: str = "CB-F093C93015",
    outcome: BillerOutcome = BillerOutcome.ACCEPTED,
    amount: Decimal = AMOUNT,
    reference: str = REFERENCE,
    biller_reference: str = "TU-F093C93015",
    payload: dict | None = None,
) -> CallbackEvent:
    return CallbackEvent(
        biller="TOPUPNET",
        reference=reference,
        biller_reference=biller_reference,
        outcome=outcome,
        amount=amount,
        event_id=event_id,
        payload={"status": STATUS_FOR[outcome]} if payload is None else payload,
    )


def new_payment(seeded, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": seeded.service_id,
        "amount": AMOUNT,
        "account": "01001234567",
        "idempotency_key": "3f6a1e0c-8a4b-4b0e-9a3d-5c1f2b7d9e10",
        "request_hash": "sha256-of-the-request-body",
    }
    fields.update(overrides)
    return NewPayment(**fields)


# --- the payment reference --------------------------------------------------


def test_create_payment_stores_a_reference_of_the_specified_shape(conn, seeded):
    result = payments.create_payment(conn, new_payment(seeded))

    assert result.replayed is False
    assert REFERENCE_SHAPE.fullmatch(result.payment.reference)
    assert result.payment.reference == conn.execute(
        "SELECT reference FROM payments WHERE id = %s", (result.payment.id,)
    ).fetchone()[0]
    assert result.payment.state is PaymentState.INITIATED


def test_create_payment_computes_the_fee_and_the_total(conn, seeded):
    result = payments.create_payment(conn, new_payment(seeded))

    assert result.payment.fee == FEE
    assert result.payment.total == TOTAL


def test_create_payment_replays_the_same_key_and_body(conn, seeded):
    cmd = new_payment(seeded)
    first = payments.create_payment(conn, cmd)
    second = payments.create_payment(conn, cmd)

    assert second.replayed is True
    assert second.payment.id == first.payment.id
    assert second.payment.reference == first.payment.reference
    assert count(conn, "payments") == 1


def test_create_payment_refuses_the_same_key_with_a_different_body(conn, seeded):
    payments.create_payment(conn, new_payment(seeded))

    with pytest.raises(IdempotencyConflict):
        payments.create_payment(conn, new_payment(seeded, request_hash="another-body"))


def test_create_payment_retries_a_reference_collision(conn, seeded, monkeypatch):
    create_test_payment(conn, seeded, reference=REFERENCE)
    generated = iter([REFERENCE, "PL000000000001"])
    monkeypatch.setattr(payments, "_new_reference", lambda: next(generated))

    result = payments.create_payment(conn, new_payment(seeded))

    assert result.payment.reference == "PL000000000001"
    assert count(conn, "payments") == 2


def test_create_payment_fails_loudly_after_three_collisions(conn, seeded, monkeypatch):
    create_test_payment(conn, seeded, reference=REFERENCE)
    monkeypatch.setattr(payments, "_new_reference", lambda: REFERENCE)

    with pytest.raises(ReferenceExhausted):
        payments.create_payment(conn, new_payment(seeded))

    assert count(conn, "payments") == 1


# --- SUCCESS: the hold becomes the charge -----------------------------------


def test_callback_completes_a_payment_sent_to_the_biller(conn, seeded, make_payment, ledger):
    payment_id = make_payment()

    result = payments.record_callback(conn, callback_event())

    assert result.duplicate is False
    assert result.applied is True
    assert result.payment is not None
    assert result.payment.id == payment_id
    assert payment_state(conn, payment_id) == PaymentState.COMPLETED.value
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "AVAILABLE") == -TOTAL
    assert ledger(seeded.platform_wallet, "AVAILABLE") == FEE
    assert ledger(seeded.agent_wallet, "AVAILABLE") == COMMISSION


def test_callback_completes_a_payment_whose_outcome_was_unknown(conn, seeded, make_payment, ledger):
    payment_id = make_payment(state="UNKNOWN")

    result = payments.record_callback(conn, callback_event())

    assert result.applied is True
    assert payment_state(conn, payment_id) == PaymentState.COMPLETED.value
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == FEE
    assert ledger(seeded.agent_wallet, "AVAILABLE") == COMMISSION


def test_callback_without_an_agent_writes_no_commission(conn, seeded, make_payment, ledger):
    make_payment(with_agent=False)

    payments.record_callback(conn, callback_event())

    assert ledger(seeded.agent_wallet, "AVAILABLE") == Decimal("0.00")


def test_callback_stores_the_event_it_processed(conn, make_payment):
    payment_id = make_payment()

    payments.record_callback(conn, callback_event())

    row = conn.execute(
        "SELECT biller, event_id, payment_id, outcome, amount, payload "
        "FROM processed_callbacks"
    ).fetchone()
    assert row[0] == "TOPUPNET"
    assert row[1] == "CB-F093C93015"
    assert row[2] == payment_id
    assert row[3] == "ACCEPTED"
    assert row[4] == AMOUNT
    assert row[5] == {"status": "SUCCESS"}


# --- hard case 6: the duplicate callback ------------------------------------


def test_duplicate_callback_charges_once_and_changes_nothing(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    payments.record_callback(conn, callback_event())
    entries = count(conn, "ledger_entries")
    available = ledger(seeded.customer_wallet, "AVAILABLE")
    held = ledger(seeded.customer_wallet, "HELD")

    second = payments.record_callback(conn, callback_event())

    assert second.duplicate is True
    assert second.applied is False
    assert count(conn, "processed_callbacks") == 1
    assert count(conn, "ledger_entries") == entries
    assert ledger(seeded.customer_wallet, "AVAILABLE") == available
    assert ledger(seeded.customer_wallet, "HELD") == held
    assert payment_state(conn, payment_id) == PaymentState.COMPLETED.value
    assert event_states(conn, payment_id).count("COMPLETED") == 1


def test_duplicate_event_id_with_a_different_body_is_still_a_duplicate(conn, make_payment):
    make_payment()
    payments.record_callback(conn, callback_event())
    stored = conn.execute("SELECT payload FROM processed_callbacks").fetchone()[0]

    second = payments.record_callback(
        conn, callback_event(amount=Decimal("999.00"), payload={"status": "SUCCESS", "retry": 2})
    )

    assert second.duplicate is True
    assert count(conn, "processed_callbacks") == 1
    assert conn.execute("SELECT payload FROM processed_callbacks").fetchone()[0] == stored


# --- FAILED: the only automatic release -------------------------------------


def test_failed_callback_releases_the_hold_and_refunds(conn, seeded, make_payment, ledger):
    payment_id = make_payment()

    result = payments.record_callback(
        conn,
        callback_event(outcome=BillerOutcome.REJECTED, event_id="CB-FAILED0001"),
    )

    assert result.applied is True
    assert payment_state(conn, payment_id) == PaymentState.REFUNDED.value
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == Decimal("0.00")
    states = event_states(conn, payment_id)
    assert "FAILED" in states
    assert "REFUNDED" in states


# --- PENDING: nothing moves --------------------------------------------------


def test_pending_callback_leaves_the_payment_waiting(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    entries = count(conn, "ledger_entries")

    result = payments.record_callback(
        conn,
        callback_event(outcome=BillerOutcome.PENDING, event_id="CB-PENDING001"),
    )

    assert result.duplicate is False
    assert result.applied is True
    assert payment_state(conn, payment_id) == PaymentState.SENT_TO_BILLER.value
    assert count(conn, "ledger_entries") == entries
    assert ledger(seeded.customer_wallet, "HELD") == TOTAL


# --- a terminal payment never moves again -----------------------------------


def test_success_on_a_completed_payment_is_stored_but_not_applied(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    payments.record_callback(conn, callback_event())
    entries = count(conn, "ledger_entries")

    again = payments.record_callback(conn, callback_event(event_id="CB-RETRY00001"))

    assert again.duplicate is False
    assert again.applied is False
    assert again.reason == "conflict"
    assert payment_state(conn, payment_id) == PaymentState.COMPLETED.value
    assert count(conn, "ledger_entries") == entries
    assert ledger(seeded.customer_wallet, "AVAILABLE") == -TOTAL
    stored = conn.execute(
        "SELECT payload FROM processed_callbacks WHERE event_id = 'CB-RETRY00001'"
    ).fetchone()[0]
    assert stored["applied"] is False
    assert stored["reason"] == "conflict"


def test_success_on_a_refunded_payment_does_not_recharge(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    payments.record_callback(
        conn, callback_event(outcome=BillerOutcome.REJECTED, event_id="CB-FAILED0001")
    )

    again = payments.record_callback(conn, callback_event(event_id="CB-LATE000001"))

    assert again.applied is False
    assert again.reason == "conflict"
    assert payment_state(conn, payment_id) == PaymentState.REFUNDED.value
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")


def test_success_on_a_payment_still_initiated_is_a_conflict(conn, seeded, make_payment):
    payment_id = make_payment(state="INITIATED")

    result = payments.record_callback(conn, callback_event())

    assert result.applied is False
    assert result.reason == "conflict"
    assert payment_state(conn, payment_id) == PaymentState.INITIATED.value


# --- amount mismatch --------------------------------------------------------


def test_amount_mismatch_is_stored_and_nothing_moves(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    entries = count(conn, "ledger_entries")

    result = payments.record_callback(conn, callback_event(amount=Decimal("251.00")))

    assert result.duplicate is False
    assert result.applied is False
    assert result.reason == "amount_mismatch"
    assert payment_state(conn, payment_id) == PaymentState.SENT_TO_BILLER.value
    assert count(conn, "ledger_entries") == entries
    assert ledger(seeded.customer_wallet, "HELD") == TOTAL
    stored = conn.execute(
        "SELECT outcome, amount, payload FROM processed_callbacks"
    ).fetchone()
    assert stored[0] == "ACCEPTED"
    assert stored[1] == Decimal("251.00")
    assert stored[2]["reason"] == "amount_mismatch"


# --- a reference we do not know ---------------------------------------------


def test_unknown_reference_keeps_the_row_and_raises_not_found(conn):
    with pytest.raises(NotFoundError):
        payments.record_callback(conn, callback_event(reference="PL0000000000FF"))

    row = conn.execute(
        "SELECT payment_id, outcome, payload FROM processed_callbacks"
    ).fetchone()
    assert row is not None
    assert row[0] is None
    assert row[2]["applied"] is False
    assert row[2]["reason"] == "unknown_reference"


# --- the biller's own reference ---------------------------------------------


def test_a_stored_biller_reference_is_never_overwritten(conn, seeded, make_payment):
    payment_id = make_payment()
    payments.record_callback(
        conn, callback_event(outcome=BillerOutcome.PENDING, event_id="CB-PENDING001")
    )

    payments.record_callback(
        conn,
        callback_event(
            outcome=BillerOutcome.PENDING,
            event_id="CB-PENDING002",
            biller_reference="TU-FFFFFFFF",
        ),
    )

    assert conn.execute(
        "SELECT biller_reference FROM payments WHERE id = %s", (payment_id,)
    ).fetchone()[0] == "TU-F093C93015"


# --- the fee comes from the fee engine, not a second copy of the rules ------


def test_create_payment_charges_zero_inside_a_promo_that_started_before_the_rule(
    conn, seeded
):
    # The promotion row was written a day ago, so a "latest row wins" query picks
    # the standing 3.00 rule written after it. The promotion still covers today,
    # so the payment carries no fee.
    conn.execute(
        "UPDATE fee_rules SET effective_from = CURRENT_DATE - 365 WHERE service_id = %s",
        (seeded.service_id,),
    )
    conn.execute(
        "INSERT INTO fee_rules (service_id, kind, params, promo_start, promo_end, "
        "effective_from, created_at) VALUES (%s, 'FIXED', %s, CURRENT_DATE - 30, "
        "CURRENT_DATE + 1, CURRENT_DATE - 30, now() - interval '1 day')",
        (seeded.service_id, Jsonb({"fee": "2.50"})),
    )
    conn.execute(
        "INSERT INTO fee_rules (service_id, kind, params, effective_from) "
        "VALUES (%s, 'FIXED', %s, CURRENT_DATE - 1)",
        (seeded.service_id, Jsonb({"fee": "3.00"})),
    )

    result = payments.create_payment(conn, new_payment(seeded))

    assert result.payment.fee == Decimal("0.00")
    assert result.payment.total == AMOUNT


def test_create_payment_reads_the_effective_start_not_the_row_creation_order(
    conn, seeded
):
    # Written last but effective earlier, so it does not win: 2.50 applies, not
    # the 4.00 row that a "latest row wins" query would have picked.
    conn.execute(
        "UPDATE fee_rules SET effective_from = CURRENT_DATE - 365 WHERE service_id = %s",
        (seeded.service_id,),
    )
    conn.execute(
        "INSERT INTO fee_rules (service_id, kind, params, effective_from) "
        "VALUES (%s, 'FIXED', %s, CURRENT_DATE - 1)",
        (seeded.service_id, Jsonb({"fee": "2.50"})),
    )
    conn.execute(
        "INSERT INTO fee_rules (service_id, kind, params, effective_from) "
        "VALUES (%s, 'FIXED', %s, CURRENT_DATE - 5)",
        (seeded.service_id, Jsonb({"fee": "4.00"})),
    )

    result = payments.create_payment(conn, new_payment(seeded))

    assert result.payment.fee == Decimal("2.50")


def test_create_payment_refuses_a_service_with_no_fee_rule(conn, seeded):
    # A missing rule is a configuration fault. Charging 0.00 for it would
    # under-collect silently, which is what the inline lookup used to do.
    conn.execute("DELETE FROM fee_rules WHERE service_id = %s", (seeded.service_id,))

    with pytest.raises(FeeRuleError, match="no fee rule"):
        payments.create_payment(conn, new_payment(seeded))
