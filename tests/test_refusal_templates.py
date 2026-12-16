"""What a customer is told when a payment is refused before it was made.

US-21 ("the account is blocked for 10 minutes and the payment is Rejected") and
US-23 ("the payment is Rejected as blocked") both end with a customer who has
been told nothing unless something tells them. The refusal happens before a
payment row exists, so the money core's own notice step - which describes a
payment - cannot send it: the route that has the refusal and the customer in
hand asks for the wording instead.

The wording itself lives in src/notifications/templates.py with the rest of the
notifications, and the code that picks it is the same code the HTTP answer
carries, so a message and a status cannot drift apart.
"""

from __future__ import annotations

import pytest
from api_support import idempotent, payment_body
from fastapi.testclient import TestClient

from src.app import app
from src.notifications.models import ChannelKind, Template
from src.notifications.templates import payment_refused

PAY = "/payments"


class Recorder:
    """What the route hands a message to, instead of the broker or the notifier."""

    def __init__(self) -> None:
        self.messages = []

    def notify(self, message) -> None:
        self.messages.append(message)


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


@pytest.fixture()
def recorded(monkeypatch):
    """Capture the messages a refused payment sends, whatever the broker config is.

    Patching the publisher the route uses keeps this independent of
    PAYLINK_BROKER_URL: in CI the default publisher is the broker, and a test
    that read the in-process notifier would pass on a laptop and fail there.
    """
    recorder = Recorder()
    monkeypatch.setattr(
        "src.api.routers.payments.default_publisher", lambda: recorder
    )
    return recorder


# --- the wording ------------------------------------------------------------


def test_a_refusal_says_the_payment_was_not_taken_and_why():
    message = payment_refused(
        to="+201000000001",
        code="SINGLE_PAYMENT_LIMIT",
        detail="this payment is 1000.01 EGP and a BASIC account can pay at most "
        "1000.00 EGP in one payment",
    )

    assert message.template is Template.PAYMENT_REFUSED
    assert message.channel is ChannelKind.SMS
    assert message.to == "+201000000001"
    assert message.body == (
        "PayLink could not take this payment. This payment is 1000.01 EGP and a "
        "BASIC account can pay at most 1000.00 EGP in one payment."
    )


def test_a_blocked_account_is_told_what_to_do_about_it():
    message = payment_refused(
        to="+201000000001",
        code="account_blocked",
        detail="this customer account is blocked",
    )

    assert message.body.endswith("Contact support if you think that is wrong.")


def test_a_code_with_no_advice_gets_none():
    message = payment_refused(
        to="+201000000001", code="daily_limit", detail="this payment would make too much"
    )

    assert "Contact support" not in message.body


def test_the_reason_is_capitalised_and_ends_with_one_full_stop():
    message = payment_refused(
        to="+201000000001", code="VELOCITY", detail="it can pay again after 14:32"
    )

    assert message.body == (
        "PayLink could not take this payment. It can pay again after 14:32."
    )


# --- the route that sends it ------------------------------------------------


def test_a_payment_over_the_limit_tells_the_customer_the_numbers(
    wired, conn, seeded, client, recorded
):
    conn.execute(
        "UPDATE payment_limits SET single_payment_limit = 1000.00, "
        "daily_limit = 5000.00 WHERE level = 'BASIC'"
    )
    try:
        response = client.post(
            PAY,
            json=payment_body(seeded, amount="1000.01"),
            headers=idempotent("key-over-limit"),
        )
    finally:
        conn.execute(
            "UPDATE payment_limits SET single_payment_limit = 10000.00, "
            "daily_limit = 5000.00 WHERE level = 'BASIC'"
        )

    assert response.status_code == 409
    assert len(recorded.messages) == 1
    message = recorded.messages[0]
    assert message.template is Template.PAYMENT_REFUSED
    assert message.to == "+201000000001"
    assert "1000.01" in message.body
    assert "1000.00" in message.body


def test_a_blocked_account_is_told_that_it_is_blocked(wired, conn, seeded, client, recorded):
    client.post(
        "/admin/customers/{}/block".format(seeded.customer_id),
        json={"actor_id": "support-17", "reason": "fraud review"},
    )

    response = client.post(PAY, json=payment_body(seeded), headers=idempotent("key-1"))

    assert response.status_code == 409
    assert response.json()["error"] == "account_blocked"
    assert len(recorded.messages) == 1
    assert "blocked" in recorded.messages[0].body
    assert "Contact support" in recorded.messages[0].body


def test_the_sixth_payment_in_a_minute_is_told_when_it_can_pay_again(
    wired, conn, seeded, client, recorded
):
    for index in range(5):
        created = client.post(
            PAY, json=payment_body(seeded), headers=idempotent(f"key-{index}")
        )
        assert created.status_code == 201

    response = client.post(PAY, json=payment_body(seeded), headers=idempotent("key-6"))

    assert response.status_code == 409
    assert response.json()["error"] == "velocity_exceeded"
    assert len(recorded.messages) == 1
    body = recorded.messages[0].body
    assert "60 seconds" in body
    assert "10 minutes" in body
    assert "can pay again after" in body


def test_a_refusal_is_still_a_refusal_when_the_message_cannot_be_sent(
    wired, conn, seeded, client, monkeypatch
):
    """Section 2.7 case 5: a message must never turn a refusal into a 500."""

    class Broken:
        def notify(self, message):
            raise RuntimeError("the provider is down")

    monkeypatch.setattr("src.api.routers.payments.default_publisher", Broken)
    conn.execute(
        "UPDATE payment_limits SET single_payment_limit = 100.00 WHERE level = 'BASIC'"
    )
    try:
        response = client.post(
            PAY, json=payment_body(seeded), headers=idempotent("key-1")
        )
    finally:
        conn.execute(
            "UPDATE payment_limits SET single_payment_limit = 10000.00 "
            "WHERE level = 'BASIC'"
        )

    assert response.status_code == 409
    assert response.json()["error"] == "limit_exceeded"
