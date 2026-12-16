"""The billers over HTTP, by wire protocol, against the services in mock_billers/.

Why this exists. The brief asks for a Dockerfile per runnable component and one
compose file that starts the application, the database and the mock billers, so a
biller has to be something the application reaches over a network, not a class
inside its own process. The in-process fakes in this package stay where they are:
they are the test double the suite runs against, they never open a socket, and
they are the default. This module is the other transport, chosen by
configuration:

  PAYLINK_BILLER_TRANSPORT=in_process  the fakes; the default, and what the suite uses
  PAYLINK_BILLER_TRANSPORT=http        these adapters; what docker-compose.yml sets

Each biller's address comes from its own variable - PAYLINK_<CODE>_URL - so one
biller can be a container while another is still in process. Which variable, and
what it defaults to, is a line in registry.py: an address is configuration, and
configuration lives with the table that knows the codes.

One adapter per protocol, not one per biller. A protocol is what an adapter
knows: a REST JSON biller answers GET /bills/{account}, POST /payments and
GET /payments/{reference}, and whether that is the electricity biller or the
top-up biller is a question for the service and for registry.py, never for the
transport. That is what keeps hard case 8 true: adding a biller adds its module
and one line in registry.py, in process or over HTTP, and no file here changes.

Three protocols, three adapters:

  RestJsonBiller  a bill, a payment and a re-query, in JSON; the biller that
                  answers PENDING and calls back and the biller that answers at
                  once are the same three calls here
  SoapXmlBiller   one operation per request inside a SOAP envelope: get the bill,
                  pay it, ask about a payment
  FileCsvBiller   upload a batch of CSV, read the result file back

A timeout is BillerTimeout and a transport failure is BillerUnavailable, both of
which the core reads as Unknown with the money still held; a definite refusal
comes back as a REJECTED result. Nothing here imports the money core and the
money core does not import this.
"""

from __future__ import annotations

import csv
import io
import os
from decimal import Decimal
from typing import ClassVar
from urllib.parse import quote
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import httpx

from src.billers.interface import (
    DEFAULT_DEADLINE_SECONDS,
    BillerInterface,
    BillerTimeout,
    BillerUnavailable,
)
from src.billers.models import (
    CURRENCY,
    BillerOutcome,
    BillRequest,
    BillResult,
    PaymentRequest,
    PaymentResult,
)

TRANSPORT_ENV = "PAYLINK_BILLER_TRANSPORT"
IN_PROCESS = "in_process"
HTTP = "http"
TRANSPORTS = (IN_PROCESS, HTTP)

SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
XML_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>'
XML_TYPE = "text/xml; charset=utf-8"
CSV_TYPE = "text/csv; charset=utf-8"


def transport() -> str:
    """Which transport the adapters use: the fakes unless configuration says HTTP."""
    chosen = (os.environ.get(TRANSPORT_ENV) or IN_PROCESS).strip().lower()
    if chosen not in TRANSPORTS:
        raise ValueError(
            f"unknown biller transport {chosen!r} in {TRANSPORT_ENV}; "
            f"expected one of {', '.join(TRANSPORTS)}"
        )
    return chosen


def resolve_url(env_var: str, default: str) -> str:
    """Where one biller's service answers: the variable, then the address given."""
    configured = (os.environ.get(env_var) or "").strip()
    return (configured or default).rstrip("/")


# --- the wire format for the XML biller, this side of it ---------------------


def soap_envelope(operation: str, fields: dict[str, str]) -> bytes:
    """One request envelope. AquaCo's service reads exactly this shape."""
    inner = "".join(f"<{name}>{escape(value)}</{name}>" for name, value in fields.items())
    return (
        f"{XML_DECLARATION}<soap:Envelope xmlns:soap=\"{SOAP_NS}\"><soap:Body>"
        f"<{operation}>{inner}</{operation}>"
        "</soap:Body></soap:Envelope>"
    ).encode("utf-8")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def soap_fields(raw: bytes) -> dict[str, str]:
    """The fields of the reply's operation element, whatever the operation is called."""
    root = ElementTree.fromstring(raw)
    body = next((element for element in root.iter() if _local_name(element.tag) == "Body"), None)
    if body is None or len(body) == 0:
        raise BillerUnavailable("the biller answered with no SOAP body")
    return {_local_name(child.tag): (child.text or "").strip() for child in body[0]}


def csv_row(reference: str, account: str, amount: Decimal, currency: str) -> bytes:
    """One row of the batch file a file-based biller uploads, with its header."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=("reference", "account", "amount", "currency"))
    writer.writeheader()
    writer.writerow(
        {
            "reference": reference,
            "account": account,
            "amount": format(amount, "f"),
            "currency": currency,
        }
    )
    return buffer.getvalue().encode("utf-8")


# --- the adapters ------------------------------------------------------------


class RemoteBiller(BillerInterface):
    """One biller reached over HTTP: an address, a deadline, and the three calls.

    The biller's code and name come from the registry, which is the only place
    that knows which code speaks which protocol, so nothing here has to name a
    biller at all.
    """

    PROTOCOL: ClassVar[str] = ""

    def __init__(
        self,
        code: str,
        name: str = "",
        base_url: str | None = None,
        state: object | None = None,
    ) -> None:
        self.code = code
        self.name = name or code
        # ``state`` is accepted and deliberately unused: what a biller knows about
        # a payment lives in the biller's own service, which is the whole point of
        # this transport. The registry hands every adapter the same keyword.
        self.state = state
        self.base_url = (base_url or "").rstrip("/")

    def _raw(self, **extra: object) -> dict:
        return {"protocol": self.PROTOCOL, "transport": "http", **extra}

    def _call(
        self, method: str, path: str, *, deadline_seconds: float, **kwargs: object
    ) -> httpx.Response:
        """One request, with the deadline as the client's own timeout.

        A timeout is BillerTimeout and any other transport failure is
        BillerUnavailable: both mean the outcome is not known, so the core keeps
        the money held and asks again. A 5xx is the same kind of answer.
        """
        url = f"{self.base_url}{path}"
        try:
            response = httpx.request(method, url, timeout=deadline_seconds, **kwargs)
        except httpx.TimeoutException:
            raise BillerTimeout(
                f"{self.name} did not answer within {deadline_seconds:g}s"
            ) from None
        except httpx.HTTPError as error:
            raise BillerUnavailable(f"{self.name} could not be reached at {url}: {error}") from None
        if response.status_code >= 500:
            raise BillerUnavailable(f"{self.name} answered HTTP {response.status_code} at {url}")
        return response


class RestJsonBiller(RemoteBiller):
    """A biller that speaks REST JSON: a bill, a payment, and a re-query.

    The answer vocabulary is the one every biller in this package uses -
    ACCEPTED, PENDING, REJECTED, NOT_FOUND - so a biller that answers later
    through a callback (PENDING, then the callback) and a biller that answers in
    the request (ACCEPTED) are the same three calls here.
    """

    PROTOCOL = "rest-json"

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        response = self._call(
            "GET",
            f"/bills/{quote(request.account, safe='')}",
            deadline_seconds=deadline_seconds,
        )
        body = response.json()
        amount = body.get("amount")
        return BillResult(
            biller=self.code,
            account=request.account,
            # A null amount is this service saying it has no bill to fetch: the
            # customer types the amount (a top-up, a batch biller).
            amount=None if amount is None else Decimal(amount),
            currency=body.get("currency", CURRENCY),
            customer_name=body.get("customer_name"),
            note=body.get("note"),
            raw=self._raw(),
        )

    def pay(
        self, request: PaymentRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        response = self._call(
            "POST",
            "/payments",
            deadline_seconds=deadline_seconds,
            json={
                "reference": request.reference,
                "account": request.account,
                "amount": format(request.amount, "f"),
                "currency": request.currency,
            },
        )
        return self._result(response.json())

    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        response = self._call(
            "GET",
            f"/payments/{quote(reference, safe='')}",
            deadline_seconds=deadline_seconds,
        )
        return self._result(response.json())

    def _result(self, body: dict) -> PaymentResult:
        return PaymentResult(
            biller=self.code,
            reference=body["reference"],
            outcome=BillerOutcome(body["outcome"]),
            amount=Decimal(body.get("amount") or "0.00"),
            biller_reference=body.get("biller_reference") or None,
            error_code=body.get("error_code") or None,
            error_message=body.get("error_message") or None,
            raw=self._raw(),
        )


class SoapXmlBiller(RemoteBiller):
    """A biller that speaks XML: one operation per request, one envelope back."""

    PROTOCOL = "soap-xml"

    def _soap(
        self, operation: str, fields: dict[str, str], *, deadline_seconds: float
    ) -> dict[str, str]:
        response = self._call(
            "POST",
            "/soap",
            deadline_seconds=deadline_seconds,
            content=soap_envelope(operation, fields),
            headers={"Content-Type": XML_TYPE},
        )
        return soap_fields(response.content)

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        request_envelope = soap_envelope("GetBill", {"MeterNo": request.account})
        fields = self._soap(
            "GetBill", {"MeterNo": request.account}, deadline_seconds=deadline_seconds
        )
        amount = fields.get("Amount")
        return BillResult(
            biller=self.code,
            account=request.account,
            amount=None if not amount else Decimal(amount),
            currency=fields.get("Currency") or CURRENCY,
            customer_name=fields.get("CustomerName") or None,
            note=fields.get("Note") or None,
            raw=self._raw(request=request_envelope.decode("utf-8")),
        )

    def pay(
        self, request: PaymentRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        fields = self._soap(
            "PayBill",
            {
                "Reference": request.reference,
                "MeterNo": request.account,
                "Amount": format(request.amount, "f"),
                "Currency": request.currency,
            },
            deadline_seconds=deadline_seconds,
        )
        return self._result(request.reference, fields)

    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        fields = self._soap(
            "GetPayment", {"Reference": reference}, deadline_seconds=deadline_seconds
        )
        return self._result(reference, fields)

    def _result(self, reference: str, fields: dict[str, str]) -> PaymentResult:
        return PaymentResult(
            biller=self.code,
            reference=fields.get("Reference") or reference,
            outcome=BillerOutcome(fields["Status"]),
            amount=Decimal(fields.get("Amount") or "0.00"),
            biller_reference=fields.get("BillerReference") or None,
            error_code=fields.get("ErrorCode") or None,
            error_message=fields.get("ErrorMessage") or None,
            raw=self._raw(),
        )


class FileCsvBiller(RemoteBiller):
    """A biller that speaks files: upload the batch, read the result file back.

    There is no immediate answer to a payment, so pay() says PENDING and the
    result file answers it later, which is what the core's re-query is for.
    """

    PROTOCOL = "file-csv"

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        response = self._call(
            "GET",
            f"/bills/{quote(request.account, safe='')}",
            deadline_seconds=deadline_seconds,
        )
        body = response.json()
        amount = body.get("amount")
        return BillResult(
            biller=self.code,
            account=request.account,
            amount=None if amount is None else Decimal(amount),
            currency=body.get("currency", CURRENCY),
            note=body.get("note"),
            raw=self._raw(),
        )

    def pay(
        self, request: PaymentRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        response = self._call(
            "POST",
            "/batch",
            deadline_seconds=deadline_seconds,
            content=csv_row(request.reference, request.account, request.amount, request.currency),
            headers={"Content-Type": CSV_TYPE},
        )
        body = response.json()
        return PaymentResult(
            biller=self.code,
            reference=request.reference,
            outcome=BillerOutcome.PENDING,
            amount=request.amount,
            raw=self._raw(batch_file=body.get("batch_file")),
        )

    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        response = self._call("GET", "/results", deadline_seconds=deadline_seconds)
        row = next(
            (
                candidate
                for candidate in csv.DictReader(io.StringIO(response.text))
                if (candidate.get("reference") or "") == reference
            ),
            None,
        )
        if row is None:
            return self._answer(
                reference,
                BillerOutcome.PENDING,
                note="still in the batch: no result file lists this reference yet",
            )
        status = (row.get("status") or "").strip().upper()
        biller_reference = (row.get("biller_reference") or "").strip() or None
        if status == "SUCCESS":
            return self._answer(reference, BillerOutcome.ACCEPTED, biller_reference=biller_reference)
        if status == "FAILED":
            return self._answer(
                reference,
                BillerOutcome.REJECTED,
                biller_reference=biller_reference,
                error_code=(row.get("error_code") or "").strip() or f"{self.code}_REFUSED",
                error_message=f"{self.name} refused payment {reference} in its batch result.",
            )
        return self._answer(
            reference,
            BillerOutcome.PENDING,
            note=f"unrecognised status {status!r} in the batch result",
        )

    def _answer(
        self,
        reference: str,
        outcome: BillerOutcome,
        *,
        biller_reference: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        note: str | None = None,
    ) -> PaymentResult:
        # A result file carries no amount: the payment's own amount is the one the
        # ledger uses, so there is nothing here to invent.
        raw = self._raw() if note is None else self._raw(note=note)
        return PaymentResult(
            biller=self.code,
            reference=reference,
            outcome=outcome,
            amount=Decimal("0.00"),
            biller_reference=biller_reference,
            error_code=error_code,
            error_message=error_message,
            raw=raw,
        )


__all__ = [
    "HTTP",
    "IN_PROCESS",
    "TRANSPORTS",
    "TRANSPORT_ENV",
    "FileCsvBiller",
    "RemoteBiller",
    "RestJsonBiller",
    "SoapXmlBiller",
    "resolve_url",
    "transport",
]
