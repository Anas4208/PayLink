"""The biller state that has to outlive one request.

Hard case 2 and hard case 6 both need a biller that remembers a payment after the
request that made it has returned. A request builds its own adapter
(src/api/routing.py), so the memory cannot live in the adapter: it lives in a
store the registry injects (src/billers/state.py), and these tests hold down the
three properties the rest of the fix rests on:

  one store, one answer        two adapters on one store know the same payment;
  one directory, two processes a file store is shared by every reader of it;
  resettable                   a test can empty it, and nothing leaks between
                               tests (conftest empties it around every one).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from api_support import funded, idempotent, payment_body
from conftest import REFERENCE
from fastapi.testclient import TestClient

from src.app import app
from src.billers import build_biller, reset_billers
from src.billers.electroco import ElectroCoBiller
from src.billers.models import BillerOutcome, PaymentRequest
from src.billers.state import FileBillerState, MemoryBillerState


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def payment(reference: str = REFERENCE, amount: str = "250.00") -> PaymentRequest:
    return PaymentRequest(reference=reference, account="EL-100010", amount=Decimal(amount))


# --- one store, one answer --------------------------------------------------


def test_two_adapters_on_one_store_know_the_same_payment():
    """Two requests, two adapters, one payment: the second one can answer for it."""
    state = MemoryBillerState()
    taken = build_biller("ELECTROCO", state=state)
    taken.pay(payment())

    requery = build_biller("ELECTROCO", state=state)

    assert requery.check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED


def test_an_adapter_built_without_a_store_keeps_its_own():
    """A test that builds an adapter directly gets the isolation it expects."""
    first = ElectroCoBiller()
    first.pay(payment())

    assert ElectroCoBiller().check_status(REFERENCE).outcome is BillerOutcome.NOT_FOUND


def test_the_registry_hands_every_biller_the_same_store():
    """One store, not one per biller: the registry owns it, the adapters share it."""
    assert build_biller("ELECTROCO").state is build_biller("AQUACO").state
    assert build_biller("ELECTROCO").state is build_biller("TOPUPNET").state


def test_a_store_on_a_directory_is_shared_by_every_reader_of_it(tmp_path):
    """Two stores on one directory are two processes on one directory.

    This is what the Compose stack needs: the API takes the payment, the
    reconciliation worker runs the retry in another process, and both mount
    PAYLINK_BILLER_STATE_DIR.
    """
    api_side = ElectroCoBiller(state=FileBillerState(tmp_path))
    api_side.pay(payment())

    worker_side = ElectroCoBiller(state=FileBillerState(tmp_path))

    assert worker_side.check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED
    assert list(tmp_path.glob("*.json")), "nothing was written to the shared directory"


def test_a_file_store_keeps_two_billers_apart(tmp_path):
    """One directory, two billers: the books are keyed, so they cannot collide."""
    electroco = ElectroCoBiller(state=FileBillerState(tmp_path))
    electroco.pay(payment())

    topupnet = build_biller("TOPUPNET", state=FileBillerState(tmp_path))

    assert topupnet.check_status(REFERENCE).outcome is BillerOutcome.NOT_FOUND


# --- two requests, one state ------------------------------------------------


def test_a_payment_taken_by_one_request_is_known_to_the_next(wired, conn, seeded, client):
    """The read that support runs after a payment is a second request.

    POST /payments/pay takes the payment, GET /payments/{reference}/biller-status
    asks the biller about it. Before the state was shared, the second request
    built an adapter that had never seen the payment and answered NOT_FOUND, which
    is the same fault that made the retry ladder inert.
    """
    funded(conn, seeded, Decimal("1000.00"))
    body = payment_body(seeded, service_id=seeded.electroco_service_id, account="EL-100010")

    paid = client.post("/payments/pay", json=body, headers=idempotent("state-1"))

    assert paid.status_code == 200
    assert paid.json()["state"] == "COMPLETED"
    status = client.get(f"/payments/{paid.json()['reference']}/biller-status")
    assert status.status_code == 200
    assert status.json()["outcome"] == "ACCEPTED"
    assert status.json()["biller_reference"] == paid.json()["biller_reference"]


# --- and it is resettable ---------------------------------------------------


def test_reset_billers_forgets_every_payment():
    build_biller("ELECTROCO").pay(payment())
    assert build_biller("ELECTROCO").check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED

    reset_billers()

    assert build_biller("ELECTROCO").check_status(REFERENCE).outcome is BillerOutcome.NOT_FOUND


def test_state_is_reset_between_tests_this_one_leaves_a_payment():
    """Half of the isolation proof: this test leaves a payment behind."""
    build_biller("ELECTROCO").pay(payment())

    assert build_biller("ELECTROCO").check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED


def test_state_is_reset_between_tests_this_one_finds_nothing():
    """The other half: the next test does not find it (conftest resets between)."""
    assert build_biller("ELECTROCO").check_status(REFERENCE).outcome is BillerOutcome.NOT_FOUND


def test_a_reset_store_is_empty_rather_than_deleted(tmp_path):
    """The file store can be emptied and used again, which is what reset does."""
    state = FileBillerState(tmp_path)
    ElectroCoBiller(state=state).pay(payment())

    state.clear()

    assert state.read("electroco-v1-results") == {}
    assert count_files(tmp_path) == 0


def count_files(directory) -> int:
    return len(list(directory.glob("*.json")))
