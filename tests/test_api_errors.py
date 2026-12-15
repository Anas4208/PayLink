"""The error contract: which refusal becomes which status code, and why.

The mapping is the API layer's whole job on the failure path. A configuration
fault must never look like the customer's mistake, and a refusal the customer can
fix must not look like our outage.
"""

from __future__ import annotations

import pytest
from api_support import idempotent, payment_body
from conftest import count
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


def test_a_blocked_account_is_409_with_a_clear_message(wired, conn, seeded, client):
    conn.execute("UPDATE customers SET blocked = true WHERE id = %s", (seeded.customer_id,))

    response = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "account_blocked"
    assert "blocked" in body["detail"]


def test_an_inactive_service_is_400(wired, conn, seeded, client):
    conn.execute("UPDATE biller_services SET active = false WHERE id = %s", (seeded.service_id,))

    response = client.post(URL, json=payment_body(seeded), headers=idempotent("key-1"))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert "not active" in response.json()["detail"]


def test_an_amount_below_the_service_minimum_is_400(wired, conn, seeded, client):
    response = client.post(
        URL, json=payment_body(seeded, amount="4.00"), headers=idempotent("key-1")
    )

    assert response.status_code == 400
    assert "between" in response.json()["detail"]


def test_a_service_with_no_fee_rule_is_500(wired, conn, seeded, client):
    """A configuration fault: the service is on, but nothing prices it."""
    unpriced = conn.execute(
        "INSERT INTO biller_services (biller_id, name) VALUES (%s, 'Unpriced') RETURNING id",
        (seeded.biller_id,),
    ).fetchone()[0]

    response = client.post(
        URL,
        json=payment_body(seeded, service_id=unpriced),
        headers=idempotent("key-1"),
    )

    assert response.status_code == 500
    assert response.json()["error"] == "fee_configuration"
    assert count(conn, "payments") == 0


def test_an_unknown_customer_is_404(wired, conn, seeded, client):
    response = client.post(
        URL,
        json=payment_body(seeded, customer_id="00000000-0000-0000-0000-000000000000"),
        headers=idempotent("key-1"),
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_money_with_three_decimals_is_400(wired, conn, seeded, client):
    response = client.post(
        URL, json=payment_body(seeded, amount="250.001"), headers=idempotent("key-1")
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_field_the_model_does_not_know_is_400(wired, conn, seeded, client):
    response = client.post(
        URL,
        json=payment_body(seeded, fee="0.00"),
        headers=idempotent("key-1"),
    )

    assert response.status_code == 400
    # A client that sends its own fee is told, not silently ignored.
    assert response.json()["detail"][0]["field"].endswith("fee")


def test_a_validation_problem_names_the_field(wired, conn, seeded, client):
    response = client.post(
        URL, json={"customer_id": str(seeded.customer_id)}, headers=idempotent("key-1")
    )

    assert response.status_code == 400
    fields = {problem["field"] for problem in response.json()["detail"]}
    assert "body.service_id" in fields
    assert "body.amount" in fields


def test_the_health_route_still_answers(client):
    assert client.get("/health").json() == {"status": "UP"}
