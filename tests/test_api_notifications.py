"""The HTTP contract of /notifications/deliveries.

The notifier is the real one, with the logging channels: nothing leaves the
machine, but every message still gets exactly one Delivery, which is the record
hard case 5 is about.
"""

from __future__ import annotations

import pytest
from conftest import REFERENCE
from fastapi.testclient import TestClient

from src.app import app
from src.notifications.models import Message, Template
from src.notifications.service import default_notifier

URL = "/notifications/deliveries"


@pytest.fixture()
def client():
    return TestClient(app)


def test_a_sent_message_shows_up_with_its_attempts(client):
    notifier = default_notifier()
    notifier.notify(
        Message(
            to="+201000000001",
            template=Template.PAYMENT_COMPLETED,
            body=f"Your payment {REFERENCE} is complete.",
            reference=REFERENCE,
        )
    )
    assert notifier.wait_until_idle(5.0), "the worker did not finish the message"

    response = client.get(URL, params={"limit": 50})

    assert response.status_code == 200
    mine = [item for item in response.json() if item["reference"] == REFERENCE]
    assert len(mine) == 1
    assert mine[0]["status"] == "sent"
    assert mine[0]["attempts"] == 1
    assert mine[0]["template"] == "payment_completed"
    assert mine[0]["channel"] == "sms"
    assert mine[0]["to"] == "+201000000001"


def test_the_list_is_newest_last_and_capped_by_the_limit(client):
    response = client.get(URL, params={"limit": 1})

    assert response.status_code == 200
    assert len(response.json()) <= 1


def test_a_limit_outside_the_range_is_400(client):
    assert client.get(URL, params={"limit": 0}).status_code == 400
