"""Hard case 6: the asynchronous answer, produced and delivered by us.

Brief section 2.7 case 6: "TopUpNet sends a duplicate callback -> the second one
is ignored." Before a duplicate there has to be a first delivery, and nothing in
the running stack ever produced one: the adapter queued the callback inside the
object that took the payment, that object died with the request, and the payment
waited in SentToBiller for a person to post a signed body by hand.

The tests are in three layers:

  the biller that took the payment is the one that answers it  (two requests)
  the app's dispatcher delivers it to the real callback route  (over HTTP)
  and it still does when the app runs under uvicorn            (not in-process)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import threading
import time
from decimal import Decimal

import httpx
import pytest
import uvicorn
from api_support import funded, idempotent, payment_body
from conftest import FEE, Seeded, count, ledger_balance
from fastapi.testclient import TestClient

from src.app import app
from src.billers import build_biller
from src.billers.models import CallbackEvent

SECRET = "topupnet-callback-secret"
URL = "/billers/topupnet/callback"
PAY = "/payments/pay"


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", SECRET)
    return db_url


def body_for(event: CallbackEvent, *, amount: str | None = None) -> bytes:
    """The callback body, written out the way TopUpNet's own documentation has it."""
    return json.dumps(
        {
            "event_id": event.event_id,
            "event_type": "payment.result",
            "reference": event.reference,
            "biller_reference": event.biller_reference,
            "status": "SUCCESS",
            "amount": amount or format(Decimal(event.amount), "f"),
            "currency": "EGP",
            "occurred_at": "2026-12-16T20:00:00Z",
        }
    ).encode("utf-8")


def signed(raw: bytes) -> dict[str, str]:
    digest = hmac.new(SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return {"X-TopUpNet-Signature": f"sha256={digest}", "Content-Type": "application/json"}


def posting(client: TestClient, answers: list | None = None):
    """The dispatcher's transport, pointed at the test client instead of the network."""

    def post(url: str, body: bytes, headers: dict[str, str]) -> int:
        response = client.post(url, content=body, headers=headers)
        if answers is not None:
            answers.append(response.json())
        return response.status_code

    return post


def pay_a_topup(conn, seeded: Seeded, client: TestClient, key: str) -> dict:
    """A funded wallet and a top-up the biller has taken and not yet answered."""
    funded(conn, seeded, Decimal("1000.00"))
    response = client.post(PAY, json=payment_body(seeded), headers=idempotent(key))
    assert response.status_code == 200
    return response.json()


def charges(conn, payment_id: str) -> int:
    return conn.execute(
        "SELECT count(*) FROM ledger_entries WHERE payment_id = %s AND entry_type = 'CHARGE'",
        (payment_id,),
    ).fetchone()[0]


# --- the biller that took the payment is the one that answers it ------------


def test_the_biller_that_took_the_payment_is_the_one_that_answers_it(
    wired, conn, seeded, client
):
    """Two requests: one takes the payment, the next asks the biller for its answer."""
    paid = pay_a_topup(conn, seeded, client, "case6-same-biller")
    assert paid["state"] == "SENT_TO_BILLER"
    reference = paid["reference"]

    # A second request, and the adapter it builds for itself.
    biller = build_biller("TOPUPNET")
    answers = []

    def deliver(event: CallbackEvent) -> None:
        raw = body_for(event)
        answers.append(client.post(URL, content=raw, headers=signed(raw)).json())

    delivered = biller.deliver_callbacks(deliver)

    assert delivered == 1, "the second request's adapter did not know the payment"
    assert answers == [{"status": "processed"}]
    assert client.get(f"/payments/{reference}").json()["state"] == "COMPLETED"


# --- the dispatcher is what delivers it in the running stack ----------------


def test_the_dispatcher_delivers_the_answer_to_the_callback_route(
    wired, conn, seeded, client, ledger
):
    from src.api.callback_delivery import CallbackDispatcher

    paid = pay_a_topup(conn, seeded, client, "case6-dispatched")
    assert paid["state"] == "SENT_TO_BILLER"
    reference = paid["reference"]

    delivered = CallbackDispatcher(base_url="", post=posting(client)).deliver_once()

    assert delivered == 1
    settled = client.get(f"/payments/{reference}").json()
    assert settled["state"] == "COMPLETED"
    assert settled["biller_reference"].startswith("TU-")
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger_balance(conn, seeded.platform_wallet, "AVAILABLE") == FEE


def test_a_duplicate_callback_is_ignored_logged_and_changes_nothing(
    wired, conn, seeded, client, monkeypatch
):
    """The brief's case 6: the same event twice, and the second one is recorded."""
    from src.api.callback_delivery import CallbackDispatcher

    monkeypatch.setenv("PAYLINK_TOPUPNET_MODE", "duplicate_callback")
    paid = pay_a_topup(conn, seeded, client, "case6-duplicate")
    reference = paid["reference"]
    payment_id = paid["id"]
    answers: list[dict] = []

    delivered = CallbackDispatcher(base_url="", post=posting(client, answers)).deliver_once()

    assert delivered == 2, "the biller delivers the same event twice in this mode"
    assert answers == [{"status": "processed"}, {"status": "duplicate"}]
    assert count(conn, "processed_callbacks") == 1
    assert charges(conn, payment_id) == 1
    assert client.get(f"/payments/{reference}").json()["state"] == "COMPLETED"
    # Ignored is not silent: the duplicate has an audit row of its own, and the
    # payment is named on it.
    duplicates = conn.execute(
        "SELECT entity_id, reason FROM audit_log WHERE action = 'CALLBACK_DUPLICATE'"
    ).fetchall()
    assert len(duplicates) == 1
    assert duplicates[0][0] == payment_id
    assert reference in duplicates[0][1]


def test_an_answer_that_disagrees_with_the_amount_moves_nothing(
    wired, conn, seeded, client
):
    """A signed callback for the right reference and the wrong amount is ignored."""
    paid = pay_a_topup(conn, seeded, client, "case6-mismatch")
    reference = paid["reference"]
    event = build_biller("TOPUPNET").take_callbacks()[0]

    raw = body_for(event, amount="251.00")
    response = client.post(URL, content=raw, headers=signed(raw))

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "reason": "amount_mismatch"}
    assert client.get(f"/payments/{reference}").json()["state"] == "SENT_TO_BILLER"
    assert charges(conn, paid["id"]) == 0


def test_an_unsigned_callback_is_refused_and_the_payment_waits(
    wired, conn, seeded, client
):
    """Only TopUpNet can answer: a body nobody signed changes nothing."""
    paid = pay_a_topup(conn, seeded, client, "case6-unsigned")
    event = build_biller("TOPUPNET").take_callbacks()[0]

    response = client.post(URL, content=body_for(event))

    assert response.status_code == 401
    assert client.get(f"/payments/{paid['reference']}").json()["state"] == "SENT_TO_BILLER"


# --- and it works when the app runs under uvicorn ---------------------------


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_start(server: uvicorn.Server, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if server.started:
            return True
        time.sleep(0.05)
    return False


def wait_for_state(base: str, reference: str, wanted: str, *, seconds: float) -> str:
    deadline = time.monotonic() + seconds
    state = "?"
    while time.monotonic() < deadline:
        state = httpx.get(f"{base}/payments/{reference}").json()["state"]
        if state == wanted:
            return state
        time.sleep(0.1)
    return state


def test_the_callback_is_delivered_while_the_app_runs_under_uvicorn(
    db_url, conn, seeded, monkeypatch
):
    """The real thing: uvicorn, the lifespan dispatcher, and HTTP to our own route.

    A test client runs the app in one process and lets a test drive the delivery
    by hand. This one starts the server the way the container does, posts a
    top-up, and waits for the payment to settle without touching anything else.
    """
    funded(conn, seeded, Decimal("1000.00"))
    port = free_port()
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", SECRET)
    monkeypatch.setenv("PAYLINK_CALLBACK_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("PAYLINK_CALLBACK_DELIVERY_SECONDS", "0.1")

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, name="uvicorn-test", daemon=True)
    thread.start()
    try:
        assert wait_for_start(server), "uvicorn did not start"
        base = f"http://127.0.0.1:{port}"
        paid = httpx.post(
            f"{base}{PAY}", json=payment_body(seeded), headers=idempotent("case6-uvicorn")
        )
        assert paid.status_code == 200
        assert paid.json()["state"] == "SENT_TO_BILLER"
        reference = paid.json()["reference"]

        state = wait_for_state(base, reference, "COMPLETED", seconds=15)

        assert state == "COMPLETED", f"the callback was never delivered: {state}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
