"""The HTTP contract of /billers: the catalogue, and live inquiry (US-08, US-09)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.app import app

URL = "/billers"


@pytest.fixture()
def client():
    return TestClient(app)


def test_the_catalogue_lists_every_adapter_the_app_can_talk_to(client):
    response = client.get(URL)

    assert response.status_code == 200
    codes = {biller["code"] for biller in response.json()}
    assert codes == {"ELECTROCO", "AQUACO", "TOPUPNET", "NETCO"}
    names = {biller["code"]: biller["name"] for biller in response.json()}
    assert names["ELECTROCO"] == "ElectroCo"


def test_inquiry_returns_the_bill_that_biller_would_charge(client):
    """ElectroCo: 250.00 plus the last two digits of the meter number (67 here)."""
    response = client.post(
        f"{URL}/ELECTROCO/inquiry", json={"account": "01001234567"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["biller"] == "ELECTROCO"
    assert body["account"] == "01001234567"
    assert body["amount"] == "317.00"
    assert body["currency"] == "EGP"


def test_inquiry_at_a_biller_without_a_bill_says_so(client):
    """US-09: NetCo and TopUpNet have no live inquiry, and that is an answer."""
    response = client.post(f"{URL}/TOPUPNET/inquiry", json={"account": "01001234567"})

    assert response.status_code == 200
    assert response.json()["amount"] is None
    assert "customer enters the amount" in response.json()["note"]


def test_inquiry_at_an_unknown_biller_is_404(client):
    response = client.post(f"{URL}/NOSUCHCO/inquiry", json={"account": "01001234567"})

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_an_empty_account_is_400(client):
    response = client.post(f"{URL}/ELECTROCO/inquiry", json={"account": ""})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
