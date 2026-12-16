"""FR-21 and US-23 over HTTP: support blocks an account, and the block is real.

US-23: "given a blocked account, when the customer tries to pay, then the payment
is Rejected as blocked; given support unblocks the account, then payments are
allowed again and the action is audited". The routes are the admin surface's, in
the same shape as the ones that disable a biller or change a limit: a POST with
the actor and the reason in the body, one audit row per action.

What the block means is decided in src/core (accounts.block_account and the first
rule of the fraud chain); these tests are about the route, the answer a client
gets, and the audit row a reviewer reads.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from api_support import funded, idempotent, payment_body
from conftest import count
from fastapi.testclient import TestClient

from src.app import app

BLOCK = "/admin/customers/{customer_id}/block"
UNBLOCK = "/admin/customers/{customer_id}/unblock"
PAY = "/payments"
PAY_END_TO_END = "/payments/pay"
AUDIT = "/admin/audit"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def block(client, seeded, **body):
    """One block request, with the actor and reason a support agent would send."""
    payload = {"actor_id": "support-17", "reason": "three chargebacks in a week"}
    payload.update(body)
    return client.post(BLOCK.format(customer_id=seeded.customer_id), json=payload)


def unblock(client, seeded, **body):
    payload = {"actor_id": "support-17", "reason": "the customer sent the receipts"}
    payload.update(body)
    return client.post(UNBLOCK.format(customer_id=seeded.customer_id), json=payload)


def audit_rows(client, seeded):
    response = client.get(
        AUDIT, params={"entity_type": "CUSTOMER", "entity_id": str(seeded.customer_id)}
    )
    assert response.status_code == 200
    return response.json()


# --- blocking ---------------------------------------------------------------


def test_support_blocks_an_account_and_the_answer_says_so(wired, conn, seeded, client):
    response = block(client, seeded)

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(seeded.customer_id)
    assert body["blocked"] is True
    assert body["blocked_until"] is None, "support's block has no end date"


def test_a_blocked_account_cannot_pay(wired, conn, seeded, client):
    block(client, seeded)

    response = client.post(PAY, json=payment_body(seeded), headers=idempotent("key-1"))

    assert response.status_code == 409
    assert response.json()["error"] == "account_blocked"
    assert "blocked" in response.json()["detail"]
    assert count(conn, "payments") == 0


def test_the_block_is_audited_with_who_and_why(wired, conn, seeded, client):
    """FR-25 and US-23: the action is recorded, with the state before and after."""
    block(client, seeded)

    rows = audit_rows(client, seeded)

    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "CUSTOMER_BLOCKED"
    assert row["actor_type"] == "ADMIN"
    assert row["actor_id"] == "support-17"
    assert row["authenticated"] is False, "no caller is authenticated yet (gap 1)"
    assert row["reason"] == "three chargebacks in a week"
    assert row["before_state"] == {"blocked": False, "blocked_until": None}
    assert row["after_state"] == {"blocked": True, "blocked_until": None}


def test_blocking_the_same_account_twice_writes_one_audit_row(wired, conn, seeded, client):
    block(client, seeded)
    second = block(client, seeded)

    assert second.status_code == 200
    assert len(audit_rows(client, seeded)) == 1


def test_blocking_an_account_that_does_not_exist_is_404(wired, conn, seeded, client):
    response = client.post(
        BLOCK.format(customer_id="00000000-0000-0000-0000-000000000000"),
        json={"actor_id": "support-17"},
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_block_without_an_actor_is_refused(wired, conn, seeded, client):
    """Every admin write names who asked, even though nothing proves it (gap 1)."""
    response = client.post(
        BLOCK.format(customer_id=seeded.customer_id), json={"reason": "no actor"}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert count(conn, "audit_log") == 0


# --- unblocking -------------------------------------------------------------


def test_unblocking_lets_the_account_pay_again(wired, conn, seeded, client):
    block(client, seeded)
    response = unblock(client, seeded)

    assert response.status_code == 200
    assert response.json()["blocked"] is False
    assert response.json()["blocked_until"] is None

    paid = client.post(PAY, json=payment_body(seeded), headers=idempotent("key-1"))

    assert paid.status_code == 201
    assert paid.json()["payment"]["state"] == "INITIATED"


def test_the_unblock_is_audited_after_the_block(wired, conn, seeded, client):
    block(client, seeded)
    unblock(client, seeded)

    rows = audit_rows(client, seeded)

    assert [row["action"] for row in rows] == ["CUSTOMER_UNBLOCKED", "CUSTOMER_BLOCKED"]
    assert rows[0]["actor_id"] == "support-17"
    assert rows[0]["reason"] == "the customer sent the receipts"
    assert rows[0]["before_state"] == {"blocked": True, "blocked_until": None}
    assert rows[0]["after_state"] == {"blocked": False, "blocked_until": None}


def test_unblocking_an_account_that_was_never_blocked_writes_no_audit_row(
    wired, conn, seeded, client
):
    response = unblock(client, seeded)

    assert response.status_code == 200
    assert response.json()["blocked"] is False
    assert audit_rows(client, seeded) == []


def test_unblocking_also_clears_a_timed_block(wired, conn, seeded, client):
    """A velocity block is ten minutes long, but support can end it early.

    A customer who rings up because the app refused them should not be told to
    wait: the timed block and support's switch are cleared together, so
    "unblocked" means the next payment goes through.
    """
    conn.execute(
        "UPDATE customers SET blocked_until = now() + interval '10 minutes' "
        "WHERE id = %s",
        (seeded.customer_id,),
    )
    assert (
        client.post(PAY, json=payment_body(seeded), headers=idempotent("key-1")).status_code
        == 409
    )

    response = unblock(client, seeded, reason="a customer who rang up")

    assert response.status_code == 200
    assert response.json()["blocked_until"] is None
    assert (
        client.post(PAY, json=payment_body(seeded), headers=idempotent("key-2")).status_code
        == 201
    )


# --- the block a refused payment leaves behind ------------------------------


def test_the_block_a_refused_payment_leaves_survives_the_request(
    wired, conn, seeded, client
):
    """The sixth payment is refused and the account stays blocked after the 409.

    Found by running the CLI against a live API, on the end-to-end route: that
    route reads the biller before it creates the payment, so the payment's
    transaction is a savepoint inside the request's own transaction, and when the
    refusal rolled that transaction back the block went with it. The next payment
    was then refused by the velocity rule again instead of by the block. The block
    is not part of the refused payment and has to outlive it.
    """
    funded(conn, seeded, Decimal("1000.00"))

    for index in range(5):
        paid = client.post(
            PAY_END_TO_END, json=payment_body(seeded), headers=idempotent(f"key-{index}")
        )
        assert paid.status_code == 200, paid.text

    sixth = client.post(
        PAY_END_TO_END, json=payment_body(seeded), headers=idempotent("key-6")
    )
    assert sixth.status_code == 409
    assert sixth.json()["error"] == "velocity_exceeded"

    blocked_until = conn.execute(
        "SELECT blocked_until FROM customers WHERE id = %s", (seeded.customer_id,)
    ).fetchone()[0]
    assert blocked_until is not None, (
        "the block was written inside the refused payment's transaction and rolled "
        "back with it: the account can pay again immediately"
    )

    seventh = client.post(
        PAY_END_TO_END, json=payment_body(seeded), headers=idempotent("key-7")
    )
    assert seventh.status_code == 409
    assert seventh.json()["error"] == "account_blocked"
    assert "blocked until" in seventh.json()["detail"]
