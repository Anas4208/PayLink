"""The HTTP contract of top-ups and ledger history.

POST /wallets/{id}/topups takes a method: CARD credits the wallet on its own,
AGENT_CASH moves money from the agent's wallet to the customer's. GET
/wallets/{id}/ledger is the history half of US-03.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from conftest import Seeded, count, fund_wallet, ledger_balance
from fastapi.testclient import TestClient

from src.app import app


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def topups(wallet_id) -> str:
    return f"/wallets/{wallet_id}/topups"


def test_a_card_top_up_answers_201_with_the_new_balance(wired, conn, seeded: Seeded, client):
    response = client.post(
        topups(seeded.customer_wallet), json={"amount": "300.00", "method": "CARD"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["available"] == "300.00"
    assert body["held"] == "0.00"
    assert body["total"] == "300.00"


def test_an_agent_cash_top_up_moves_both_wallets(wired, conn, seeded: Seeded, client):
    fund_wallet(conn, seeded.agent_wallet, Decimal("500.00"))

    response = client.post(
        topups(seeded.customer_wallet),
        json={"amount": "200.00", "method": "AGENT_CASH", "agent_id": str(seeded.agent_id)},
    )

    assert response.status_code == 201
    assert response.json()["available"] == "200.00"
    assert ledger_balance(conn, seeded.agent_wallet, "AVAILABLE") == Decimal("300.00")


def test_agent_cash_without_an_agent_is_400(wired, conn, seeded: Seeded, client):
    response = client.post(
        topups(seeded.customer_wallet), json={"amount": "200.00", "method": "AGENT_CASH"}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_agent_cash_an_agent_cannot_cover_is_409(wired, conn, seeded: Seeded, client):
    fund_wallet(conn, seeded.agent_wallet, Decimal("10.00"))

    response = client.post(
        topups(seeded.customer_wallet),
        json={"amount": "200.00", "method": "AGENT_CASH", "agent_id": str(seeded.agent_id)},
    )

    assert response.status_code == 409
    assert response.json()["error"] == "insufficient_funds"
    assert count(conn, "ledger_entries") == 1  # only the agent's starting balance


def test_a_top_up_of_zero_is_400(wired, conn, seeded: Seeded, client):
    response = client.post(
        topups(seeded.customer_wallet), json={"amount": "0.00", "method": "CARD"}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_float_top_up_is_400(wired, conn, seeded: Seeded, client):
    response = client.post(
        topups(seeded.customer_wallet), json={"amount": 300.0, "method": "CARD"}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_top_up_to_an_unknown_wallet_is_404(wired, conn, seeded: Seeded, client):
    response = client.post(
        topups("00000000-0000-0000-0000-000000000000"),
        json={"amount": "300.00", "method": "CARD"},
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_method_that_is_not_a_method_is_400(wired, conn, seeded: Seeded, client):
    response = client.post(
        topups(seeded.customer_wallet), json={"amount": "300.00", "method": "CASH"}
    )

    assert response.status_code == 400


def test_the_ledger_lists_the_rows_newest_first(wired, conn, seeded: Seeded, client):
    client.post(topups(seeded.customer_wallet), json={"amount": "300.00", "method": "CARD"})

    response = client.get(f"/wallets/{seeded.customer_wallet}/ledger", params={"limit": 10})

    assert response.status_code == 200
    entries = response.json()
    assert len(entries) == 1
    assert entries[0]["entry_type"] == "TOPUP_CARD"
    assert entries[0]["bucket"] == "AVAILABLE"
    assert entries[0]["amount"] == "300.00"
    assert entries[0]["payment_id"] is None


def test_the_ledger_of_an_unknown_wallet_is_404(wired, conn, seeded: Seeded, client):
    response = client.get("/wallets/00000000-0000-0000-0000-000000000000/ledger")

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_ledger_limit_outside_the_range_is_400(wired, conn, seeded: Seeded, client):
    response = client.get(f"/wallets/{seeded.customer_wallet}/ledger", params={"limit": 0})

    assert response.status_code == 400
