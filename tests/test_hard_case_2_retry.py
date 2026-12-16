"""Hard case 2, the half that was inert: the retry has to reach the same biller.

Brief section 2.6: a payment with no answer is re-queried at 1, 5 and 15 minutes.
Section 2.5 says the money stays held until one of those answers settles it.

Both tests go through the HTTP API twice - one request makes the payment, a
second one runs the reconciliation pass - so each request builds its own adapter,
which is how the running stack behaves and how the defect showed itself: the
retry asked a biller that had never seen the payment, got NOT_FOUND, and the
payment could never leave Unknown.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from api_support import funded, idempotent, payment_body
from conftest import ELECTROCO_FEE, ELECTROCO_TOTAL, event_states
from fastapi.testclient import TestClient

from src.app import app

PAY = "/payments/pay"
POLL = "/reconciliation/poll"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def slow_electroco(monkeypatch, mode: str = "slow") -> None:
    """ElectroCo takes five seconds; the payment gives it fifty milliseconds."""
    monkeypatch.setenv("PAYLINK_ELECTROCO_MODE", mode)
    monkeypatch.setenv("PAYLINK_ELECTROCO_SLOW_SECONDS", "5")


def make_due(conn, reference: str) -> None:
    """The first rung is a minute away and a pass only takes what is due."""
    conn.execute(
        "UPDATE payments SET next_check_at = now() - interval '1 second' WHERE reference = %s",
        (reference,),
    )


def test_the_first_retry_settles_a_payment_the_slow_biller_accepted(
    wired, conn, seeded, client, monkeypatch, ledger
):
    slow_electroco(monkeypatch)
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(
        seeded,
        service_id=seeded.electroco_service_id,
        account="EL-100010",
        deadline_seconds=0.05,
    )

    paid = client.post(PAY, json=body, headers=idempotent("case2-accepted"))

    assert paid.status_code == 200
    assert paid.json()["state"] == "UNKNOWN"
    assert paid.json()["error_code"] == "BILLER_TIMEOUT"
    reference = paid.json()["reference"]
    payment_id = paid.json()["id"]
    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL

    make_due(conn, reference)
    poll = client.post(POLL, json={"limit": 10})

    assert poll.status_code == 200
    assert poll.json()["completed"] == 1
    settled = client.get(f"/payments/{reference}").json()
    assert settled["state"] == "COMPLETED"
    assert settled["check_attempts"] == 1, "the retry ladder did not advance"
    assert settled["biller_reference"].startswith("EL-")
    assert event_states(conn, payment_id)[-1] == "COMPLETED"
    # The money: the hold became the charge, and the fee went to the platform.
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("1000.00") - ELECTROCO_TOTAL
    assert ledger(seeded.platform_wallet, "AVAILABLE") == ELECTROCO_FEE


def test_the_first_retry_fails_a_payment_the_biller_refuses(
    wired, conn, seeded, client, monkeypatch, ledger
):
    """The same timeout, and the answer the biller has for us is a refusal."""
    slow_electroco(monkeypatch, mode="slow_refuse")
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(
        seeded,
        service_id=seeded.electroco_service_id,
        account="EL-100010",
        deadline_seconds=0.05,
    )

    paid = client.post(PAY, json=body, headers=idempotent("case2-refused"))

    assert paid.json()["state"] == "UNKNOWN"
    reference = paid.json()["reference"]
    payment_id = paid.json()["id"]
    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL

    make_due(conn, reference)
    poll = client.post(POLL, json={"limit": 10})

    assert poll.json()["failed"] == 1
    settled = client.get(f"/payments/{reference}").json()
    # A definite refusal releases the hold and fails the payment; the core then
    # records the money back to the customer, so the last state is REFUNDED.
    assert settled["state"] == "REFUNDED"
    assert settled["error_code"] == "ELECTROCO_METER_BLOCKED"
    assert "FAILED" in event_states(conn, payment_id)
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("1000.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == Decimal("0.00")


def test_a_retry_that_finds_nothing_still_leaves_the_payment_unknown(
    wired, conn, seeded, client, monkeypatch, ledger
):
    """NOT_FOUND is not an answer: the money stays held and the clock moves on."""
    slow_electroco(monkeypatch, mode="slow")
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(
        seeded,
        service_id=seeded.electroco_service_id,
        account="EL-100010",
        deadline_seconds=0.05,
    )
    paid = client.post(PAY, json=body, headers=idempotent("case2-unknown"))
    reference = paid.json()["reference"]

    # A biller that answers about a reference it was never asked about.
    from src.billers.registry import biller_state

    biller_state().clear()
    make_due(conn, reference)
    poll = client.post(POLL, json={"limit": 10})

    assert poll.json()["completed"] == 0
    settled = client.get(f"/payments/{reference}").json()
    assert settled["state"] == "UNKNOWN"
    assert settled["check_attempts"] == 1
    assert ledger(seeded.customer_wallet, "HELD") == ELECTROCO_TOTAL
