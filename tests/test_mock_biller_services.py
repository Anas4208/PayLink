"""The HTTP transport, driven against the real biller services.

Every other test in this suite runs the in-process fakes, which is the point of
them: no socket, no container, no waiting. That leaves the other transport
untested, and a transport nothing tests is a transport that breaks quietly while
the suite stays green.

So this module starts the services in mock_billers/ on real sockets, on ports the
operating system hands out, and pays through them with the adapters in
src/billers/remote.py. Nothing is mocked between the two: a real HTTP request
goes out and a real one comes back.

What it pins:

  * the two transports answer alike for the same payment - same outcome, same
    biller reference, same bill - so moving a biller out of the app process
    changes nothing above the adapter;
  * the failure modes the hard cases depend on survive the move to HTTP: a slow
    biller times out with the money still held and the payment still findable
    afterwards, and a refusal comes back as a refusal;
  * TopUpNet's callback arrives by itself, signed, to the route the app verifies
    it on, and arrives twice in duplicate_callback mode;
  * NetCo's batch is uploaded as CSV and answered from a result file;
  * docker-compose.yml starts the four billers, and the suite's own default is
    still the in-process fakes.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import fund_wallet

from mock_billers import aquaco, electroco, netco, topupnet
from src.api.callbacks import SIGNATURE_HEADER, _signature_is_valid
from src.billers import build_all, build_biller
from src.billers.aquaco import AquaCoBiller
from src.billers.electroco import ElectroCoBiller
from src.billers.interface import BillerTimeout, BillerUnavailable
from src.billers.models import BillerOutcome, BillRequest, PaymentRequest
from src.billers.netco import NetCoBiller
from src.billers.remote import FileCsvBiller, RestJsonBiller, SoapXmlBiller
from src.billers.state import MemoryBillerState
from src.billers.topupnet import TopUpNetBiller
from src.core import accounts, payments
from src.core.errors import AccountBlocked
from src.core.types import NewPayment

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = "PL7F3A9C2E4B18"
OTHER_REFERENCE = "PL1A2B3C4D5E6F"
ACCOUNT = "100200300"
CALLBACK_SECRET = "test-callback-secret"

SERVICES = {
    "electroco": "mock_billers.electroco",
    "aquaco": "mock_billers.aquaco",
    "topupnet": "mock_billers.topupnet",
    "netco": "mock_billers.netco",
}


# --- starting a service, and waiting for something to happen -----------------


def free_port() -> int:
    """A port the operating system says is free right now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until(condition, *, timeout: float = 10.0, interval: float = 0.02) -> None:
    """Wait for something to become true, and fail the test if it never does."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(interval)
    raise AssertionError(f"condition was still false after {timeout:g}s")


@pytest.fixture
def serve():
    """Start one mock biller service on a free port; stop it when the test ends."""
    running: list[tuple[uvicorn.Server, threading.Thread]] = []

    def _serve(app) -> str:
        port = free_port()
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
        )
        thread = threading.Thread(target=server.run, name=f"mock-biller-{port}", daemon=True)
        thread.start()
        wait_until(lambda: server.started)
        running.append((server, thread))
        return f"http://127.0.0.1:{port}"

    yield _serve

    for server, thread in running:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture(autouse=True)
def clean_biller_memory():
    """Every test starts with billers that know nothing, as the in-process ones do."""
    for module in (electroco, aquaco, topupnet):
        module.PAYMENTS.clear()
    yield
    for module in (electroco, aquaco, topupnet):
        module.PAYMENTS.clear()


class Recorder(BaseHTTPRequestHandler):
    """A stand-in for the app's callback route: it keeps what it is posted."""

    def do_POST(self) -> None:  # noqa: N802 - the name http.server calls
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.received.append((self.path, dict(self.headers), body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status": "processed"}')

    def log_message(self, *args: object) -> None:
        """Quiet: this server is a fixture, not something to watch."""


@pytest.fixture
def callback_receiver():
    """An HTTP server that records the callbacks posted to it."""
    server = HTTPServer(("127.0.0.1", 0), Recorder)
    server.received = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", server.received
    finally:
        server.shutdown()
        thread.join(timeout=5)


def payment(reference: str = REFERENCE, amount: str = "250.00") -> PaymentRequest:
    return PaymentRequest(reference=reference, account=ACCOUNT, amount=Decimal(amount))


# --- ElectroCo ---------------------------------------------------------------


def test_electroco_answers_over_http_exactly_as_the_fake_does(serve):
    """Same bill, same outcome, same biller reference: the transport changes nothing."""
    biller = RestJsonBiller(code="ELECTROCO", base_url=serve(electroco.app))
    fake = ElectroCoBiller(state=MemoryBillerState())

    bill = biller.inquiry(BillRequest(account=ACCOUNT))
    assert bill.amount == fake.inquiry(BillRequest(account=ACCOUNT)).amount == Decimal("250.00")

    over_http = biller.pay(payment())
    in_process = fake.pay(payment())
    assert over_http.outcome is BillerOutcome.ACCEPTED
    assert over_http.amount == Decimal("250.00")
    assert over_http.biller_reference == in_process.biller_reference

    # The re-query reaches the payment the first request took, in the biller's
    # own service, with no shared memory between the two requests.
    assert biller.check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED
    assert biller.check_status(OTHER_REFERENCE).outcome is BillerOutcome.NOT_FOUND


def test_electroco_pays_twice_with_one_reference_only_once(serve):
    """The same reference asked twice is the same payment, not a second charge."""
    biller = RestJsonBiller(code="ELECTROCO", base_url=serve(electroco.app))
    first = biller.pay(payment())
    second = biller.pay(payment())
    assert first.biller_reference == second.biller_reference
    assert len(electroco.PAYMENTS) == 1


def test_a_slow_electroco_times_out_and_the_payment_is_still_there(serve, monkeypatch):
    """Hard case 2 over HTTP: the deadline expires, the money stays held, the payment exists."""
    monkeypatch.setenv("MOCK_ELECTROCO_MODE", "slow")
    monkeypatch.setenv("MOCK_ELECTROCO_SLOW_SECONDS", "1.5")
    biller = RestJsonBiller(code="ELECTROCO", base_url=serve(electroco.app))

    with pytest.raises(BillerTimeout):
        biller.pay(payment(), deadline_seconds=0.2)

    # The biller took the payment before it started to wait, so the re-query a
    # minute later finds it: this is what makes the retry ladder real over HTTP.
    assert biller.check_status(REFERENCE, deadline_seconds=5.0).outcome is BillerOutcome.ACCEPTED


def test_a_slow_refusal_arrives_as_a_refusal_on_the_re_query(serve, monkeypatch):
    """Hard case 2's other half: Unknown first, then REJECTED from the re-query."""
    monkeypatch.setenv("MOCK_ELECTROCO_MODE", "slow_refuse")
    monkeypatch.setenv("MOCK_ELECTROCO_SLOW_SECONDS", "1.5")
    biller = RestJsonBiller(code="ELECTROCO", base_url=serve(electroco.app))

    with pytest.raises(BillerTimeout):
        biller.pay(payment(), deadline_seconds=0.2)

    refused = biller.check_status(REFERENCE, deadline_seconds=5.0)
    assert refused.outcome is BillerOutcome.REJECTED
    assert refused.error_code == "ELECTROCO_METER_BLOCKED"


def test_an_unreachable_biller_is_unknown_not_a_refusal():
    """A biller nobody is listening on is Unknown with the money held, never REJECTED."""
    biller = RestJsonBiller(code="ELECTROCO", base_url="http://127.0.0.1:9")
    with pytest.raises(BillerUnavailable):
        biller.pay(payment())


# --- AquaCo ------------------------------------------------------------------


def test_aquaco_refuses_anything_above_the_bill(serve):
    """Hard case 3 over HTTP: a definite refusal with a reason the core can map."""
    biller = SoapXmlBiller(code="AQUACO", base_url=serve(aquaco.app))
    bill = biller.inquiry(BillRequest(account=ACCOUNT)).amount
    assert bill == AquaCoBiller.bill_amount(ACCOUNT) == Decimal("90.00")

    refused = biller.pay(payment(amount="100.00"))
    assert refused.outcome is BillerOutcome.REJECTED
    assert refused.error_code == "AQUACO_AMOUNT_ABOVE_BILL"
    assert refused.error_message == "The amount is above the outstanding bill for this meter."

    accepted = biller.pay(payment(OTHER_REFERENCE, amount="90.00"))
    assert accepted.outcome is BillerOutcome.ACCEPTED
    assert accepted.biller_reference.startswith("AQ-")


def test_aquaco_answers_a_re_query_with_what_it_decided(serve):
    biller = SoapXmlBiller(code="AQUACO", base_url=serve(aquaco.app))
    biller.pay(payment(amount="90.00"))
    assert biller.check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED
    assert biller.check_status(OTHER_REFERENCE).outcome is BillerOutcome.NOT_FOUND


# --- TopUpNet ----------------------------------------------------------------


def signed_by_the_biller(headers: dict[str, str], body: bytes) -> bool:
    """Whether the app's own verification accepts this callback's signature."""
    received = {key.lower(): value for key, value in headers.items()}
    return _signature_is_valid(body, received[SIGNATURE_HEADER.lower()])


def test_topupnet_answers_through_its_own_callback(serve, callback_receiver, monkeypatch):
    """Hard case 6 over HTTP: the biller posts the answer, and the app can verify it."""
    receiver_url, received = callback_receiver
    monkeypatch.setenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", CALLBACK_SECRET)
    monkeypatch.setenv("PAYLINK_APP_CALLBACK_URL", f"{receiver_url}/billers/topupnet/callback")
    monkeypatch.setenv("MOCK_TOPUPNET_CALLBACK_SECONDS", "0.1")
    biller = RestJsonBiller(code="TOPUPNET", base_url=serve(topupnet.app))

    pending = biller.pay(payment(amount="50.00"))
    assert pending.outcome is BillerOutcome.PENDING
    assert pending.biller_reference.startswith("TU-")

    wait_until(lambda: len(received) == 1)
    path, headers, body = received[0]
    payload = json.loads(body)

    assert path == "/billers/topupnet/callback"
    assert payload["reference"] == REFERENCE
    assert payload["biller_reference"] == pending.biller_reference
    assert payload["status"] == "SUCCESS"
    assert payload["amount"] == "50.00"
    assert payload["event_type"] == "payment.result"
    # The signature is the one the app's route checks, so the body is exactly the
    # body it will accept: nothing about it is faked on either side.
    assert signed_by_the_biller(headers, body)

    # The biller now knows the answer too, so a re-query agrees with the callback.
    assert biller.check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED


def test_topupnet_can_deliver_the_same_callback_twice(serve, callback_receiver, monkeypatch):
    """Hard case 6's duplicate: same event_id twice, and the app must ignore the second."""
    receiver_url, received = callback_receiver
    monkeypatch.setenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", CALLBACK_SECRET)
    monkeypatch.setenv("PAYLINK_APP_CALLBACK_URL", f"{receiver_url}/billers/topupnet/callback")
    monkeypatch.setenv("MOCK_TOPUPNET_CALLBACK_SECONDS", "0.1")
    monkeypatch.setenv("MOCK_TOPUPNET_MODE", "duplicate_callback")
    biller = RestJsonBiller(code="TOPUPNET", base_url=serve(topupnet.app))

    biller.pay(payment(amount="50.00"))

    wait_until(lambda: len(received) == 2)
    first, second = (json.loads(body) for _, _, body in received[:2])
    assert first["event_id"] == second["event_id"]
    assert first["reference"] == second["reference"]


def test_topupnet_posts_nothing_without_a_secret(serve, callback_receiver, monkeypatch):
    """A callback that cannot be signed is not posted: the payment stays PENDING."""
    receiver_url, received = callback_receiver
    monkeypatch.delenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", raising=False)
    monkeypatch.setenv("PAYLINK_APP_CALLBACK_URL", f"{receiver_url}/billers/topupnet/callback")
    monkeypatch.setenv("MOCK_TOPUPNET_CALLBACK_SECONDS", "0.1")
    biller = RestJsonBiller(code="TOPUPNET", base_url=serve(topupnet.app))

    biller.pay(payment(amount="50.00"))
    time.sleep(0.5)
    assert received == []
    assert biller.check_status(REFERENCE).outcome is BillerOutcome.PENDING


# --- NetCo -------------------------------------------------------------------


def test_netco_takes_a_csv_batch_and_answers_from_the_result_file(
    serve, tmp_path, monkeypatch
):
    """The batch biller over HTTP: PENDING until the result file says otherwise."""
    monkeypatch.setenv("MOCK_NETCO_DIR", str(tmp_path))
    monkeypatch.setenv("MOCK_NETCO_SETTLE_SECONDS", "0.1")
    base = serve(netco.app)
    biller = FileCsvBiller(code="NETCO", base_url=base)

    queued = biller.pay(payment(amount="300.00"))
    assert queued.outcome is BillerOutcome.PENDING
    assert queued.raw["batch_file"] == f"payments-{time.strftime('%Y-%m-%d')}.csv"

    wait_until(lambda: biller.check_status(REFERENCE).outcome is BillerOutcome.ACCEPTED)
    accepted = biller.check_status(REFERENCE)
    assert accepted.biller_reference.startswith("NC-")
    # A result file carries no amount: the payment's own amount is the ledger's.
    assert accepted.amount == Decimal("0.00")

    # The result really is a CSV file on the biller's side, not a JSON answer
    # dressed up as one: the same text the adapter just parsed.
    results = httpx.get(f"{base}/results", timeout=5.0)
    assert results.headers["content-type"].startswith("text/csv")
    assert f"{REFERENCE},SUCCESS,{accepted.biller_reference}," in results.text


def test_netco_refuses_a_batch_when_it_is_told_to(serve, tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_NETCO_DIR", str(tmp_path))
    monkeypatch.setenv("MOCK_NETCO_SETTLE_SECONDS", "0.1")
    monkeypatch.setenv("MOCK_NETCO_MODE", "refuse")
    biller = FileCsvBiller(code="NETCO", base_url=serve(netco.app))

    biller.pay(payment(amount="300.00"))
    wait_until(lambda: biller.check_status(REFERENCE).outcome is BillerOutcome.REJECTED)
    refused = biller.check_status(REFERENCE)
    assert refused.error_code == "NETCO_REFUSED"
    assert "refused" in refused.error_message


def test_netco_does_not_queue_the_same_reference_twice(serve, tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_NETCO_DIR", str(tmp_path))
    monkeypatch.setenv("MOCK_NETCO_SETTLE_SECONDS", "30")
    biller = FileCsvBiller(code="NETCO", base_url=serve(netco.app))

    biller.pay(payment(amount="300.00"))
    biller.pay(payment(amount="300.00"))
    rows = list((tmp_path / f"payments-{time.strftime('%Y-%m-%d')}.csv").read_text().splitlines())
    assert rows == [
        "reference,account,amount,currency",
        f"{REFERENCE},{ACCOUNT},300.00,EGP",
    ]


# --- the stack, and the suite's own default ----------------------------------


def test_the_compose_file_starts_the_four_biller_services():
    """The brief's requirement, checked where a reader would look for it."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for service in SERVICES:
        assert f"\n  {service}:\n" in compose, f"docker-compose.yml has no {service} service"
        assert f"dockerfile: Dockerfile.{service}" in compose, f"{service} has no Dockerfile"
        assert (ROOT / f"Dockerfile.{service}").is_file(), f"Dockerfile.{service} is missing"
    # The app pays through them, not through the fakes inside its own process.
    assert "PAYLINK_BILLER_TRANSPORT: http" in compose
    for service, port in zip(SERVICES, ("8101", "8102", "8103", "8104"), strict=True):
        assert f"http://{service}:{port}" in compose, f"the app has no address for {service}"


def test_every_biller_module_in_the_stack_is_a_service():
    """One module per biller in mock_billers/, each with its own entry point."""
    for service, module in SERVICES.items():
        assert (ROOT / "mock_billers" / f"{service}.py").is_file(), f"mock_billers/{service}.py"
        assert module == f"mock_billers.{service}"


def test_the_test_suite_keeps_the_in_process_fakes_by_default(monkeypatch):
    """The default transport is the fakes, so nothing about this suite got slower."""
    monkeypatch.delenv("PAYLINK_BILLER_TRANSPORT", raising=False)
    assert isinstance(build_biller("ELECTROCO"), ElectroCoBiller)
    assert isinstance(build_biller("TOPUPNET"), TopUpNetBiller)
    assert isinstance(build_biller("NETCO"), NetCoBiller)

    monkeypatch.setenv("PAYLINK_BILLER_TRANSPORT", "http")
    assert isinstance(build_biller("ELECTROCO"), RestJsonBiller)
    assert isinstance(build_biller("AQUACO"), SoapXmlBiller)
    assert isinstance(build_biller("TOPUPNET"), RestJsonBiller)
    assert isinstance(build_all()["NETCO"], FileCsvBiller)


def test_the_transport_refuses_a_name_it_does_not_know(monkeypatch):
    monkeypatch.setenv("PAYLINK_BILLER_TRANSPORT", "carrier-pigeon")
    with pytest.raises(ValueError, match="PAYLINK_BILLER_TRANSPORT"):
        build_biller("ELECTROCO")


# --- the fraud chain, with the billers on the HTTP transport -----------------


def test_a_fraud_refusal_never_reaches_the_biller_over_http(conn, seeded, ledger, monkeypatch):
    """A blocked account is refused in the core, before any biller is asked.

    The biller's address here is a dead port on purpose. If the fraud chain let
    the payment through, the HTTP adapter would raise BillerUnavailable and the
    payment would end up Unknown with the money held; a refusal from the chain
    instead means the biller was never contacted, which is the behaviour the
    in-process transport has and the one this transport has to keep.
    """
    monkeypatch.setenv("PAYLINK_BILLER_TRANSPORT", "http")
    monkeypatch.setenv("PAYLINK_TOPUPNET_URL", "http://127.0.0.1:9")
    fund_wallet(conn, seeded.customer_wallet, Decimal("1000.00"))
    accounts.block_account(conn, seeded.customer_id, reason="fraud review")

    biller = build_biller("TOPUPNET")
    assert isinstance(biller, RestJsonBiller)

    with pytest.raises(AccountBlocked) as refused:
        payments.pay_bill(
            conn,
            NewPayment(
                customer_id=seeded.customer_id,
                service_id=seeded.service_id,
                amount=Decimal("250.00"),
                account="01001234567",
                idempotency_key="fraud-refusal-over-http",
                request_hash="hash",
            ),
            biller,
        )

    assert "blocked" in str(refused.value)
    # Nothing was written, and the wallet was not touched: the refusal came
    # before the hold, exactly as it does in process.
    assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 0
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("1000.00")
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
