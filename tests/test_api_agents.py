"""POST /agents: the row US-19 commission and US-05 cash top-up need.

An agent's commission is paid into an AGENT wallet, and an agent cash top-up takes
money out of it. Both need an `agents` row and a wallet row, and no route made
either: the live run on 16 Dec had to insert them with psql before it could test
commission at all.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import pytest
from api_support import funded, idempotent, payment_body
from fastapi.testclient import TestClient

from src.app import app

URL = "/agents"
AUDIT = "/admin/audit"
PHONE = "+201000000777"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def agent_body(**overrides) -> dict:
    body = {
        "name": "Demo Agent",
        "phone": PHONE,
        "actor_id": "admin.one@paylink.test",
        "reason": "a new agent for the Nasr City shop",
    }
    body.update(overrides)
    return body


def test_creating_an_agent_answers_with_its_wallet(wired, conn, client):
    response = client.post(URL, json=agent_body())

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["name"] == "Demo Agent"
    assert body["phone"] == PHONE
    assert body["active"] is True
    owner_type, owner_id = conn.execute(
        "SELECT owner_type, owner_id FROM wallets WHERE id = %s", (body["wallet_id"],)
    ).fetchone()
    assert owner_type == "AGENT"
    assert owner_id == UUID(body["id"])


def test_an_agent_is_created_and_audited_in_one_transaction(wired, conn, client):
    created = client.post(URL, json=agent_body()).json()

    rows = client.get(AUDIT, params={"action": "AGENT_CREATED"}).json()
    assert len(rows) == 1
    assert rows[0]["entity_id"] == created["id"]
    assert rows[0]["actor_id"] == "admin.one@paylink.test"
    assert rows[0]["after_state"]["wallet_id"] == created["wallet_id"]


def test_the_same_phone_number_twice_is_409(wired, conn, client):
    assert client.post(URL, json=agent_body()).status_code == 201

    response = client.post(URL, json=agent_body(name="Another name"))

    assert response.status_code == 409
    assert response.json()["error"] == "already_exists"
    assert conn.execute("SELECT count(*) FROM agents").fetchone()[0] == 1


def test_a_phone_number_that_is_not_a_phone_number_is_400(wired, conn, client):
    response = client.post(URL, json=agent_body(phone="0100000777"))

    assert response.status_code == 400
    assert conn.execute("SELECT count(*) FROM agents").fetchone()[0] == 0


def test_the_new_agents_wallet_takes_the_commission_of_a_payment(
    wired, conn, seeded, client
):
    """US-19 end to end: an agent created here is paid by the next payment."""
    agent = client.post(URL, json=agent_body()).json()
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(
        seeded,
        amount="250.00",
        service_id=seeded.electroco_service_id,
        account="01001234567",
        agent_id=agent["id"],
    )

    payment = client.post("/payments/pay", json=body, headers=idempotent("agent-1"))

    assert payment.status_code == 200, payment.text
    assert payment.json()["state"] == "COMPLETED"
    wallet = client.get(f"/wallets/{agent['wallet_id']}")
    assert wallet.status_code == 200
    # 40% of the 2.50 electricity fee.
    assert wallet.json()["available"] == "1.00"
