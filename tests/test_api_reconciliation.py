"""The HTTP contract of /reconciliation: the 1/5/15 minute re-query, on demand.

The polling pass needs an autocommit connection, because it commits one payment
at a time and calls the biller between two transactions. These tests run against
the real Postgres for that reason: a savepoint that never commits would still
look green against a mock.
"""

from __future__ import annotations

import pytest
from conftest import REFERENCE, payment_row, set_next_check
from fastapi.testclient import TestClient

from src.app import app

URL = "/reconciliation"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def test_due_lists_nothing_when_no_clock_has_expired(wired, conn, make_payment, client):
    payment_id = make_payment(state="SENT_TO_BILLER")
    set_next_check(conn, payment_id, minutes=5)

    response = client.get(f"{URL}/due")

    assert response.status_code == 200
    assert response.json() == []


def test_due_lists_a_payment_whose_clock_has_expired(wired, conn, make_payment, client):
    make_payment(state="SENT_TO_BILLER")
    conn.execute(
        "UPDATE payments SET next_check_at = now() - interval '1 minute' WHERE reference = %s",
        (REFERENCE,),
    )

    response = client.get(f"{URL}/due")

    assert response.status_code == 200
    due = response.json()
    assert [payment["reference"] for payment in due] == [REFERENCE]
    assert due[0]["state"] == "SENT_TO_BILLER"


def test_recheck_asks_the_biller_and_moves_the_clock(wired, conn, make_payment, client):
    payment_id = make_payment(state="SENT_TO_BILLER")
    set_next_check(conn, payment_id, minutes=-1)

    response = client.post(f"{URL}/payments/{REFERENCE}")

    assert response.status_code == 200
    body = response.json()
    # TopUpNet has no record of this reference, so the payment becomes UNKNOWN
    # and the hold stays: no answer is not an answer.
    assert body["state"] == "UNKNOWN"
    assert body["check_attempts"] == 1
    assert payment_row(conn, payment_id)["state"] == "UNKNOWN"


def test_one_poll_pass_reports_what_it_did(wired, conn, make_payment, client):
    make_payment(state="SENT_TO_BILLER")
    conn.execute(
        "UPDATE payments SET next_check_at = now() - interval '1 minute' WHERE reference = %s",
        (REFERENCE,),
    )

    response = client.post(f"{URL}/poll", json={"limit": 10})

    assert response.status_code == 200
    summary = response.json()
    assert summary["checked"] == 1
    assert summary["still_waiting"] == 1
    assert summary["completed"] == 0
    assert summary["report"] == (
        "checked 1: completed 0, failed 0, still waiting 1, gave up 0"
    )


def test_a_pass_with_nothing_due_touches_nothing(wired, conn, make_payment, client):
    response = client.post(f"{URL}/poll", json={"limit": 10})

    assert response.status_code == 200
    assert response.json()["checked"] == 0


def test_recheck_of_an_unknown_reference_is_404(wired, conn, client):
    response = client.post(f"{URL}/payments/PL000000000000")

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_limit_outside_the_range_is_400(wired, conn, client):
    assert client.post(f"{URL}/poll", json={"limit": 0}).status_code == 400
    assert client.get(f"{URL}/due", params={"limit": 9999}).status_code == 400
