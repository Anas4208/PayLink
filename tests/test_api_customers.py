"""The HTTP contract of /customers and /sessions.

POST /customers registers, POST /sessions proves the password, POST
/customers/{id}/level upgrades. There is no token: the sign-in answer is a
customer id and the gap list says so, because inventing a session scheme here
would be inventing the security model the project has not designed yet.
"""

from __future__ import annotations

import pytest
from conftest import Seeded
from fastapi.testclient import TestClient

from src.app import app

CUSTOMERS = "/customers"
SESSIONS = "/sessions"
PHONE = "+201000000096"
PASSWORD = "a-real-password"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def test_register_answers_201_with_a_basic_customer(wired, conn, client):
    response = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})

    assert response.status_code == 201
    body = response.json()
    assert body["phone"] == PHONE
    assert body["level"] == "BASIC"
    assert body["blocked"] is False
    # A wallet was created with the account, so the first top-up has somewhere to go.
    assert conn.execute(
        "SELECT count(*) FROM wallets WHERE owner_id = %s", (body["id"],)
    ).fetchone()[0] == 1


def test_a_fresh_registration_writes_one_customer_and_one_wallet(wired, conn, client):
    response = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})

    assert response.status_code == 201
    assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM wallets").fetchone()[0] == 1


def test_a_replayed_registration_answers_201_with_the_same_account(wired, conn, client):
    """The same registration arriving twice is the same person, not a taken number.

    A client that sends the request again after losing the answer, or a form
    submitted twice, must not be told that its own brand new account belongs to
    somebody else. It gets the account back, and the database still holds one
    customer and one wallet.
    """
    first = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})
    again = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})

    assert again.status_code == 201
    assert again.json()["id"] == first.json()["id"]
    assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM wallets").fetchone()[0] == 1


def test_registering_the_same_phone_twice_is_409(wired, conn, client):
    client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})

    response = client.post(CUSTOMERS, json={"phone": PHONE, "password": "another-password"})

    assert response.status_code == 409
    assert response.json()["error"] == "phone_taken"
    assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 1


def test_registering_a_short_password_is_400(wired, conn, client):
    response = client.post(CUSTOMERS, json={"phone": PHONE, "password": "short"})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_registering_a_phone_that_is_not_a_phone_is_400(wired, conn, client):
    response = client.post(CUSTOMERS, json={"phone": "0123", "password": PASSWORD})

    assert response.status_code == 400
    assert response.json()["detail"][0]["field"].endswith("phone")


def test_the_password_never_comes_back(wired, conn, client):
    body = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD}).json()

    assert "password" not in body
    assert PASSWORD not in str(body)


def test_sign_in_returns_the_customer_id(wired, conn, client):
    created = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD}).json()

    response = client.post(SESSIONS, json={"phone": PHONE, "password": PASSWORD})

    assert response.status_code == 200
    body = response.json()
    assert body["customer_id"] == created["id"]
    assert body["level"] == "BASIC"
    # No token, and the answer says so rather than pretending otherwise.
    assert body["token"] is None


def test_sign_in_with_the_wrong_password_is_401(wired, conn, client):
    client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})

    response = client.post(SESSIONS, json={"phone": PHONE, "password": "not-the-password"})

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_credentials"


def test_sign_in_for_an_unknown_phone_is_401(wired, conn, client):
    response = client.post(SESSIONS, json={"phone": "+201000000095", "password": PASSWORD})

    assert response.status_code == 401


def test_upgrading_a_customer_to_verified(wired, conn, seeded: Seeded, client):
    response = client.post(
        f"{CUSTOMERS}/{seeded.customer_id}/level",
        json={"level": "VERIFIED", "reason": "documents checked"},
    )

    assert response.status_code == 200
    assert response.json()["level"] == "VERIFIED"
    assert conn.execute(
        "SELECT level FROM customers WHERE id = %s", (seeded.customer_id,)
    ).fetchone()[0] == "VERIFIED"


def test_upgrading_an_unknown_customer_is_404(wired, conn, seeded: Seeded, client):
    response = client.post(
        f"{CUSTOMERS}/00000000-0000-0000-0000-000000000000/level", json={"level": "VERIFIED"}
    )

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_level_that_is_not_a_level_is_400(wired, conn, seeded: Seeded, client):
    response = client.post(
        f"{CUSTOMERS}/{seeded.customer_id}/level", json={"level": "GOLD"}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


# --- the wallet id, so the first minute of a demo needs no psql -------------
#
# Nothing returned a wallet id, so register -> top up -> read the balance, the
# first three steps of any demo, needed
#   SELECT id FROM wallets WHERE owner_type='CUSTOMER' AND owner_id='<id>';
# in the middle of it.


def test_registering_answers_with_the_wallet_id_the_next_step_needs(wired, conn, client):
    response = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})

    assert response.status_code == 201
    body = response.json()
    wallet_id = conn.execute(
        "SELECT id FROM wallets WHERE owner_type = 'CUSTOMER' AND owner_id = %s",
        (body["id"],),
    ).fetchone()[0]
    assert body["wallet_id"] == str(wallet_id)

    assert client.get(f"/wallets/{body['wallet_id']}").status_code == 200
    top_up = client.post(
        f"/wallets/{body['wallet_id']}/topups", json={"amount": "100.00"}
    )
    assert top_up.status_code == 201
    assert top_up.json()["available"] == "100.00"


def test_signing_in_answers_with_the_same_wallet_id(wired, conn, client):
    registered = client.post(CUSTOMERS, json={"phone": PHONE, "password": PASSWORD})

    response = client.post(SESSIONS, json={"phone": PHONE, "password": PASSWORD})

    assert response.status_code == 200
    assert response.json()["wallet_id"] == registered.json()["wallet_id"]
