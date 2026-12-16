"""The admin user the seeds create, and the refund approval it unlocks.

``refunds.approved_by`` is a foreign key to ``admin_users`` (0001_money_core.sql),
and no migration, no seed and no endpoint ever wrote a row there. On a database
built from db/migrations and db/seeds alone the table was empty, so a refund had
no admin to approve it and the only way through was a manual psql INSERT. The
suite never noticed because tests/conftest.py inserts its own SUPPORT row.

So the tests below remove that row first: the admin they approve with is the one
db/seeds creates, which is the admin a fresh deploy has. They run the real seed
runner, so the file a deploy applies is the file under test.
"""

from __future__ import annotations

import io

import pytest
from conftest import AMOUNT, REFERENCE, count, ledger_balance
from fastapi.testclient import TestClient

from scripts.seed import discover, run
from src.app import app

URL = "/payments"

# The identity 0004 seeds: a reserved .invalid address (RFC 2606), so it cannot
# be delivered to and cannot be mistaken for a real person.
SEEDED_ADMIN = "refund-approver@paylink.invalid"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def apply_seed(conn) -> None:
    """Run the seed the way a deploy does, through the runner, quietly."""
    run(conn, discover(), out=io.StringIO())


def seed_without_the_test_admin(conn) -> None:
    """The admin_users table a fresh deploy has: nothing but what db/seeds writes."""
    conn.execute("DELETE FROM admin_users")
    apply_seed(conn)


def seeded_admin_id(conn):
    row = conn.execute(
        "SELECT id FROM admin_users WHERE email = %s", (SEEDED_ADMIN,)
    ).fetchone()
    assert row is not None, f"db/seeds creates no admin user {SEEDED_ADMIN}"
    return row[0]


def test_the_seed_creates_one_admin_user(conn):
    seed_without_the_test_admin(conn)

    rows = conn.execute("SELECT email, role FROM admin_users").fetchall()

    assert rows == [(SEEDED_ADMIN, "ADMIN")]


def test_applying_the_seed_twice_leaves_one_admin_user(conn):
    # The runner applies every seed on every deploy, so a second run must change
    # nothing: two admins would mean two rows an approval could point at.
    seed_without_the_test_admin(conn)
    apply_seed(conn)

    assert count(conn, "admin_users") == 1


def test_a_requested_refund_is_approved_with_the_seeded_admin(
    wired, conn, seeded, make_payment, client
):
    seed_without_the_test_admin(conn)
    admin_id = seeded_admin_id(conn)
    make_payment(state="COMPLETED")
    before = ledger_balance(conn, seeded.customer_wallet, "AVAILABLE")

    requested = client.post(f"{URL}/{REFERENCE}/refund", json={"reason": "overcharged"})

    assert requested.status_code == 201
    assert requested.json()["status"] == "REQUESTED"
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == before

    approved = client.post(
        f"{URL}/{REFERENCE}/refunds/{requested.json()['id']}/approve",
        json={"approved_by": str(admin_id)},
    )

    assert approved.status_code == 200
    body = approved.json()
    assert body["status"] == "PAID"
    assert body["approved_by"] == str(admin_id)
    assert body["amount"] == str(AMOUNT)
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == before + AMOUNT
