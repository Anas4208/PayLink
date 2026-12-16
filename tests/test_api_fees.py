"""The HTTP contract of /fees/commission: what a fee pays an agent (US-19)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.app import app

URL = "/fees/commission"


@pytest.fixture()
def client():
    return TestClient(app)


def test_the_commission_is_forty_percent_of_the_fee(client):
    response = client.get(URL, params={"fee": "3.75"})

    assert response.status_code == 200
    body = response.json()
    assert body["fee"] == "3.75"
    assert body["commission"] == "1.50"
    assert float(body["rate"]) == 0.4


def test_the_commission_rounds_half_up(client):
    """Two decimals, half up: 2.51 * 0.40 = 1.004, so 1.00; 2.53 -> 1.012, so 1.01."""
    assert client.get(URL, params={"fee": "2.51"}).json()["commission"] == "1.00"
    assert client.get(URL, params={"fee": "2.53"}).json()["commission"] == "1.01"


def test_a_query_string_fee_is_an_exact_decimal(client):
    """A query string is text, so "3.75" is an exact Decimal and never a float."""
    response = client.get(URL, params={"fee": 3.75})

    assert response.status_code == 200
    assert response.json()["fee"] == "3.75"


def test_a_fee_with_three_decimals_is_400(client):
    response = client.get(URL, params={"fee": "3.755"})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_missing_fee_is_400(client):
    assert client.get(URL).status_code == 400


def test_a_negative_fee_is_refused(client):
    """A negative fee earns a negative commission, which is not a number to return."""
    response = client.get(URL, params={"fee": "-1.00"})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_a_promoted_zero_fee_is_still_answerable(client):
    """0.00 is a real fee - a promotion makes one - so it is not refused."""
    response = client.get(URL, params={"fee": "0.00"})

    assert response.status_code == 200
    assert response.json()["fee"] == "0.00"
    assert response.json()["commission"] == "0.00"
