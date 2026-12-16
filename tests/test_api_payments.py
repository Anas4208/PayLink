"""The HTTP contract of /payments: create, read, history, refund, biller status.

Every one of these routes is a call into the money core, so the assertions are
about what the core did: the fee the engine chose, the state the payment is in,
and that a replayed key moves no money a second time.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from api_support import funded, idempotent, payment_body
from conftest import AMOUNT, FEE, REFERENCE, TOTAL, count, ledger_balance
from fastapi.testclient import TestClient

from src.app import app

URL = "/payments"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


# --- create -----------------------------------------------------------------


def test_create_returns_201_the_fee_and_the_state(wired, seeded, client):
    response = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))

    assert response.status_code == 201
    body = response.json()
    assert body["replayed"] is False
    payment = body["payment"]
    assert payment["state"] == "INITIATED"
    # TopUpNet is 1.5% with a 1.00 minimum: 250.00 -> 3.75 fee, 253.75 total.
    assert payment["amount"] == "250.00"
    assert payment["fee"] == str(FEE)
    assert payment["total"] == str(TOTAL)
    assert payment["currency"] == "EGP"
    assert payment["reference"].startswith("PL")


def test_the_same_key_and_body_replays_the_stored_payment(wired, seeded, client):
    first = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))
    second = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["replayed"] is True
    assert second.json()["payment"]["reference"] == first.json()["payment"]["reference"]


def test_the_same_key_with_a_different_body_is_409(wired, seeded, client):
    client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))

    response = client.post(
        URL, json=payment_body(seeded, amount="300.00"), headers=idempotent("key-1")
    )

    assert response.status_code == 409
    assert response.json()["error"] == "idempotency_conflict"


def test_a_missing_idempotency_key_is_400(wired, seeded, client):
    response = client.post(URL, json=payment_body(seeded))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_float_amount_is_refused(wired, conn, seeded, client):
    """A JSON number arrives as a float, and a float has already lost the value."""
    response = client.post(
        URL, json=payment_body(seeded, amount=250.0), headers=idempotent("key-1")
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert count(conn, "payments") == 0


# --- read -------------------------------------------------------------------


def test_read_returns_the_payment_and_money_as_a_string(wired, make_payment, client):
    make_payment()

    response = client.get(f"{URL}/{REFERENCE}")

    assert response.status_code == 200
    body = response.json()
    assert body["reference"] == REFERENCE
    assert body["state"] == "SENT_TO_BILLER"
    # A float here would mean the exact value was lost on the way out.
    assert body["amount"] == str(AMOUNT)
    assert isinstance(body["amount"], str)


def test_read_an_unknown_reference_is_404(wired, conn, client):
    response = client.get(f"{URL}/PL000000000000")

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


# --- history ----------------------------------------------------------------


def test_events_lists_the_state_changes_oldest_first(wired, conn, seeded, client):
    """The create route writes the first event, so a payment has a history at once."""
    created = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))
    payment = created.json()["payment"]

    response = client.get(f"{URL}/{payment['reference']}/events")

    assert response.status_code == 200
    events = response.json()
    assert [event["to_state"] for event in events] == ["INITIATED"]
    # The core writes the state the row was inserted in as the from_state, so the
    # first event reads INITIATED -> INITIATED; the API renders what the core wrote.
    assert events[0]["from_state"] == "INITIATED"
    assert events[0]["payment_id"] == payment["id"]
    assert events[0]["reason"] == "payment created"


def test_events_of_an_unknown_reference_is_404(wired, conn, client):
    response = client.get(f"{URL}/PL000000000000/events")

    assert response.status_code == 404


# --- refund -----------------------------------------------------------------


def test_a_refund_with_an_approver_is_paid_and_credits_the_wallet(
    wired, conn, seeded, make_payment, client
):
    make_payment(state="COMPLETED")
    before = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")

    response = client.post(
        f"{URL}/{REFERENCE}/refund",
        json={"reason": "biller overcharged", "approved_by": str(seeded.admin_id)},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "PAID"
    assert body["amount"] == str(AMOUNT)
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == before + AMOUNT


def test_a_refund_without_an_approver_moves_no_money(
    wired, conn, seeded, make_payment, client
):
    make_payment(state="COMPLETED")
    before = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")

    response = client.post(f"{URL}/{REFERENCE}/refund", json={"reason": "asked by phone"})

    assert response.status_code == 201
    assert response.json()["status"] == "REQUESTED"
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == before


def test_refunding_a_payment_that_is_not_completed_is_409(
    wired, conn, seeded, make_payment, client
):
    make_payment(state="SENT_TO_BILLER")

    response = client.post(f"{URL}/{REFERENCE}/refund", json={"reason": "too early"})

    assert response.status_code == 409
    assert response.json()["error"] == "invalid_transition"


def test_a_refund_larger_than_the_payment_is_400(wired, conn, seeded, make_payment, client):
    make_payment(state="COMPLETED")

    response = client.post(
        f"{URL}/{REFERENCE}/refund", json={"reason": "typo", "amount": "999.00"}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


# --- the biller's own view --------------------------------------------------


def test_biller_status_asks_the_payments_own_biller(wired, make_payment, client):
    make_payment()  # seeded TopUpNet, which has no record of this reference

    response = client.get(f"{URL}/{REFERENCE}/biller-status")

    assert response.status_code == 200
    body = response.json()
    assert body["biller"] == "TOPUPNET"
    assert body["outcome"] == "NOT_FOUND"
    assert body["error_code"] == "TOPUPNET_UNKNOWN_REFERENCE"


def test_a_hold_with_no_money_in_the_wallet_is_409(wired, seeded, client):
    """The create route only writes the row; the hold is what needs the balance."""
    created = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))
    reference = created.json()["payment"]["reference"]

    response = client.post(f"/ops/payments/{reference}/hold")

    assert response.status_code == 409
    assert response.json()["error"] == "insufficient_funds"
    assert "available" in response.json()["detail"]


def test_a_hold_with_money_moves_it_from_available_to_held(
    wired, conn, seeded, client
):
    funded(conn, seeded, Decimal("500.00"))
    created = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))
    reference = created.json()["payment"]["reference"]

    response = client.post(f"/ops/payments/{reference}/hold")

    assert response.status_code == 200
    assert response.json()["state"] == "FUNDS_HELD"
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == Decimal("500.00") - TOTAL
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == TOTAL


# --- approving a refund (US-30) ---------------------------------------------
#
# A refund was either approved as it was requested or never. The only way to
# approve one was to post it again with approved_by, and that was always refused
# as over-refunding: `_refunded_total` counted the REQUESTED row against the same
# cap. There was no approve route either, so the second half of US-30 did not
# exist.


def test_a_requested_refund_can_be_approved_and_pays_the_wallet(
    wired, conn, seeded, make_payment, client
):
    make_payment(state="COMPLETED")
    before = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")
    requested = client.post(f"{URL}/{REFERENCE}/refund", json={"reason": "asked by phone"})
    assert requested.status_code == 201
    refund = requested.json()
    assert refund["status"] == "REQUESTED"

    response = client.post(
        f"{URL}/{REFERENCE}/refunds/{refund['id']}/approve",
        json={"approved_by": str(seeded.admin_id), "reason": "support approved it"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "PAID"
    assert body["amount"] == str(AMOUNT)
    assert body["approved_by"] == str(seeded.admin_id)
    assert body["decided_at"] is not None
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == before + AMOUNT
    assert count(conn, "refunds") == 1


def test_a_refund_cannot_be_approved_twice(wired, conn, seeded, make_payment, client):
    make_payment(state="COMPLETED")
    before = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")
    refund_id = client.post(
        f"{URL}/{REFERENCE}/refund", json={"reason": "asked by phone"}
    ).json()["id"]
    approve = {"approved_by": str(seeded.admin_id)}
    assert client.post(f"{URL}/{REFERENCE}/refunds/{refund_id}/approve", json=approve).status_code == 200

    second = client.post(f"{URL}/{REFERENCE}/refunds/{refund_id}/approve", json=approve)

    assert second.status_code == 409
    assert second.json()["error"] == "invalid_transition"
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == before + AMOUNT


def test_a_second_refund_past_the_payment_is_still_refused(
    wired, conn, seeded, make_payment, client
):
    """The cap still holds: two requests for the same money cannot both be paid."""
    make_payment(state="COMPLETED")
    assert client.post(
        f"{URL}/{REFERENCE}/refund", json={"reason": "one"}
    ).status_code == 201

    second = client.post(f"{URL}/{REFERENCE}/refund", json={"reason": "two"})

    assert second.status_code == 400
    assert second.json()["error"] == "invalid_request"
    # The refusal says where to approve the request that is already there.
    assert "REQUESTED" in second.json()["detail"]


def test_approving_a_refund_that_does_not_exist_is_404(wired, conn, seeded, make_payment, client):
    make_payment(state="COMPLETED")

    response = client.post(
        f"{URL}/{REFERENCE}/refunds/00000000-0000-0000-0000-000000000000/approve",
        json={"approved_by": str(seeded.admin_id)},
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_an_approver_that_is_not_an_admin_is_404(wired, conn, seeded, make_payment, client):
    make_payment(state="COMPLETED")
    refund_id = client.post(
        f"{URL}/{REFERENCE}/refund", json={"reason": "asked by phone"}
    ).json()["id"]

    response = client.post(
        f"{URL}/{REFERENCE}/refunds/{refund_id}/approve",
        json={"approved_by": "00000000-0000-0000-0000-000000000000"},
    )

    assert response.status_code == 404
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
