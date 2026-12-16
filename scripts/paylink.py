"""A command-line client for the PayLink API.

Run it from the repository root against a stack that is already up:

    python -m scripts.paylink register --phone +201000000001 --password secret123
    python -m scripts.paylink topup <wallet id> --amount 500.00
    python -m scripts.paylink billers
    python -m scripts.paylink pay --customer-id <id> --service-id <id> --account 100200300 --amount 250.00
    python -m scripts.paylink show PL42C6E91D7E82

It is a client and nothing else. Every command is one or two HTTP requests to the
API named by ``--base-url`` (``http://localhost:8000`` by default), and nothing
here imports the application, its models or its database layer: the whole point
of a client is that it would keep working if the API were rewritten in another
language behind the same routes. Swagger UI at ``/docs`` is a generated browser
for the same routes, not a client a person runs.

Output is meant to be read: labelled fields for one thing, aligned columns for a
list. Pass ``--json`` to print the API's own answer instead, unchanged, which is
what a script would consume.

Exit codes: 0 success, 1 the API refused the request, could not be reached, or
recorded a payment it then refused (the reason is on stderr), 2 usage.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://localhost:8000"

# The API holds a biller call for up to 10 seconds before it gives up (the
# deadline in src/billers/interface.py), so a client that waited less than that
# would report a timeout for a payment that is still going to complete.
TIMEOUT_SECONDS = 30.0

IDEMPOTENCY_HEADER = "Idempotency-Key"

MONEY_PLACES = Decimal("0.01")

# The states a payment ends in when the bill was not paid. The API answers 200
# for both, because a refused payment is still a payment row with the reason on
# it, so the client is where "that did not work" becomes an exit code.
FAILED_STATES = ("REJECTED", "FAILED")


class Unreachable(RuntimeError):
    """The API did not answer at all: wrong address, or nothing listening."""


class ApiError(RuntimeError):
    """The API answered, and the answer was a refusal.

    Every error body is ``{"error": code, "detail": message}`` (src/api/errors.py),
    so the code is what a script branches on and the detail is what a person
    reads. A validation failure carries a list of field problems as its detail.
    """

    def __init__(self, status_code: int, code: str, detail: Any) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.detail = detail

    def __str__(self) -> str:
        if isinstance(self.detail, list):
            parts = [
                f"{item.get('field', '?')}: {item.get('message', 'invalid')}"
                for item in self.detail
                if isinstance(item, dict)
            ]
            detail = "; ".join(parts) or "the request was refused"
        else:
            detail = str(self.detail)
        return f"HTTP {self.status_code} {self.code}: {detail}"


class Api:
    """One HTTP client for one base URL. No knowledge of what the routes do."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(base_url=self.base_url, timeout=TIMEOUT_SECONDS)

    def close(self) -> None:
        self.client.close()

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, body: dict, headers: dict | None = None) -> Any:
        return self.request("POST", path, body, headers)

    def request(
        self, method: str, path: str, body: dict | None = None, headers: dict | None = None
    ) -> Any:
        try:
            response = self.client.request(method, path, json=body, headers=headers)
        except httpx.TimeoutException as error:
            raise Unreachable(
                f"the API at {self.base_url} did not answer within {TIMEOUT_SECONDS:.0f} seconds "
                f"({error.__class__.__name__})"
            ) from error
        except httpx.HTTPError as error:
            raise Unreachable(
                f"cannot reach the API at {self.base_url} ({error}); "
                "is the stack running?  docker compose up --build"
            ) from error
        if response.status_code >= 400:
            payload: Any = None
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and "error" in payload:
                raise ApiError(response.status_code, payload["error"], payload.get("detail"))
            raise ApiError(response.status_code, "unexpected_response", response.text[:300])
        return response.json()


# --- input and output -------------------------------------------------------


def amount_arg(text: str) -> str:
    """An amount as the API wants it: an exact two-decimal string, never a float.

    ``250`` and ``250.5`` are accepted and sent as ``250.00`` and ``250.50``;
    ``2.555`` is refused here rather than by the API, because rounding a third
    decimal silently would change what the customer pays.
    """
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not an amount: give a number such as 250.00"
        ) from error
    if value != value.quantize(MONEY_PLACES):
        raise argparse.ArgumentTypeError(
            f"{text!r} has more than two decimals: money here is exact to the piastre"
        )
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not more than 0.00")
    return format(value.quantize(MONEY_PLACES), "f")


def money(value: str, currency: str = "EGP") -> str:
    """``"252.50"`` -> ``"252.50 EGP"``. The API sends money as a string."""
    return f"{value} {currency}"


def when(stamp: str) -> str:
    """``2026-12-16T21:20:26.998470+02:00`` -> ``2026-12-16 21:20``."""
    return stamp[:16].replace("T", " ")


def fields(pairs: Sequence[tuple[str, str]]) -> str:
    """Labelled lines, aligned on the longest label."""
    width = max(len(label) for label, _ in pairs)
    return "\n".join(f"  {label.ljust(width)}  {value}" for label, value in pairs)


def table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Aligned columns under a header and a rule."""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * width for width in widths))
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def refuse_usage(message: str) -> None:
    """A mistake in the arguments: say what is wrong, exit 2, send nothing."""
    print(f"paylink: {message}", file=sys.stderr)
    raise SystemExit(2)


def dump(payload: Any) -> None:
    """The API's own answer, unchanged: what ``--json`` prints."""
    print(json.dumps(payload, indent=2))


def show_payment(payment: dict) -> None:
    """One payment, as a person reads it."""
    currency = payment.get("currency", "EGP")
    print(f"payment {payment['reference']}  {payment['state']}")
    pairs = [
        ("service", payment["service_id"]),
        ("account", payment["account"]),
        ("amount", money(payment["amount"], currency)),
        ("fee", money(payment["fee"], currency)),
        ("total", money(payment["total"], currency)),
    ]
    if payment.get("biller_reference"):
        pairs.append(("biller reference", payment["biller_reference"]))
    if payment.get("error_code"):
        pairs.append(("error", f"{payment['error_code']}: {payment.get('error_message') or ''}"))
    if payment.get("next_check_at"):
        pairs.append(("next check", when(payment["next_check_at"])))
    pairs.append(("created", when(payment["created_at"])))
    print(fields(pairs))


def show_events(events: Sequence[dict]) -> None:
    print("history, oldest first:")
    print(
        table(
            ("WHEN", "FROM", "TO", "REASON"),
            [
                (
                    when(event["at"]),
                    event.get("from_state") or "-",
                    event["to_state"],
                    event["reason"],
                )
                for event in events
            ],
        )
    )


# --- commands ---------------------------------------------------------------


def cmd_register(api: Api, args: argparse.Namespace) -> None:
    customer = api.post("/customers", {"phone": args.phone, "password": args.password})
    if args.json:
        return dump(customer)
    print(f"registered {customer['phone']}")
    print(
        fields(
            [
                ("customer", customer["id"]),
                ("wallet", customer["wallet_id"]),
                ("level", customer["level"]),
            ]
        )
    )


def cmd_signin(api: Api, args: argparse.Namespace) -> None:
    session = api.post("/sessions", {"phone": args.phone, "password": args.password})
    if args.json:
        return dump(session)
    print(f"signed in as {args.phone}")
    print(
        fields(
            [
                ("customer", session["customer_id"]),
                ("wallet", session["wallet_id"]),
                ("level", session["level"]),
            ]
        )
    )
    if not session.get("token"):
        print(f"note: {session.get('token_note', 'no session token')}")


def cmd_balance(api: Api, args: argparse.Namespace) -> None:
    wallet = api.get(f"/wallets/{args.wallet_id}")
    if args.json:
        return dump(wallet)
    currency = wallet.get("currency", "EGP")
    print(f"wallet {wallet['wallet_id']}")
    print(
        fields(
            [
                ("available", money(wallet["available"], currency)),
                ("held", money(wallet["held"], currency)),
                ("total", money(wallet["total"], currency)),
            ]
        )
    )


def cmd_topup(api: Api, args: argparse.Namespace) -> None:
    body: dict[str, Any] = {"amount": args.amount, "method": args.method}
    if args.method == "AGENT_CASH":
        if not args.agent_id:
            refuse_usage(
                "an AGENT_CASH top-up needs --agent-id: the cash comes out of that "
                "agent's own wallet"
            )
        body["agent_id"] = args.agent_id
    elif args.agent_id:
        refuse_usage("a CARD top-up has no --agent-id")
    wallet = api.post(f"/wallets/{args.wallet_id}/topups", body)
    if args.json:
        return dump(wallet)
    currency = wallet.get("currency", "EGP")
    how = "in cash at an agent" if args.method == "AGENT_CASH" else "by card"
    print(f"topped up {money(args.amount, currency)} {how}")
    print(
        fields(
            [
                ("available", money(wallet["available"], currency)),
                ("held", money(wallet["held"], currency)),
                ("total", money(wallet["total"], currency)),
            ]
        )
    )


def cmd_ledger(api: Api, args: argparse.Namespace) -> None:
    entries = api.get(f"/wallets/{args.wallet_id}/ledger?limit={args.limit}")
    if args.json:
        return dump(entries)
    if not entries:
        print("this wallet has no ledger entries yet")
        return
    print(f"ledger for {args.wallet_id}, newest first")
    print(
        table(
            ("WHEN", "TYPE", "BUCKET", "AMOUNT", "REASON"),
            [
                (
                    when(entry["created_at"]),
                    entry["entry_type"],
                    entry["bucket"],
                    entry["amount"],
                    entry["reason"],
                )
                for entry in entries
            ],
        )
    )


def cmd_billers(api: Api, args: argparse.Namespace) -> None:
    billers = api.get("/billers")
    if args.json:
        return dump(billers)
    rows: list[tuple[str, ...]] = []
    unpayable: list[str] = []
    for biller in billers:
        if not biller["adapter"]:
            unpayable.append(biller["code"])
        for service in biller["services"]:
            needed = ", ".join(
                f"{field['name']} ({field.get('label', field['name'])})"
                for field in service["required_fields"]
            )
            rows.append(
                (
                    biller["code"],
                    service["name"],
                    "yes" if biller["adapter"] else "no",
                    f"{service['min_amount']} - {service['max_amount']}",
                    needed or "-",
                    service["id"],
                )
            )
    print(
        table(
            ("BILLER", "SERVICE", "PAYABLE", "RANGE", "REQUIRED FIELDS", "SERVICE ID"),
            rows,
        )
    )
    if unpayable:
        print(f"no adapter, so nothing can be paid to: {', '.join(unpayable)}")
    print("the account number a service needs is the field it lists under REQUIRED FIELDS")


def cmd_quote(api: Api, args: argparse.Namespace) -> None:
    quote = api.post("/payments/quote", {"service_id": args.service_id, "amount": args.amount})
    if args.json:
        return dump(quote)
    currency = quote.get("currency", "EGP")
    print(f"quote for service {quote['service_id']}")
    print(
        fields(
            [
                ("amount", money(quote["amount"], currency)),
                ("fee", money(quote["fee"], currency)),
                ("total", money(quote["total"], currency)),
                ("fee rule", quote["rule_kind"]),
            ]
        )
    )


def cmd_pay(api: Api, args: argparse.Namespace) -> int:
    key = args.idempotency_key or uuid.uuid4().hex
    body: dict[str, Any] = {
        "customer_id": args.customer_id,
        "service_id": args.service_id,
        "account": args.account,
        "amount": args.amount,
    }
    if args.agent_id:
        body["agent_id"] = args.agent_id
    payment = api.post("/payments/pay", body, headers={IDEMPOTENCY_HEADER: key})
    if args.json:
        dump(payment)
    else:
        currency = payment.get("currency", "EGP")
        if payment["state"] == "COMPLETED":
            print(
                f"paid {money(payment['total'], currency)} for account {payment['account']} "
                f"(bill {money(payment['amount'], currency)}, "
                f"fee {money(payment['fee'], currency)})"
            )
        show_payment(payment)
        print(
            f"  idempotency key {key}  "
            "(the same key returns this payment and pays nothing twice)"
        )
    if payment["state"] in FAILED_STATES:
        # The API answers 200 for a payment it recorded and then refused, because
        # a refused payment is a real row with a reason on it. A command that
        # exited 0 there would tell a script the bill was paid.
        print(
            f"paylink: the payment did not go through: {payment['state']} "
            f"{payment.get('error_code') or ''}: {payment.get('error_message') or ''}",
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_show(api: Api, args: argparse.Namespace) -> None:
    payment = api.get(f"/payments/{args.reference}")
    events = api.get(f"/payments/{args.reference}/events") if args.history else None
    if args.json:
        return dump(payment if events is None else {"payment": payment, "events": events})
    show_payment(payment)
    if events is not None:
        show_events(events)


def cmd_biller_status(api: Api, args: argparse.Namespace) -> None:
    status = api.get(f"/payments/{args.reference}/biller-status")
    if args.json:
        return dump(status)
    currency = "EGP"
    print(f"what {status['biller']} says about {status['reference']}")
    pairs = [
        ("outcome", status["outcome"]),
        ("amount", money(status["amount"], currency)),
    ]
    if status.get("biller_reference"):
        pairs.append(("biller reference", status["biller_reference"]))
    if status.get("error_code"):
        pairs.append(("error", f"{status['error_code']}: {status.get('error_message') or ''}"))
    print(fields(pairs))


def cmd_refund(api: Api, args: argparse.Namespace) -> None:
    body: dict[str, Any] = {"reason": args.reason}
    if args.amount:
        body["amount"] = args.amount
    if args.approved_by:
        body["approved_by"] = args.approved_by
    refund = api.post(f"/payments/{args.reference}/refund", body)
    if args.json:
        return dump(refund)
    print(f"refund {refund['id']}  {refund['status']}")
    print(
        fields(
            [
                ("payment", refund["payment_id"]),
                ("amount", money(refund["amount"])),
                ("reason", refund["reason"]),
            ]
        )
    )
    if refund["status"] == "REQUESTED":
        print(
            "no money has moved yet: this is a request, and an admin approves it with "
            "POST /payments/{reference}/refunds/{refund_id}/approve"
        )


# --- the command line -------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    # --base-url and --json belong on every command. They are also accepted
    # before the command, which is why their defaults are SUPPRESS here: a
    # subparser's own default would otherwise overwrite a value given first.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--base-url",
        default=argparse.SUPPRESS,
        metavar="URL",
        help=f"where the API is (default {DEFAULT_BASE_URL})",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the API's answer as JSON instead of a readable summary",
    )

    parser = argparse.ArgumentParser(
        prog="python -m scripts.paylink",
        description="A command-line client for the PayLink API: register, top up, "
        "quote, pay a bill, read the result.",
        parents=[common],
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, help_text: str, function) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text, description=help_text, parents=[common])
        sub.set_defaults(function=function)
        return sub

    register = add("register", "create a customer and their empty wallet", cmd_register)
    register.add_argument("--phone", required=True, help="a phone number such as +201000000001")
    register.add_argument("--password", required=True, help="at least 8 characters")

    signin = add("signin", "check a phone number and password", cmd_signin)
    signin.add_argument("--phone", required=True)
    signin.add_argument("--password", required=True)

    balance = add("balance", "the wallet's available, held and total amounts", cmd_balance)
    balance.add_argument("wallet_id", metavar="WALLET")

    topup = add("topup", "put money in, by card or in cash at an agent", cmd_topup)
    topup.add_argument("wallet_id", metavar="WALLET")
    topup.add_argument("--amount", required=True, type=amount_arg, help="for example 500.00")
    topup.add_argument(
        "--method",
        choices=("CARD", "AGENT_CASH"),
        default="CARD",
        help="CARD (default) or AGENT_CASH, which needs --agent-id",
    )
    topup.add_argument("--agent-id", help="the agent whose wallet the cash comes from")

    ledger = add("ledger", "the wallet's money movements, newest first", cmd_ledger)
    ledger.add_argument("wallet_id", metavar="WALLET")
    ledger.add_argument("--limit", type=int, default=20, help="how many entries (default 20)")

    add("billers", "the billers, their services, ranges and required fields", cmd_billers)

    quote = add("quote", "what a bill would cost, fee included", cmd_quote)
    quote.add_argument("--service-id", required=True, metavar="ID")
    quote.add_argument("--amount", required=True, type=amount_arg)

    pay = add("pay", "pay a bill end to end", cmd_pay)
    pay.add_argument("--customer-id", required=True, metavar="ID")
    pay.add_argument("--service-id", required=True, metavar="ID")
    pay.add_argument("--account", required=True, help="the account number the biller knows")
    pay.add_argument("--amount", required=True, type=amount_arg)
    pay.add_argument("--agent-id", help="the agent taking the payment, if one is")
    pay.add_argument(
        "--idempotency-key",
        help="reuse this key to retry safely: the same key returns the same payment "
        "and never pays the biller twice (a random one is generated otherwise)",
    )

    show = add("show", "one payment, by the reference the customer quotes", cmd_show)
    show.add_argument("reference", metavar="REFERENCE")
    show.add_argument("--history", action="store_true", help="also print every state change")

    status = add("biller-status", "ask the biller what it knows about a payment", cmd_biller_status)
    status.add_argument("reference", metavar="REFERENCE")

    refund = add("refund", "request a refund of a completed payment", cmd_refund)
    refund.add_argument("reference", metavar="REFERENCE")
    refund.add_argument("--reason", required=True)
    refund.add_argument("--amount", type=amount_arg, help="part of the payment (default: all of it)")
    refund.add_argument(
        "--approved-by",
        metavar="ADMIN_USER_ID",
        help="approve it now and credit the wallet, instead of leaving it REQUESTED",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "base_url"):
        args.base_url = DEFAULT_BASE_URL
    if not hasattr(args, "json"):
        args.json = False

    api = Api(args.base_url)
    try:
        return args.function(api, args) or 0
    except ApiError as error:
        print(f"paylink: {error}", file=sys.stderr)
        return 1
    except Unreachable as error:
        print(f"paylink: {error}", file=sys.stderr)
        return 1
    finally:
        api.close()


if __name__ == "__main__":
    raise SystemExit(main())
