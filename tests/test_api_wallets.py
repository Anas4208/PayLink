"""The HTTP contract of /wallets/{wallet_id}: the three numbers, from the ledger."""

from __future__ import annotations

from decimal import Decimal

import pytest
from conftest import TOTAL, add_ledger_entry
from fastapi.testclient import TestClient

from src.app import app

URL = "/wallets"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def test_a_wallet_shows_available_held_and_their_sum(wired, conn, seeded, client):
    add_ledger_entry(conn, seeded.customer_wallet, None, "TOPUP_CARD", "AVAILABLE", Decimal("1000.00"))
    add_ledger_entry(conn, seeded.customer_wallet, None, "HOLD", "AVAILABLE", -TOTAL)
    add_ledger_entry(conn, seeded.customer_wallet, None, "HOLD", "HELD", TOTAL)

    response = client.get(f"{URL}/{seeded.customer_wallet}")

    assert response.status_code == 200
    body = response.json()
    assert body["available"] == "746.25"
    assert body["held"] == "253.75"
    assert body["total"] == "1000.00"
    assert body["currency"] == "EGP"
    # available + held is the total, and both are exact decimal strings.
    assert Decimal(body["available"]) + Decimal(body["held"]) == Decimal(body["total"])


def test_an_empty_wallet_is_three_zeroes(wired, conn, seeded, client):
    response = client.get(f"{URL}/{seeded.customer_wallet}")

    assert response.status_code == 200
    assert response.json()["available"] == "0.00"
    assert response.json()["total"] == "0.00"


def test_an_unknown_wallet_is_404(wired, conn, client):
    response = client.get(f"{URL}/00000000-0000-0000-0000-000000000000")

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_wallet_id_that_is_not_a_uuid_is_400(wired, conn, client):
    response = client.get(f"{URL}/not-a-uuid")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
