"""The HTTP contract of /ops/payments: one route per step of the state machine.

These routes exist so support can run a single step of a payment's life without
touching the database by hand. Each assertion is about the state the core moved
to and the ledger rows it wrote, not about the JSON alone.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from conftest import AMOUNT, FEE, REFERENCE, TOTAL, ledger_balance, payment_state
from fastapi.testclient import TestClient

from src.app import app
from src.core.fees import commission_for

URL = "/ops/payments"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def test_hold_takes_the_total_out_of_available(wired, conn, seeded, make_payment, client):
    make_payment(state="INITIATED")
    conn.execute(
        "INSERT INTO ledger_entries (wallet_id, entry_type, bucket, amount, reason) "
        "VALUES (%s, 'TOPUP_CARD', 'AVAILABLE', %s, 'test top-up')",
        (seeded.customer_wallet, Decimal("500.00")),
    )

    response = client.post(f"{URL}/{REFERENCE}/hold")

    assert response.status_code == 200
    assert response.json()["state"] == "FUNDS_HELD"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == TOTAL


def test_send_starts_the_requery_clock(wired, conn, make_payment, client):
    make_payment(state="FUNDS_HELD")

    response = client.post(f"{URL}/{REFERENCE}/send")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "SENT_TO_BILLER"
    # A biller that never answers must not hold the money unattended (FR-13).
    assert body["next_check_at"] is not None
    assert body["check_attempts"] == 0


def test_reject_moves_an_unsent_payment_to_rejected(wired, conn, make_payment, client):
    make_payment(state="INITIATED")

    response = client.post(
        f"{URL}/{REFERENCE}/reject",
        json={"reason": "velocity rule", "error_code": "VELOCITY"},
    )

    assert response.status_code == 200
    assert response.json()["state"] == "REJECTED"
    assert response.json()["error_code"] == "VELOCITY"


def test_release_gives_a_held_payment_back(wired, conn, seeded, make_payment, client):
    make_payment(state="SENT_TO_BILLER")

    response = client.post(
        f"{URL}/{REFERENCE}/release", json={"reason": "the biller refused it"}
    )

    assert response.status_code == 200
    assert response.json()["state"] == "REFUNDED"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")


def test_release_of_a_payment_that_never_sent_is_409(wired, conn, make_payment, client):
    make_payment(state="INITIATED")

    response = client.post(f"{URL}/{REFERENCE}/release", json={"reason": "too early"})

    assert response.status_code == 409
    assert response.json()["error"] == "invalid_transition"


def test_outcome_accepted_completes_and_pays_the_fee_and_the_commission(
    wired, conn, seeded, make_payment, client
):
    make_payment(state="SENT_TO_BILLER")

    response = client.post(
        f"{URL}/{REFERENCE}/outcome",
        json={"outcome": "ACCEPTED", "amount": str(AMOUNT), "biller_reference": "TU-1"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "COMPLETED"
    assert body["biller_reference"] == "TU-1"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger_balance(conn, seeded.platform_wallet, "AVAILABLE") == FEE
    assert ledger_balance(conn, seeded.agent_wallet, "AVAILABLE") == commission_for(FEE)


def test_outcome_rejected_fails_and_refunds_the_customer(wired, conn, seeded, make_payment, client):
    make_payment(state="SENT_TO_BILLER")

    response = client.post(
        f"{URL}/{REFERENCE}/outcome",
        json={"outcome": "REJECTED", "amount": str(AMOUNT), "error_code": "METER_CLOSED"},
    )

    assert response.status_code == 200
    assert response.json()["state"] == "REFUNDED"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")


def test_outcome_unknown_keeps_the_hold(wired, conn, seeded, make_payment, client):
    make_payment(state="SENT_TO_BILLER")

    response = client.post(
        f"{URL}/{REFERENCE}/outcome",
        json={"outcome": "NOT_FOUND", "amount": str(AMOUNT), "error_code": "NO_RECORD"},
    )

    assert response.status_code == 200
    assert response.json()["state"] == "UNKNOWN"
    # UNKNOWN is not an answer: the money stays held until something settles it.
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == TOTAL


def test_an_outcome_that_does_not_fit_the_state_is_409(wired, conn, make_payment, client):
    make_payment(state="COMPLETED")

    response = client.post(
        f"{URL}/{REFERENCE}/outcome", json={"outcome": "ACCEPTED", "amount": str(AMOUNT)}
    )

    assert response.status_code == 409
    assert response.json()["error"] == "invalid_transition"


def test_an_unknown_outcome_word_is_400(wired, conn, make_payment, client):
    make_payment(state="SENT_TO_BILLER")

    response = client.post(
        f"{URL}/{REFERENCE}/outcome", json={"outcome": "MAYBE", "amount": str(AMOUNT)}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_the_row_behind_the_answer_really_moved(wired, conn, make_payment, client):
    """The JSON is the core's own row, not a copy the route assembled."""
    payment_id = make_payment(state="SENT_TO_BILLER")

    client.post(f"{URL}/{REFERENCE}/release", json={"reason": "the biller refused it"})

    assert payment_state(conn, payment_id) == "REFUNDED"


def test_an_outcome_whose_amount_is_not_the_payments_is_refused(
    wired, conn, seeded, make_payment, client
):
    """The callback path refuses a mismatched amount; so must this one.

    Before: the body's amount was used as it arrived, so a biller answer for 1.00
    settled a 250.00 payment and charged the wallet the amount nobody verified.
    """
    payment_id = make_payment(state="SENT_TO_BILLER")
    held = ledger_balance(conn, seeded.customer_wallet, "HELD")

    response = client.post(
        f"{URL}/{REFERENCE}/outcome",
        json={"outcome": "ACCEPTED", "amount": "1.00", "biller_reference": "EL-1"},
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"] == "amount_mismatch"
    assert payment_state(conn, payment_id) == "SENT_TO_BILLER"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == held
    # Nothing was charged and no fee landed: the hold is untouched.
    assert ledger_balance(conn, seeded.platform_wallet, "AVAILABLE") == Decimal("0.00")


def test_an_outcome_whose_amount_matches_is_applied(wired, conn, seeded, make_payment, client):
    payment_id = make_payment(state="SENT_TO_BILLER")

    response = client.post(
        f"{URL}/{REFERENCE}/outcome",
        json={"outcome": "ACCEPTED", "amount": str(AMOUNT), "biller_reference": "EL-1"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["state"] == "COMPLETED"
    assert payment_state(conn, payment_id) == "COMPLETED"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")
