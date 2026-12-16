"""FR-18: a payment over the single-payment or the daily limit is refused.

US-20: "a Basic account that has paid 4,900 EGP today, when I pay 200 EGP, then
it is rejected for exceeding the 5,000 EGP daily limit". The limits come from
docs/requirements.md section 3 (5,000 EGP a day Basic, 30,000 Verified, 10,000
for one payment) and live in a table, so an admin can change them without a
deploy (US-24).

Three things the tests pin down, because they are the ones a reviewer would
otherwise have to take on trust:

* both limits are checked, and both are checked *before* the biller is called, so
  a refused payment never reaches a biller;
* the boundary is the boundary: just under passes, just over is refused, on each
  limit, and the reason names the limit and the numbers;
* the daily limit counts the total with the fee (ambiguity 1 in
  docs/requirements.md) and does not count a rejected payment (ambiguity 2).

The limits are reset around every test here: they are configuration, they are
not truncated by conftest.py, and a test that moves a boundary must not move it
for the next one.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from conftest import ELECTROCO_TOTAL, create_test_payment, fund_wallet
from fastapi.testclient import TestClient

from src.app import app
from src.billers.interface import BillerInterface
from src.billers.models import BillerOutcome, PaymentResult
from src.core import limits
from src.core.errors import LimitExceeded
from src.core.payments import create_payment, pay_bill, reject_payment
from src.core.types import NewPayment

# The two rows db/migrations/0005_payment_limits.sql seeds, repeated here so a
# test starts from the documented numbers whatever a previous test did.
DEFAULT_LIMITS = (
    ("BASIC", "10000.00", "5000.00"),
    ("VERIFIED", "10000.00", "30000.00"),
)


def reset_limits(conn) -> None:
    conn.execute("DELETE FROM payment_limits")
    for level, single, daily in DEFAULT_LIMITS:
        conn.execute(
            "INSERT INTO payment_limits (level, single_payment_limit, daily_limit, updated_by) "
            "VALUES (%s, %s, %s, 'test reset')",
            (level, Decimal(single), Decimal(daily)),
        )


@pytest.fixture(autouse=True)
def default_limits(conn):
    reset_limits(conn)
    yield
    reset_limits(conn)


def create(conn, seeded, amount, *, customer_id=None, key=None, service_id=None):
    """One create request, for TopUpNet (1.5%, 1.00 minimum) unless told otherwise."""
    return create_payment(
        conn,
        NewPayment(
            customer_id=customer_id or seeded.customer_id,
            service_id=service_id or seeded.service_id,
            amount=Decimal(amount),
            account="01001234567",
            idempotency_key=key or f"key-{uuid4()}",
            request_hash="hash",
        ),
    )


def set_boundary(conn, level: str, *, single: str, daily: str) -> None:
    conn.execute(
        "UPDATE payment_limits SET single_payment_limit = %s, daily_limit = %s WHERE level = %s",
        (Decimal(single), Decimal(daily), level),
    )


# --- the single-payment limit ----------------------------------------------


def test_a_payment_just_under_the_single_payment_limit_is_accepted(conn, seeded):
    set_boundary(conn, "BASIC", single="1000.00", daily="5000.00")

    created = create(conn, seeded, "999.99")

    assert created.payment.amount == Decimal("999.99")


def test_a_payment_just_over_the_single_payment_limit_is_refused(conn, seeded):
    set_boundary(conn, "BASIC", single="1000.00", daily="5000.00")

    with pytest.raises(LimitExceeded) as refused:
        create(conn, seeded, "1000.01")

    assert "1000.01" in str(refused.value)
    assert "1000.00" in str(refused.value)
    assert "one payment" in str(refused.value)


def test_a_refused_payment_leaves_no_row_behind(conn, seeded):
    set_boundary(conn, "BASIC", single="1000.00", daily="5000.00")

    with pytest.raises(LimitExceeded):
        create(conn, seeded, "1000.01")

    assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 0


# --- the daily limit --------------------------------------------------------


def test_the_daily_limit_refuses_the_payment_us_20_describes(conn, seeded):
    """US-20: 4,900 paid today, a 200 payment, and the 5,000 daily limit."""
    create(conn, seeded, "4900.00")

    with pytest.raises(LimitExceeded) as refused:
        create(conn, seeded, "200.00")

    assert "a day" in str(refused.value)
    assert "5000.00" in str(refused.value)


def test_a_payment_just_under_the_daily_limit_is_accepted(conn, seeded):
    """4,900.00 paid today leaves 26.50 of the 5,000.00: 25.00 plus a 1.00 fee fits."""
    create(conn, seeded, "4900.00")

    created = create(conn, seeded, "25.00")

    assert created.payment.total == Decimal("26.00")


def test_a_payment_just_over_the_daily_limit_is_refused(conn, seeded):
    """26.00 plus a 1.00 fee is 27.00, and 4,900.00 + 27.00 is over 5,000.00."""
    create(conn, seeded, "4900.00")

    with pytest.raises(LimitExceeded):
        create(conn, seeded, "26.00")


def test_the_daily_limit_counts_the_total_with_the_fee(conn, seeded):
    """Ambiguity 1: the single-payment limit is on the bill, the daily one on the total.

    4,992.00 of electricity today (4,994.50 with its 2.50 fee), then a 5.00
    top-up. The two bills alone are 4,999.50, comfortably under the 5,000.00
    daily limit, and the two totals are 5,000.50, which is not. The payment is
    refused because of its 1.00 fee, and that is the decision this test holds.
    """
    create(conn, seeded, "4992.00", service_id=seeded.electroco_service_id)

    with pytest.raises(LimitExceeded) as refused:
        create(conn, seeded, "5.00")

    assert "5000.50" in str(refused.value)


def test_a_rejected_payment_does_not_count_toward_the_daily_limit(conn, seeded):
    """Ambiguity 2: rejected payments do not count toward the daily limit."""
    refused_id = create_test_payment(
        conn, seeded, state="INITIATED", reference="PL00000000AB", amount=Decimal("4900.00")
    )
    reject_payment(conn, refused_id, reason="the biller refused it")

    created = create(conn, seeded, "4900.00")

    assert created.payment.amount == Decimal("4900.00")


# --- the limit is the level's ----------------------------------------------


def test_the_daily_limit_depends_on_the_verification_level(conn, seeded):
    """US-02: a Verified account pays 30,000 a day, so 4,900 + 200 goes through."""
    conn.execute("UPDATE customers SET level = 'VERIFIED' WHERE id = %s", (seeded.customer_id,))
    create(conn, seeded, "4900.00")

    created = create(conn, seeded, "200.00")

    assert created.payment.amount == Decimal("200.00")


def test_the_limits_are_read_from_the_table_and_not_from_the_code(conn, seeded):
    """US-24: an admin changes the limit, and the next payment is checked against it."""
    set_boundary(conn, "BASIC", single="10000.00", daily="100.00")

    with pytest.raises(LimitExceeded):
        create(conn, seeded, "200.00")


# --- before the biller ------------------------------------------------------


class CountingBiller(BillerInterface):
    """A biller that counts how often it was called. It should never be called."""

    code = "TOPUPNET"
    name = "Counting"

    def __init__(self) -> None:
        self.payments = 0

    def inquiry(self, request, *, deadline_seconds=10.0):
        raise NotImplementedError

    def pay(self, request, *, deadline_seconds=10.0):
        self.payments += 1
        return PaymentResult(
            biller=self.code,
            reference=request.reference,
            outcome=BillerOutcome.ACCEPTED,
            amount=request.amount,
        )

    def check_status(self, reference: str, *, deadline_seconds=10.0):
        raise NotImplementedError


def test_the_biller_is_never_called_for_a_payment_over_a_limit(conn, seeded):
    """FR-18 says the payment is rejected; a biller that saw it was charged."""
    set_boundary(conn, "BASIC", single="1000.00", daily="5000.00")
    biller = CountingBiller()

    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    with pytest.raises(LimitExceeded):
        pay_bill(
            conn,
            NewPayment(
                customer_id=seeded.customer_id,
                service_id=seeded.service_id,
                amount=Decimal("1000.01"),
                account="01001234567",
                idempotency_key="key-over-the-limit",
                request_hash="hash",
            ),
            biller,
        )

    assert biller.payments == 0
    assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 0


# --- over HTTP --------------------------------------------------------------


@pytest.fixture()
def client(wired):
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def test_the_refusal_reaches_the_client_as_409_limit_exceeded(conn, seeded, client):
    """A clear reason a client can show: 409, the code, and the numbers."""
    set_boundary(conn, "BASIC", single="1000.00", daily="5000.00")

    response = client.post(
        "/payments",
        json={
            "customer_id": str(seeded.customer_id),
            "service_id": str(seeded.service_id),
            "account": "01001234567",
            "amount": "1000.01",
        },
        headers={"Idempotency-Key": "key-over-http"},
    )

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "limit_exceeded"
    assert "1000.00" in body["detail"]


def test_the_limits_of_a_level_are_what_limits_for_answers(conn, seeded):
    """The reader the payment path uses, read directly."""
    assert limits.limits_for(conn, "BASIC").daily == Decimal("5000.00")
    assert limits.limits_for(conn, "VERIFIED").daily == Decimal("30000.00")
    assert limits.limits_for(conn, "VERIFIED").single_payment == Decimal("10000.00")
