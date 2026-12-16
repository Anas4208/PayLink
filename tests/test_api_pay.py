"""The HTTP contract of POST /payments/pay: the whole path in one call (US-10).

Create, hold, send, call the biller, settle. The biller comes from the service the
request names, never from the request itself, and the assertions are the ledger
rows and the state the core ended in.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from api_support import funded, idempotent, payment_body
from conftest import AMOUNT, count, ledger_balance
from fastapi.testclient import TestClient

from src.app import app

URL = "/payments/pay"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def test_pay_holds_sends_and_settles_a_bill_in_one_call(wired, conn, seeded, client):
    """ElectroCo accepts at once, so the payment is COMPLETED when the call returns."""
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(
        seeded, amount="250.00", service_id=seeded.electroco_service_id, account="01001234567"
    )

    response = client.post(URL, json=body, headers=idempotent("pay-1"))

    assert response.status_code == 200
    payment = response.json()
    assert payment["state"] == "COMPLETED"
    # ElectroCo's own reference prefix proves which adapter was called.
    assert payment["biller_reference"].startswith("EL-")
    assert payment["amount"] == "250.00"
    assert payment["fee"] == "2.50"
    assert payment["total"] == "252.50"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == Decimal("747.50")


def test_the_biller_comes_from_the_service_and_not_from_the_request(wired, conn, seeded, client):
    """A body that names a biller is refused, so a client cannot pick the adapter."""
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(seeded, service_id=seeded.electroco_service_id, biller="AQUACO")

    response = client.post(URL, json=body, headers=idempotent("pay-1"))

    assert response.status_code == 400
    assert response.json()["detail"][0]["field"].endswith("biller")
    assert count(conn, "payments") == 0


def test_a_wallet_with_no_money_ends_rejected_and_holds_nothing(wired, conn, seeded, client):
    response = client.post(URL, json=payment_body(seeded), headers=idempotent("pay-1"))

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "REJECTED"
    assert body["error_code"] == "INSUFFICIENT_FUNDS"
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")


def test_the_same_key_twice_pays_once(wired, conn, seeded, client):
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(seeded, service_id=seeded.electroco_service_id)

    first = client.post(URL, json=body, headers=idempotent("pay-1"))
    second = client.post(URL, json=body, headers=idempotent("pay-1"))

    assert first.status_code == second.status_code == 200
    assert first.json()["reference"] == second.json()["reference"]
    assert count(conn, "payments") == 1
    # One charge, not two: the hold was taken once.
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == (
        Decimal("1000.00") - AMOUNT - Decimal("2.50")
    )


def test_a_biller_that_does_not_answer_in_time_ends_unknown_and_keeps_the_hold(
    wired, conn, seeded, client, monkeypatch
):
    """Hard case 2 through the API: the deadline expires, so the money stays held."""
    monkeypatch.setenv("PAYLINK_ELECTROCO_MODE", "slow")
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(
        seeded, service_id=seeded.electroco_service_id, deadline_seconds=0.2
    )

    response = client.post(URL, json=body, headers=idempotent("pay-1"))

    assert response.status_code == 200
    payment = response.json()
    assert payment["state"] == "UNKNOWN"
    assert payment["error_code"] == "BILLER_TIMEOUT"
    assert payment["next_check_at"] is not None
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == AMOUNT + Decimal("2.50")


def test_pay_at_an_unknown_service_is_404(wired, conn, seeded, client):
    response = client.post(
        URL,
        json=payment_body(seeded, service_id="00000000-0000-0000-0000-000000000000"),
        headers=idempotent("pay-1"),
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_pay_without_an_idempotency_key_is_400(wired, conn, seeded, client):
    response = client.post(URL, json=payment_body(seeded))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_completed_payment_has_no_requery_clock(wired, conn, seeded, client):
    """A settled payment has nothing left to ask the biller.

    The clock was left at the value `mark_sent` set, so a COMPLETED payment read
    as "will be checked again" on the wire even though `due_payments` skips it.
    """
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(
        seeded, amount="250.00", service_id=seeded.electroco_service_id, account="01001234567"
    )

    response = client.post(URL, json=body, headers=idempotent("pay-1"))

    assert response.status_code == 200
    payment = response.json()
    assert payment["state"] == "COMPLETED"
    assert payment["next_check_at"] is None
