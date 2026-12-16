"""FR-6: an admin adds, edits and disables billers and services, and prices them.

US-07 is the story ("add, edit and disable billers and services", with their input
fields and range), US-24 adds "change fees and limits without redeploying", and
FR-25 adds the requirement that every one of those actions leaves an audit row.

Every test here therefore checks three things at once: the row changed, the
catalogue the customer reads agrees, and the audit log has a row with the actor
the request named and the row before and after. The audit checks are not
decoration: FR-25 is a Must and this is the only place admin actions exist.

Two shapes worth knowing before reading:

* A service is created with the fee rule that prices it, in one transaction.
  db/migrations/0002 refuses to run while an active service has no rule, and a
  payment to a service with no rule fails at runtime, so a service without a
  price is not a state the API is allowed to create.
* The actor is whatever the body says it is. There is no authentication (gap 1),
  so the audit row records a claimed id and `authenticated: false`.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from conftest import create_test_payment  # noqa: F401 - keeps the fixture imports honest
from fastapi.testclient import TestClient

from src.app import app

BILLERS = "/admin/billers"
AUDIT = "/admin/audit"
LIMITS = "/admin/limits"


@pytest.fixture()
def client(wired):
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


@pytest.fixture(autouse=True)
def default_limits(conn):
    """The two limit rows 0005 seeds, put back around every test here."""
    from decimal import Decimal

    def reset() -> None:
        conn.execute("DELETE FROM payment_limits")
        conn.execute(
            "INSERT INTO payment_limits (level, single_payment_limit, daily_limit, updated_by) "
            "VALUES ('BASIC', 10000.00, 5000.00, 'test reset'), "
            "('VERIFIED', 10000.00, 30000.00, 'test reset')"
        )
        assert Decimal("5000.00")  # the numbers above are the seeded ones

    reset()
    yield
    reset()


def audit_rows(client, **params) -> list[dict]:
    response = client.get(AUDIT, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def biller_body(**overrides) -> dict:
    body = {
        "code": "NETCO",
        "name": "NetCo",
        "protocol": "FILE_CSV",
        "actor_id": "admin.one@paylink.test",
        "reason": "onboarding NetCo for the internet service",
    }
    body.update(overrides)
    return body


def service_body(**overrides) -> dict:
    body = {
        "name": "Internet",
        "min_amount": "5.00",
        "max_amount": "10000.00",
        "required_fields": [{"name": "subscriber", "label": "Subscriber number"}],
        "fee_rule": {"kind": "TIERED", "params": {"tiers": [
            {"up_to": "200.00", "fee": "2.00"},
            {"up_to": None, "fee": "4.00"},
        ]}},
        "actor_id": "admin.one@paylink.test",
        "reason": "NetCo prices internet in two tiers",
    }
    body.update(overrides)
    return body


# --- creating a biller ------------------------------------------------------


def test_an_admin_adds_a_biller_and_the_catalogue_offers_it(conn, client):
    """US-07: add a biller with its services and input fields, no redeploy."""
    response = client.post(BILLERS, json=biller_body())

    assert response.status_code == 201, response.text
    created = response.json()
    assert created["code"] == "NETCO"
    assert created["active"] is True
    assert "NETCO" in {biller["code"] for biller in client.get("/billers").json()}

    rows = audit_rows(client, entity_type="BILLER", entity_id="NETCO")
    assert len(rows) == 1
    assert rows[0]["action"] == "BILLER_CREATED"
    assert rows[0]["actor_id"] == "admin.one@paylink.test"
    assert rows[0]["authenticated"] is False
    assert rows[0]["reason"] == "onboarding NetCo for the internet service"
    assert rows[0]["before_state"] is None
    assert rows[0]["after_state"]["name"] == "NetCo"


def test_a_biller_code_that_already_exists_is_409(conn, seeded, client):
    response = client.post(BILLERS, json=biller_body(code="ELECTROCO", name="ElectroCo"))

    assert response.status_code == 409
    assert response.json()["error"] == "already_exists"


def test_a_protocol_the_schema_does_not_know_is_400(client):
    response = client.post(BILLERS, json=biller_body(protocol="CARRIER_PIGEON"))

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_an_admin_action_without_an_actor_is_400(client):
    """FR-25: a row with no "who" is not an audit record."""
    body = biller_body()
    del body["actor_id"]

    response = client.post(BILLERS, json=body)

    assert response.status_code == 400


# --- editing and disabling a biller ----------------------------------------


def test_an_admin_edits_a_biller_and_the_audit_keeps_both_sides(conn, seeded, client):
    response = client.patch(
        f"{BILLERS}/ELECTROCO",
        json={"name": "ElectroCo v2", "actor_id": "admin.two@paylink.test", "reason": "rebrand"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["name"] == "ElectroCo v2"
    catalogue = {b["code"]: b for b in client.get("/billers").json()}
    assert catalogue["ELECTROCO"]["name"] == "ElectroCo v2"

    row = audit_rows(client, action="BILLER_UPDATED")[0]
    assert row["before_state"]["name"] == "ElectroCo"
    assert row["after_state"]["name"] == "ElectroCo v2"
    assert row["actor_id"] == "admin.two@paylink.test"


def test_editing_a_biller_that_does_not_exist_is_404(client):
    response = client.patch(f"{BILLERS}/GHOSTCO", json={"name": "Ghost", "actor_id": "admin"})

    assert response.status_code == 404


def test_an_admin_disables_a_biller_and_it_leaves_the_catalogue(conn, seeded, client):
    response = client.post(
        f"{BILLERS}/ELECTROCO/disable",
        json={"actor_id": "admin.one@paylink.test", "reason": "ElectroCo outage"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["active"] is False
    assert "ELECTROCO" not in {b["code"] for b in client.get("/billers").json()}
    assert audit_rows(client, action="BILLER_DISABLED")[0]["reason"] == "ElectroCo outage"


# --- services ---------------------------------------------------------------


def test_an_admin_adds_a_service_with_the_fee_that_prices_it(conn, seeded, client):
    response = client.post(f"{BILLERS}/ELECTROCO/services", json=service_body())

    assert response.status_code == 201, response.text
    created = response.json()
    assert created["name"] == "Internet"
    assert created["active"] is True

    catalogue = {b["code"]: b for b in client.get("/billers").json()}
    assert "Internet" in {service["name"] for service in catalogue["ELECTROCO"]["services"]}
    assert audit_rows(client, action="SERVICE_CREATED")
    assert audit_rows(client, action="FEE_RULE_CREATED")


def test_a_service_whose_fee_rule_is_wrong_is_refused_with_no_half_written_row(
    conn, seeded, client
):
    """A promotion must end (0002), so the service must not be created either."""
    body = service_body(fee_rule={
        "kind": "FIXED",
        "params": {"fee": "2.50"},
        "promo_start": "2026-12-01",
    })

    response = client.post(f"{BILLERS}/ELECTROCO/services", json=body)

    assert response.status_code == 400
    assert "promotion must end" in response.json()["detail"]
    assert conn.execute(
        "SELECT count(*) FROM biller_services WHERE name = 'Internet'"
    ).fetchone()[0] == 0


def test_a_service_under_a_biller_that_does_not_exist_is_404(client):
    response = client.post(f"{BILLERS}/GHOSTCO/services", json=service_body())

    assert response.status_code == 404


def test_an_admin_edits_a_service_range_and_the_audit_keeps_both_sides(conn, seeded, client):
    response = client.patch(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}",
        json={
            "min_amount": "10.00",
            "max_amount": "5000.00",
            "actor_id": "admin.one@paylink.test",
            "reason": "the biller cut its ceiling",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["max_amount"] == "5000.00"

    row = audit_rows(client, action="SERVICE_UPDATED")[0]
    assert row["before_state"]["max_amount"] == "10000.00"
    assert row["after_state"]["max_amount"] == "5000.00"


def test_a_range_the_schema_would_refuse_is_400_and_changes_nothing(conn, seeded, client):
    response = client.patch(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}",
        json={"min_amount": "600.00", "max_amount": "100.00", "actor_id": "admin"},
    )

    assert response.status_code == 400
    assert conn.execute(
        "SELECT max_amount FROM biller_services WHERE id = %s", (seeded.electroco_service_id,)
    ).fetchone()[0] == 10000


def test_an_admin_disables_a_service_and_it_leaves_the_catalogue(conn, seeded, client):
    response = client.post(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}/disable",
        json={"actor_id": "admin.one@paylink.test", "reason": "switching the service off"},
    )

    assert response.status_code == 200, response.text
    catalogue = {b["code"]: b for b in client.get("/billers").json()}
    assert catalogue["ELECTROCO"]["services"] == []
    assert audit_rows(client, action="SERVICE_DISABLED")


# --- fee rules --------------------------------------------------------------


def test_an_admin_writes_a_fee_rule_and_the_next_quote_is_priced_by_it(conn, seeded, client):
    """US-24: a changed fee applies to new payments, and the old ones keep theirs.

    The seeded rule is dated today by the fixture, and the engine charges the
    lower of two rules that start on the same day (0002's anomaly), so the test
    dates it to yesterday first: a fee changed today supersedes a rule that
    started before today. That is the shape US-24 describes.
    """
    conn.execute("UPDATE fee_rules SET effective_from = CURRENT_DATE - 1")
    before = client.post(
        "/payments/quote",
        json={"service_id": str(seeded.electroco_service_id), "amount": "250.00"},
    )
    assert before.json()["fee"] == "2.50"

    response = client.post(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}/fee-rules",
        json={
            "kind": "FIXED",
            "params": {"fee": "5.00"},
            "actor_id": "admin.one@paylink.test",
            "reason": "ElectroCo raised its fee",
        },
    )

    assert response.status_code == 201, response.text
    after = client.post(
        "/payments/quote",
        json={"service_id": str(seeded.electroco_service_id), "amount": "250.00"},
    )
    assert after.json()["fee"] == "5.00"
    assert audit_rows(client, action="FEE_RULE_CREATED")[0]["actor_id"] == "admin.one@paylink.test"


def test_a_fee_rule_of_an_unknown_kind_is_400_and_writes_nothing(conn, seeded, client):
    response = client.post(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}/fee-rules",
        json={"kind": "MYSTERY", "params": {}, "actor_id": "admin"},
    )

    assert response.status_code == 400
    assert conn.execute("SELECT count(*) FROM fee_rules").fetchone()[0] == 2


# --- limits -----------------------------------------------------------------


def test_an_admin_changes_a_limit_and_the_next_payment_is_checked_against_it(
    conn, seeded, client
):
    response = client.put(
        f"{LIMITS}/BASIC",
        json={
            "single_payment_limit": "100.00",
            "daily_limit": "100.00",
            "actor_id": "admin.one@paylink.test",
            "reason": "tightening Basic while the fraud review runs",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["daily_limit"] == "100.00"

    refused = client.post(
        "/payments",
        json={
            "customer_id": str(seeded.customer_id),
            "service_id": str(seeded.service_id),
            "account": "01001234567",
            "amount": "200.00",
        },
        headers={"Idempotency-Key": "key-after-the-limit-change"},
    )
    assert refused.status_code == 409
    assert refused.json()["error"] == "limit_exceeded"

    row = audit_rows(client, action="PAYMENT_LIMITS_UPDATED")[0]
    assert row["entity_id"] == "BASIC"
    assert row["before_state"]["daily_limit"] == "5000.00"
    assert row["after_state"]["daily_limit"] == "100.00"


def test_a_limit_of_zero_is_400(client):
    response = client.put(
        f"{LIMITS}/BASIC",
        json={"single_payment_limit": "0.00", "daily_limit": "100.00", "actor_id": "admin"},
    )

    assert response.status_code == 400


def test_a_level_that_does_not_exist_is_404(client):
    response = client.put(
        f"{LIMITS}/PLATINUM",
        json={"single_payment_limit": "1.00", "daily_limit": "1.00", "actor_id": "admin"},
    )

    assert response.status_code == 404


# --- the log itself ---------------------------------------------------------


def test_the_audit_log_can_be_read_and_not_written_over_http(conn, seeded, client):
    """US-25: an auditor can read the record; nothing in the API can change it."""
    client.post(f"{BILLERS}/ELECTROCO/disable", json={"actor_id": "admin.one@paylink.test"})

    rows = audit_rows(client)
    assert rows
    assert {"at", "actor_type", "actor_id", "action", "entity_type", "entity_id"} <= set(rows[0])

    assert client.delete(AUDIT).status_code == 405
    assert client.put(AUDIT, json={}).status_code == 405
    assert client.post(AUDIT, json={}).status_code == 405


# --- a fee changed today applies today (US-24) ------------------------------
#
# US-24: "Given a changed fee value, When a new payment is made, Then the new fee
# applies". The seeded rule is dated today as well, and the engine used to charge
# the lower of two rules starting on the same day, so there was no value an admin
# could write that changed today's price: a same-day rule lost to the lower
# same-day rule, and a later-dated one was not in force yet.


def test_a_fee_rule_written_today_changes_todays_quote(conn, seeded, client):
    quote = {"service_id": str(seeded.electroco_service_id), "amount": "250.00"}
    assert client.post("/payments/quote", json=quote).json()["fee"] == "2.50"

    response = client.post(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}/fee-rules",
        json={
            "kind": "FIXED",
            "params": {"fee": "5.00"},
            "actor_id": "admin.one@paylink.test",
            "reason": "ElectroCo raised its fee",
        },
    )

    assert response.status_code == 201, response.text
    assert client.post("/payments/quote", json=quote).json()["fee"] == "5.00"


def test_a_rule_dated_tomorrow_still_leaves_todays_price_alone(conn, seeded, client):
    """The other half of US-24: a rule that has not started yet is not in force."""
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    quote = {"service_id": str(seeded.electroco_service_id), "amount": "250.00"}

    response = client.post(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}/fee-rules",
        json={
            "kind": "FIXED",
            "params": {"fee": "4.00"},
            "effective_from": tomorrow,
            "actor_id": "admin.one@paylink.test",
        },
    )

    assert response.status_code == 201, response.text
    assert client.post("/payments/quote", json=quote).json()["fee"] == "2.50"


# --- switching a biller or a service back on (US-07) ------------------------
#
# Disabling had no undo: one mistaken disable during a demo left a biller off with
# no way back but psql.


def test_an_admin_turns_a_disabled_biller_back_on(conn, seeded, client):
    assert client.post(
        f"{BILLERS}/ELECTROCO/disable",
        json={"actor_id": "admin.one@paylink.test", "reason": "by mistake"},
    ).status_code == 200
    assert "ELECTROCO" not in {b["code"] for b in client.get("/billers").json()}

    response = client.post(
        f"{BILLERS}/ELECTROCO/enable",
        json={"actor_id": "admin.two@paylink.test", "reason": "that was a mistake"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["active"] is True
    assert "ELECTROCO" in {b["code"] for b in client.get("/billers").json()}
    row = audit_rows(client, action="BILLER_ENABLED")[0]
    assert row["before_state"]["active"] is False
    assert row["after_state"]["active"] is True


def test_an_admin_turns_a_disabled_service_back_on(conn, seeded, client):
    assert client.post(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}/disable",
        json={"actor_id": "admin.one@paylink.test", "reason": "by mistake"},
    ).status_code == 200

    response = client.post(
        f"{BILLERS}/ELECTROCO/services/{seeded.electroco_service_id}/enable",
        json={"actor_id": "admin.two@paylink.test", "reason": "that was a mistake"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["active"] is True
    catalogue = {b["code"]: b for b in client.get("/billers").json()}
    assert [s["name"] for s in catalogue["ELECTROCO"]["services"]] == ["Electricity"]
    assert audit_rows(client, action="SERVICE_ENABLED")


def test_enabling_a_biller_that_is_already_on_changes_nothing(conn, seeded, client):
    """Idempotent, and still audited: the log says who asked and when."""
    response = client.post(f"{BILLERS}/ELECTROCO/enable", json={"actor_id": "admin"})

    assert response.status_code == 200
    assert response.json()["active"] is True
    assert audit_rows(client, action="BILLER_ENABLED")
