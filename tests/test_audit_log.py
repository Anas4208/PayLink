"""FR-25: every money movement leaves an audit record with who, when and why.

US-25 asks for a record for every money movement and admin action, and NFR-5
measures it as "100% of money movements have an audit record", checked by "a
test comparing ledger entries to audit records". That comparison is the first
test below: if a row lands in ledger_entries and no audit row lands beside it,
the trail has a hole.

The money movements in this system are ledger entries. They are written from one
function (payments._ledger_entry), so the audit write lives there too: one choke
point, and no money movement that can skip it. Rows that a test writes with raw
SQL are not money movements of the product, which is why the tests here fund a
wallet through ``top_up_card`` rather than through the conftest helper.

"Who" is weak here and the tests say so out loud: the API has no authentication
(docs/api-gaps.md, gap 1), so every caller id arrives in a request body. The
actor on a row is therefore a claim. The ``authenticated`` column records that
difference rather than hiding it.
"""

from __future__ import annotations

from decimal import Decimal

import psycopg
import pytest
from conftest import count, create_test_payment

from src.billers.models import BillerOutcome, PaymentResult
from src.core import audit
from src.core.payments import (
    apply_biller_outcome,
    hold_funds,
    mark_sent,
    top_up_card,
)


def accepted(reference: str, amount: Decimal) -> PaymentResult:
    return PaymentResult(
        biller="TOPUPNET",
        reference=reference,
        outcome=BillerOutcome.ACCEPTED,
        amount=amount,
        biller_reference="TU-0000000001",
    )


def refused(reference: str, amount: Decimal, reason: str) -> PaymentResult:
    return PaymentResult(
        biller="TOPUPNET",
        reference=reference,
        outcome=BillerOutcome.REJECTED,
        amount=amount,
        error_code="METER_CLOSED",
        error_message=reason,
    )


def audit_rows(conn) -> list[dict]:
    """Every audit row, oldest first, as dictionaries a test can read by name."""
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT actor_type, actor_id, authenticated, action, entity_type, "
            "entity_id, before_state, after_state, reason, at "
            "FROM audit_log ORDER BY at, action"
        )
        columns = [column.name for column in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def ledger_rows(conn) -> int:
    return count(conn, "ledger_entries")


# --- the NFR's own test -----------------------------------------------------


def test_every_ledger_entry_has_exactly_one_audit_row(conn, seeded):
    """NFR-5: 100% of money movements have an audit record.

    A whole payment: a top-up in, a hold, a send, and the biller's acceptance
    that turns the hold into a charge, a fee and an agent commission. Six money
    movements, and six audit rows with them.
    """
    top_up_card(conn, seeded.customer_wallet, Decimal("500.00"), reason="funding")
    payment_id = create_test_payment(conn, seeded, state="INITIATED")
    hold_funds(conn, payment_id)
    mark_sent(conn, payment_id)
    with conn.transaction():
        apply_biller_outcome(
            conn, payment_id, accepted("PL7F3A9C2E4B18", Decimal("250.00"))
        )

    movements = ledger_rows(conn)
    recorded = [row for row in audit_rows(conn) if row["entity_type"] == "LEDGER_ENTRY"]

    assert movements == 6  # top-up, the two hold rows, charge, fee, commission
    assert len(recorded) == movements


def test_a_top_up_writes_one_audit_row_that_names_the_movement(conn, seeded):
    """One ledger entry, one audit row, and the row says what happened."""
    top_up_card(conn, seeded.customer_wallet, Decimal("100.00"), reason="card top-up")

    rows = audit_rows(conn)

    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "LEDGER_TOPUP_CARD"
    assert row["entity_type"] == "LEDGER_ENTRY"
    assert row["reason"] == "card top-up"
    assert row["at"] is not None
    assert row["before_state"] == {"bucket": "AVAILABLE", "balance": "0.00"}
    assert row["after_state"] == {"bucket": "AVAILABLE", "balance": "100.00"}


def test_the_audit_row_records_the_actor_the_caller_claimed_to_be(conn, seeded):
    """The caller id in the request body is what gets written down."""
    top_up_card(
        conn,
        seeded.customer_wallet,
        Decimal("100.00"),
        reason="card top-up",
        actor=audit.Actor.customer(seeded.customer_id),
    )

    row = audit_rows(conn)[0]

    assert row["actor_type"] == "CUSTOMER"
    assert row["actor_id"] == str(seeded.customer_id)


def test_an_actor_is_recorded_as_a_claim_and_not_as_a_proof(conn, seeded):
    """Gap 1: nothing authenticates a caller, so no row may say it was proved."""
    top_up_card(conn, seeded.customer_wallet, Decimal("10.00"))

    row = audit_rows(conn)[0]

    assert row["authenticated"] is False


def test_a_money_movement_without_an_audit_row_does_not_happen(conn, seeded):
    """The audit write is in the money's own transaction, so it cannot be skipped.

    With the audit table out of reach the top-up must fail and leave no ledger
    row behind: money that cannot be recorded does not move.
    """
    with pytest.raises(psycopg.errors.UndefinedTable):
        with conn.transaction():
            conn.execute("ALTER TABLE audit_log RENAME TO audit_log_out_of_reach")
            top_up_card(conn, seeded.customer_wallet, Decimal("100.00"))

    assert ledger_rows(conn) == 0


# --- the log is append-only -------------------------------------------------


def test_an_audit_row_cannot_be_changed_or_deleted(conn, seeded):
    """US-25: the record cannot be edited through the API, and not through SQL either."""
    top_up_card(conn, seeded.customer_wallet, Decimal("100.00"))

    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("UPDATE audit_log SET reason = 'something else'")
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("DELETE FROM audit_log")

    assert len(audit_rows(conn)) == 1


# --- the payment states that matter ----------------------------------------


def test_a_refused_payment_is_audited_with_the_reason_the_biller_gave(conn, seeded):
    """A release writes two ledger rows, and both keep the biller's reason."""
    payment_id = create_test_payment(conn, seeded, state="SENT_TO_BILLER")

    with conn.transaction():
        apply_biller_outcome(
            conn,
            payment_id,
            refused("PL7F3A9C2E4B18", Decimal("250.00"), "the meter is closed"),
        )

    rows = audit_rows(conn)

    assert [row["action"] for row in rows] == ["LEDGER_HOLD_RELEASE", "LEDGER_HOLD_RELEASE"]
    assert {row["reason"] for row in rows} == {"the meter is closed"}
