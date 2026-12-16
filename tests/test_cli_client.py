"""The command-line client is a client: it speaks HTTP and nothing else.

These tests run it against a stub HTTP server, so what they check is the request
it sends and what it prints, with no app, no database and no network. That is
also how they prove the client is a client: the module must not import anything
from ``src``, or a change to the money core could break the one piece of the
system that is supposed to stand outside it.
"""

from __future__ import annotations

import ast
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from scripts import paylink

MODULE = Path(paylink.__file__)


class StubApi:
    """A recording HTTP server: canned answers keyed by (method, path)."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answers: dict[tuple[str, str], tuple[int, dict]] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def handle_one(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                path = self.path.split("?")[0]
                stub.requests.append(
                    {
                        "method": self.command,
                        "path": path,
                        "query": self.path,
                        "headers": dict(self.headers),
                        "body": json.loads(raw) if raw else None,
                    }
                )
                status, body = stub.answers.get(
                    (self.command, path), (404, {"error": "not_found", "detail": path})
                )
                payload = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = handle_one
            do_POST = handle_one

            def log_message(self, *args) -> None:  # keep the test output clean
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def answer(self, method: str, path: str, body: dict, status: int = 200) -> None:
        self.answers[(method, path)] = (status, body)

    def last(self) -> dict:
        return self.requests[-1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    api = StubApi()
    yield api
    api.close()


CUSTOMER = {
    "id": "d22c960b-4918-42a0-b2f2-457147f994c0",
    "phone": "+201000000001",
    "level": "BASIC",
    "blocked": False,
    "blocked_until": None,
    "created_at": "2026-12-16T21:20:26.818544+02:00",
    "wallet_id": "31b88632-3c69-4d3f-9e17-834d0765e9db",
}

PAYMENT = {
    "id": "1660e17d-1c0b-40f3-b481-25589ecd3c2f",
    "reference": "PL42C6E91D7E82",
    "state": "COMPLETED",
    "customer_id": CUSTOMER["id"],
    "agent_id": None,
    "service_id": "04c3a502-d40e-4662-9586-f6c3379b7d89",
    "account": "100200300",
    "amount": "250.00",
    "fee": "2.50",
    "total": "252.50",
    "currency": "EGP",
    "biller_reference": "EL-D3D761676F",
    "error_code": None,
    "error_message": None,
    "next_check_at": None,
    "check_attempts": 0,
    "created_at": "2026-12-16T21:20:26.998470+02:00",
    "updated_at": "2026-12-16T21:20:26.998470+02:00",
}


def test_register_posts_the_phone_and_prints_the_wallet(stub, capsys):
    stub.answer("POST", "/customers", CUSTOMER, status=201)

    assert paylink.main(["register", "--phone", "+201000000001", "--password", "secret123",
                         "--base-url", stub.url]) == 0

    assert stub.last()["body"] == {"phone": "+201000000001", "password": "secret123"}
    printed = capsys.readouterr().out
    assert CUSTOMER["wallet_id"] in printed
    assert CUSTOMER["id"] in printed


def test_pay_sends_a_two_decimal_amount_and_the_idempotency_header(stub, capsys):
    stub.answer("POST", "/payments/pay", PAYMENT)

    code = paylink.main(
        [
            "pay",
            "--customer-id", CUSTOMER["id"],
            "--service-id", PAYMENT["service_id"],
            "--account", "100200300",
            "--amount", "250",
            "--idempotency-key", "demo-1",
            "--base-url", stub.url,
        ]
    )

    assert code == 0
    request = stub.last()
    assert request["body"]["amount"] == "250.00", "money goes on the wire as an exact string"
    assert request["headers"]["Idempotency-Key"] == "demo-1"
    printed = capsys.readouterr().out
    assert PAYMENT["reference"] in printed
    assert "COMPLETED" in printed
    assert "252.50 EGP" in printed


def test_pay_generates_an_idempotency_key_when_none_is_given(stub):
    stub.answer("POST", "/payments/pay", PAYMENT)

    paylink.main(
        [
            "pay",
            "--customer-id", CUSTOMER["id"],
            "--service-id", PAYMENT["service_id"],
            "--account", "100200300",
            "--amount", "250.00",
            "--base-url", stub.url,
        ]
    )

    assert len(stub.last()["headers"]["Idempotency-Key"]) == 32


def test_a_refusal_exits_non_zero_and_says_which_code_and_why(stub, capsys):
    stub.answer(
        "POST",
        "/payments/pay",
        {
            "error": "insufficient_funds",
            "detail": "the wallet holds 247.50 EGP and this payment needs 402.50 EGP",
        },
        status=409,
    )

    code = paylink.main(
        [
            "pay",
            "--customer-id", CUSTOMER["id"],
            "--service-id", PAYMENT["service_id"],
            "--account", "100200300",
            "--amount", "400.00",
            "--base-url", stub.url,
        ]
    )

    assert code == 1
    error = capsys.readouterr().err
    assert "insufficient_funds" in error
    assert "247.50 EGP" in error
    assert "409" in error


def test_a_refused_payment_exits_non_zero_even_though_the_api_answered_200(stub, capsys):
    """A refused payment is a row with a reason, not an HTTP error.

    The API answers 200 for it, so a client that only looked at the status code
    would report a bill as paid when the wallet was short.
    """
    stub.answer(
        "POST",
        "/payments/pay",
        dict(
            PAYMENT,
            state="REJECTED",
            biller_reference=None,
            error_code="INSUFFICIENT_FUNDS",
            error_message="needs 402.50, the wallet has 247.50 available",
        ),
    )

    code = paylink.main(
        [
            "pay",
            "--customer-id", CUSTOMER["id"],
            "--service-id", PAYMENT["service_id"],
            "--account", "100200300",
            "--amount", "400.00",
            "--base-url", stub.url,
        ]
    )

    assert code == 1
    captured = capsys.readouterr()
    assert "REJECTED" in captured.out
    assert "did not go through" in captured.err
    assert "INSUFFICIENT_FUNDS" in captured.err


def test_json_prints_the_api_answer_unchanged(stub, capsys):
    stub.answer("GET", "/wallets/31b88632-3c69-4d3f-9e17-834d0765e9db",
                {"wallet_id": CUSTOMER["wallet_id"], "available": "247.50",
                 "held": "0.00", "total": "247.50", "currency": "EGP"})

    assert paylink.main(["balance", CUSTOMER["wallet_id"], "--json", "--base-url", stub.url]) == 0

    assert json.loads(capsys.readouterr().out)["available"] == "247.50"


def test_balance_reads_the_wallet_the_customer_holds(stub, capsys):
    stub.answer("GET", "/wallets/31b88632-3c69-4d3f-9e17-834d0765e9db",
                {"wallet_id": CUSTOMER["wallet_id"], "available": "247.50",
                 "held": "252.50", "total": "500.00", "currency": "EGP"})

    assert paylink.main(["balance", CUSTOMER["wallet_id"], "--base-url", stub.url]) == 0

    printed = capsys.readouterr().out
    assert "247.50 EGP" in printed
    assert "252.50 EGP" in printed


def test_billers_shows_each_service_with_its_required_fields(stub, capsys):
    stub.answer(
        "GET",
        "/billers",
        [
            {
                "code": "ELECTROCO",
                "name": "ElectroCo",
                "protocol": "REST_JSON",
                "adapter": True,
                "services": [
                    {
                        "id": "04c3a502-d40e-4662-9586-f6c3379b7d89",
                        "name": "Electricity",
                        "min_amount": "5.00",
                        "max_amount": "10000.00",
                        "required_fields": [{"name": "meter", "label": "Meter number"}],
                    }
                ],
            },
            {
                "code": "NETCO",
                "name": "NetCo",
                "protocol": "FILE_CSV",
                "adapter": False,
                "services": [
                    {
                        "id": "e5e18bc7-178b-42bf-b849-847e78c7c6e9",
                        "name": "Internet",
                        "min_amount": "5.00",
                        "max_amount": "10000.00",
                        "required_fields": [],
                    }
                ],
            },
        ],
    )

    assert paylink.main(["billers", "--base-url", stub.url]) == 0

    printed = capsys.readouterr().out
    assert "meter (Meter number)" in printed
    assert "04c3a502-d40e-4662-9586-f6c3379b7d89" in printed
    assert "5.00 - 10000.00" in printed
    assert "no adapter" in printed


def test_show_history_prints_every_state_change(stub, capsys):
    stub.answer("GET", "/payments/PL42C6E91D7E82", PAYMENT)
    stub.answer(
        "GET",
        "/payments/PL42C6E91D7E82/events",
        [
            {
                "id": "0f773d0f-1e54-4e43-bac3-df312fb4ca46",
                "payment_id": PAYMENT["id"],
                "from_state": "FUNDS_HELD",
                "to_state": "SENT_TO_BILLER",
                "reason": "sent to the biller",
                "at": "2026-12-16T21:20:26.998470+02:00",
            }
        ],
    )

    assert paylink.main(["show", "PL42C6E91D7E82", "--history", "--base-url", stub.url]) == 0

    printed = capsys.readouterr().out
    assert "SENT_TO_BILLER" in printed
    assert "sent to the biller" in printed


def test_a_refund_that_is_only_requested_says_no_money_moved(stub, capsys):
    stub.answer(
        "POST",
        "/payments/PL42C6E91D7E82/refund",
        {
            "id": "fbe254bd-8047-44be-99ba-5e0653573b4b",
            "payment_id": PAYMENT["id"],
            "amount": "250.00",
            "status": "REQUESTED",
            "reason": "the meter was read twice",
            "approved_by": None,
            "requested_at": "2026-12-16T21:20:27.096714+02:00",
            "decided_at": None,
        },
        status=201,
    )

    assert paylink.main(["refund", "PL42C6E91D7E82", "--reason", "the meter was read twice",
                         "--base-url", stub.url]) == 0

    assert stub.last()["body"] == {"reason": "the meter was read twice"}
    printed = capsys.readouterr().out
    assert "REQUESTED" in printed
    assert "no money has moved yet" in printed


def test_an_amount_with_a_third_decimal_is_refused_before_anything_is_sent(stub):
    with pytest.raises(SystemExit) as exit_info:
        paylink.main(["quote", "--service-id", "x", "--amount", "2.555", "--base-url", stub.url])

    assert exit_info.value.code == 2
    assert stub.requests == []


def test_an_unreachable_api_exits_one_with_the_address(capsys):
    # Port 1 on the loopback address: nothing listens there.
    code = paylink.main(["billers", "--base-url", "http://127.0.0.1:1"])

    assert code == 1
    error = capsys.readouterr().err
    assert "cannot reach the API at http://127.0.0.1:1" in error


def test_the_client_does_not_import_the_application():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)

    from_the_app = [name for name in imported if name == "src" or name.startswith("src.")]
    assert from_the_app == [], (
        "the client must reach the app over HTTP only; it imports " + ", ".join(from_the_app)
    )
