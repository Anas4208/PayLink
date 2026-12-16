"""The HTTP contract of POST /payments/quote: what a bill will cost before paying.

US-09 wants the amount, the fee and the total before the customer commits. The
quote runs the same fee engine a payment runs, and it runs the same service checks
first, so a quote cannot promise a price the payment would refuse.
"""

from __future__ import annotations

import pytest
from conftest import Seeded
from fastapi.testclient import TestClient

from src.app import app

URL = "/payments/quote"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def test_a_top_up_quote_is_the_percentage_rule(wired, conn, seeded: Seeded, client):
    response = client.post(URL, json={"service_id": str(seeded.service_id), "amount": "250.00"})

    assert response.status_code == 200
    body = response.json()
    assert body["amount"] == "250.00"
    assert body["fee"] == "3.75"
    assert body["total"] == "253.75"
    assert body["rule_kind"] == "PERCENTAGE_MIN"
    assert body["currency"] == "EGP"


def test_an_electricity_quote_is_the_fixed_rule(wired, conn, seeded: Seeded, client):
    response = client.post(
        URL, json={"service_id": str(seeded.electroco_service_id), "amount": "350.00"}
    )

    assert response.status_code == 200
    assert response.json()["fee"] == "2.50"
    assert response.json()["total"] == "352.50"
    assert response.json()["rule_kind"] == "FIXED"


def test_a_quote_outside_the_service_range_is_400(wired, conn, seeded: Seeded, client):
    response = client.post(URL, json={"service_id": str(seeded.service_id), "amount": "4.00"})

    assert response.status_code == 400
    assert "between" in response.json()["detail"]


def test_a_quote_for_an_inactive_service_is_400(wired, conn, seeded: Seeded, client):
    conn.execute("UPDATE biller_services SET active = false WHERE id = %s", (seeded.service_id,))

    response = client.post(URL, json={"service_id": str(seeded.service_id), "amount": "250.00"})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_quote_for_an_unknown_service_is_404(wired, conn, seeded: Seeded, client):
    response = client.post(
        URL,
        json={"service_id": "00000000-0000-0000-0000-000000000000", "amount": "250.00"},
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_quote_for_an_unpriced_service_is_500(wired, conn, seeded: Seeded, client):
    """A service with no fee rule is our configuration fault, not the customer's."""
    unpriced = conn.execute(
        "INSERT INTO biller_services (biller_id, name) VALUES (%s, 'Unpriced') RETURNING id",
        (seeded.biller_id,),
    ).fetchone()[0]

    response = client.post(URL, json={"service_id": str(unpriced), "amount": "250.00"})

    assert response.status_code == 500
    assert response.json()["error"] == "fee_configuration"


def test_a_float_amount_is_400(wired, conn, seeded: Seeded, client):
    response = client.post(URL, json={"service_id": str(seeded.service_id), "amount": 250.0})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_quote_for_a_biller_with_no_adapter_is_refused(wired, seeded, client):
    """A quote may not promise a price for a service nothing can pay.

    A biller with no adapter makes POST /payments/pay answer 500
    biller_not_configured after the money is already held, and the quote answered
    200 with a fee. The quote now resolves the adapter the payment would use.
    """
    assert client.post(
        "/admin/billers",
        json={
            "code": "TESTCO",
            "name": "Test Co",
            "protocol": "REST_JSON",
            "actor_id": "admin.one@paylink.test",
        },
    ).status_code == 201
    created = client.post(
        "/admin/billers/TESTCO/services",
        json={
            "name": "Test service",
            "min_amount": "5.00",
            "max_amount": "1000.00",
            "required_fields": [],
            "fee_rule": {"kind": "FIXED", "params": {"fee": "1.50"}},
            "actor_id": "admin.one@paylink.test",
        },
    )
    assert created.status_code == 201, created.text

    response = client.post(URL, json={"service_id": created.json()["id"], "amount": "20.00"})

    assert response.status_code == 500
    assert response.json()["error"] == "biller_not_configured"
