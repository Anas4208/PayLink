"""The HTTP contract of POST /billers/topupnet/callback.

Signature and payload checks need no database. The status mapping does, because
the route calls the real record_callback against the same Postgres the
money-core tests use.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from conftest import (
    AMOUNT,
    FEE,
    REFERENCE,
    count,
    ledger_balance,
    payment_state,
)
from fastapi.testclient import TestClient

from src.app import app

SECRET = "test-callback-secret"
URL = "/billers/topupnet/callback"

BODY = {
    "event_id": "CB-F093C93015",
    "event_type": "payment.result",
    "reference": REFERENCE,
    "biller_reference": "TU-F093C93015",
    "status": "SUCCESS",
    "amount": "250.00",
    "currency": "EGP",
    "occurred_at": "2026-12-13T09:41:07Z",
}


@pytest.fixture(autouse=True)
def callback_secret(monkeypatch):
    monkeypatch.setenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", SECRET)


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    """Point the route at the test database, so it runs the real core."""
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def body_bytes(**overrides) -> bytes:
    payload = dict(BODY)
    payload.update(overrides)
    return json.dumps(payload).encode("utf-8")


def signature(raw: bytes) -> str:
    digest = hmac.new(SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def headers(raw: bytes) -> dict[str, str]:
    return {
        "X-TopUpNet-Signature": signature(raw),
        "Content-Type": "application/json",
    }


# --- the signature is the only gate -----------------------------------------


def test_a_missing_signature_is_401(client):
    response = client.post(URL, content=body_bytes())

    assert response.status_code == 401
    assert response.json() == {"error": "invalid_signature"}


def test_a_wrong_signature_is_401(client):
    response = client.post(
        URL,
        content=body_bytes(),
        headers={"X-TopUpNet-Signature": "sha256=" + "0" * 64},
    )

    assert response.status_code == 401
    assert response.json() == {"error": "invalid_signature"}


def test_a_signature_over_a_different_body_is_401(client):
    response = client.post(
        URL, content=body_bytes(status="FAILED"), headers=headers(body_bytes())
    )

    assert response.status_code == 401
    assert response.json() == {"error": "invalid_signature"}


def test_a_rejected_signature_stores_nothing(client, conn):
    client.post(URL, content=body_bytes())

    assert count(conn, "processed_callbacks") == 0


# --- the payload ------------------------------------------------------------

BAD_PAYLOADS = {
    "not json": b"{not json",
    "unknown event type": body_bytes(event_type="payment.created"),
    "unknown status": body_bytes(status="MAYBE"),
    "unknown currency": body_bytes(currency="USD"),
    "amount with one decimal": body_bytes(amount="250.0"),
    "amount with a leading zero": body_bytes(amount="0250.00"),
    "lowercase reference": body_bytes(reference="PL7f3a9c2e4b18"),
    "short reference": body_bytes(reference="PL7F3A9C2E4B1"),
    "event_id too long": body_bytes(event_id="C" * 65),
    "occurred_at without a zone": body_bytes(occurred_at="2026-12-13T09:41:07"),
}


@pytest.mark.parametrize("raw", BAD_PAYLOADS.values(), ids=BAD_PAYLOADS.keys())
def test_a_bad_payload_is_400(client, raw):
    response = client.post(URL, content=raw, headers=headers(raw))

    assert response.status_code == 400
    assert response.json() == {"error": "invalid_payload"}


def test_a_missing_field_is_400(client):
    payload = dict(BODY)
    del payload["reference"]
    raw = json.dumps(payload).encode("utf-8")

    response = client.post(URL, content=raw, headers=headers(raw))

    assert response.status_code == 400
    assert response.json() == {"error": "invalid_payload"}


# --- the status mapping, against the real core ------------------------------


def test_a_signed_callback_is_processed(client, wired, seeded, make_payment, conn):
    payment_id = make_payment()

    response = client.post(URL, content=body_bytes(), headers=headers(body_bytes()))

    assert response.status_code == 200
    assert response.json() == {"status": "processed"}
    assert payment_state(conn, payment_id) == "COMPLETED"
    assert ledger_balance(conn, seeded.platform_wallet, "AVAILABLE") == FEE


def test_the_raw_bytes_are_what_is_verified(client, wired, make_payment):
    make_payment()
    raw = (
        b'{"occurred_at": "2026-12-13T09:41:07Z", "currency": "EGP", '
        b'"amount": "250.00", "status": "SUCCESS", '
        b'"biller_reference": "TU-F093C93015", "reference": "' + REFERENCE.encode() + b'", '
        b'"event_type": "payment.result", "event_id": "CB-F093C93015"}'
    )

    response = client.post(URL, content=raw, headers=headers(raw))

    assert response.status_code == 200
    assert response.json() == {"status": "processed"}


def test_the_same_delivery_twice_answers_duplicate(client, wired, seeded, make_payment, conn):
    payment_id = make_payment()
    raw = body_bytes()
    first = client.post(URL, content=raw, headers=headers(raw))
    entries = count(conn, "ledger_entries")

    second = client.post(URL, content=raw, headers=headers(raw))

    assert first.json() == {"status": "processed"}
    assert second.status_code == 200
    assert second.json() == {"status": "duplicate"}
    assert count(conn, "processed_callbacks") == 1
    assert count(conn, "ledger_entries") == entries
    assert payment_state(conn, payment_id) == "COMPLETED"
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == -AMOUNT - FEE


def test_an_unknown_reference_answers_ignored(client, wired, conn):
    raw = body_bytes(reference="PL0000000000FF")

    response = client.post(URL, content=raw, headers=headers(raw))

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "reason": "unknown_reference"}
    assert count(conn, "processed_callbacks") == 1


def test_an_amount_mismatch_answers_ignored(client, wired, make_payment, conn):
    payment_id = make_payment()
    raw = body_bytes(amount="251.00")

    response = client.post(URL, content=raw, headers=headers(raw))

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "reason": "amount_mismatch"}
    assert payment_state(conn, payment_id) == "SENT_TO_BILLER"


def test_a_terminal_payment_answers_ignored_conflict(client, wired, make_payment):
    make_payment()
    raw = body_bytes()
    client.post(URL, content=raw, headers=headers(raw))

    again = body_bytes(event_id="CB-RETRY00001")
    response = client.post(URL, content=again, headers=headers(again))

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "reason": "conflict"}
