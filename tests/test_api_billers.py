"""The HTTP contract of /billers: the catalogue, and live inquiry (US-08, US-09)."""

from __future__ import annotations

import pytest
from conftest import Seeded
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from src.app import app

URL = "/billers"


@pytest.fixture()
def client():
    return TestClient(app)


def test_the_catalogue_lists_the_billers_the_database_offers(wired, conn, seeded, client):
    """US-08: each biller with its services, their required fields and their range."""
    conn.execute(
        "UPDATE biller_services SET required_fields = %s WHERE id = %s",
        (Jsonb([{"name": "meter", "label": "Meter number"}]), seeded.electroco_service_id),
    )

    response = client.get(URL)

    assert response.status_code == 200
    catalogue = {biller["code"]: biller for biller in response.json()}
    assert set(catalogue) == {"ELECTROCO", "TOPUPNET"}
    electricity = catalogue["ELECTROCO"]
    assert electricity["name"] == "ElectroCo"
    assert electricity["protocol"] == "REST_JSON"
    assert electricity["adapter"] is True
    service = electricity["services"][0]
    assert service["name"] == "Electricity"
    assert service["min_amount"] == "5.00"
    assert service["max_amount"] == "10000.00"
    assert service["required_fields"] == [{"name": "meter", "label": "Meter number"}]


def test_a_disabled_biller_is_not_offered(wired, conn, seeded, client):
    conn.execute("UPDATE billers SET active = false WHERE id = %s", (seeded.biller_id,))

    codes = {biller["code"] for biller in client.get(URL).json()}

    assert codes == {"ELECTROCO"}


def test_a_biller_with_no_adapter_is_shown_as_unpayable(wired, conn, seeded, client):
    """A billers row nobody wrote an adapter for is listed, and marked."""
    biller_id = conn.execute(
        "INSERT INTO billers (code, name, protocol) VALUES ('GHOSTCO', 'GhostCo', 'REST_JSON') "
        "RETURNING id"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO biller_services (biller_id, name) VALUES (%s, 'Nothing')", (biller_id,)
    )

    catalogue = {biller["code"]: biller for biller in client.get(URL).json()}

    assert catalogue["GHOSTCO"]["adapter"] is False
    assert catalogue["ELECTROCO"]["adapter"] is True


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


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
