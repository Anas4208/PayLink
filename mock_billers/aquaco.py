"""AquaCo as its own service: XML over HTTP, slower, refuses anything above the bill.

What src/billers/aquaco.py does in process, over the wire the brief describes for
this biller: a SOAP-style envelope in, a SOAP-style envelope out, one route:

  POST /soap   one operation per request: GetBill, PayBill, GetPayment
  GET  /health liveness

  <soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
    <soap:Body><GetBill><MeterNo>100200300</MeterNo></GetBill></soap:Body>
  </soap:Envelope>

Two modes, from MOCK_AQUACO_MODE:

  normal  accepts an amount up to the bill and refuses anything above it
  refuse  refuses every payment with AQUACO_AMOUNT_ABOVE_BILL, which is hard
          case 3: a definite refusal with a reason the core can map, so the hold
          is released and the payment fails

It is the slower biller on purpose, and MOCK_AQUACO_DELAY_SECONDS (default 0.25)
is how slow: long enough that a stack is visibly waiting on it, short enough that
the brief's 10 s deadline is never in question.

A payment it took is kept by reference, so a re-query reaches the same answer
rather than a second charge.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from fastapi import FastAPI, Request
from fastapi.responses import Response
from pydantic import BaseModel

from mock_billers.common import (
    deterministic_reference,
    mode_from,
    money,
    run,
    seconds_from,
    tail_of,
)

DEFAULT_PORT = 8102
MODE_ENV = "MOCK_AQUACO_MODE"
DELAY_SECONDS_ENV = "MOCK_AQUACO_DELAY_SECONDS"
MODES = ("normal", "refuse")

BILL_BASE = Decimal("90.00")
REFUSAL_CODE = "AQUACO_AMOUNT_ABOVE_BILL"
REFUSAL_MESSAGE = "The amount is above the outstanding bill for this meter."
UNKNOWN_REFERENCE_CODE = "AQUACO_UNKNOWN_REFERENCE"
BAD_XML_CODE = "AQUACO_BAD_XML"

SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
XML_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>'
CONTENT_TYPE = "text/xml; charset=utf-8"

#: The payments this service has taken, by our reference.
PAYMENTS: dict[str, dict] = {}

app = FastAPI(title="AquaCo mock biller", version="1.0.0")


class PaymentIn(BaseModel):
    """The values a PayBill envelope carries, once the XML has been read."""

    reference: str
    account: str
    amount: Decimal
    currency: str = "EGP"


# --- the wire format, this service's side of it ------------------------------


def local_name(tag: str) -> str:
    """A tag without its namespace: {http://...}Body is Body."""
    return tag.rsplit("}", 1)[-1]


def read_envelope(raw: bytes) -> tuple[str, dict[str, str]]:
    """The operation and its fields, from the envelope the adapter posted."""
    root = ElementTree.fromstring(raw)
    body = next((element for element in root.iter() if local_name(element.tag) == "Body"), None)
    if body is None or len(body) == 0:
        raise ValueError("the envelope has no SOAP body")
    operation = body[0]
    fields = {local_name(child.tag): (child.text or "").strip() for child in operation}
    return local_name(operation.tag), fields


def envelope(operation: str, fields: dict[str, str]) -> bytes:
    """One reply, in the same shape as the request."""
    inner = "".join(f"<{name}>{escape(value)}</{name}>" for name, value in fields.items())
    return (
        f"{XML_DECLARATION}<soap:Envelope xmlns:soap=\"{SOAP_NS}\"><soap:Body>"
        f"<{operation}Response>{inner}</{operation}Response>"
        "</soap:Body></soap:Envelope>"
    ).encode("utf-8")


def fault(code: str, message: str, status_code: int = 400) -> Response:
    return Response(
        status_code=status_code,
        content=envelope("Fault", {"ErrorCode": code, "ErrorMessage": message}),
        media_type=CONTENT_TYPE,
    )


def bill_amount(account: str) -> Decimal:
    """Fixed per meter: 90.00 EGP plus the last two digits of the meter number."""
    return BILL_BASE + Decimal(tail_of(account))


def accepted_or_refused(payment: PaymentIn) -> dict[str, str]:
    """What this biller says about one payment."""
    above_the_bill = payment.amount > bill_amount(payment.account)
    if mode_from(MODE_ENV, MODES) == "refuse" or above_the_bill:
        return {
            "Reference": payment.reference,
            "Status": "REJECTED",
            "Amount": money(payment.amount),
            "Currency": payment.currency,
            "BillerReference": "",
            "ErrorCode": REFUSAL_CODE,
            "ErrorMessage": REFUSAL_MESSAGE,
        }
    return {
        "Reference": payment.reference,
        "Status": "ACCEPTED",
        "Amount": money(payment.amount),
        "Currency": payment.currency,
        "BillerReference": deterministic_reference("AQ-", payment.reference),
        "ErrorCode": "",
        "ErrorMessage": "",
    }


# --- the routes --------------------------------------------------------------


@app.get("/health")
def health() -> dict:
    return {"status": "UP", "service": "aquaco"}


@app.post("/soap")
async def soap(request: Request) -> Response:
    raw = await request.body()
    try:
        operation, fields = read_envelope(raw)
    except (ElementTree.ParseError, ValueError):
        return fault(BAD_XML_CODE, "the request is not a SOAP envelope this service understands")

    await asyncio.sleep(seconds_from(DELAY_SECONDS_ENV, 0.25))

    if operation == "GetBill":
        meter = fields.get("MeterNo", "")
        if not meter:
            return fault(BAD_XML_CODE, "GetBill needs a MeterNo")
        return Response(
            content=envelope(
                "GetBill",
                {
                    "MeterNo": meter,
                    "Amount": money(bill_amount(meter)),
                    "Currency": "EGP",
                    "CustomerName": "AquaCo customer",
                },
            ),
            media_type=CONTENT_TYPE,
        )

    if operation == "PayBill":
        try:
            payment = PaymentIn(
                reference=fields["Reference"],
                account=fields["MeterNo"],
                amount=Decimal(fields["Amount"]),
                currency=fields.get("Currency") or "EGP",
            )
        except (KeyError, ArithmeticError):
            return fault(BAD_XML_CODE, "PayBill needs a Reference, a MeterNo and an Amount")
        stored = PAYMENTS.get(payment.reference) or accepted_or_refused(payment)
        # Kept whatever the answer is, as the in-process fake keeps it: the same
        # reference answers the same way when it is asked again.
        PAYMENTS[payment.reference] = stored
        return Response(content=envelope("PayBill", stored), media_type=CONTENT_TYPE)

    if operation == "GetPayment":
        reference = fields.get("Reference", "")
        stored = PAYMENTS.get(reference)
        if stored is None:
            return Response(
                content=envelope(
                    "GetPayment",
                    {
                        "Reference": reference,
                        "Status": "NOT_FOUND",
                        "BillerReference": "",
                        "ErrorCode": UNKNOWN_REFERENCE_CODE,
                        "ErrorMessage": "AquaCo has no payment with this reference.",
                    },
                ),
                media_type=CONTENT_TYPE,
            )
        return Response(content=envelope("GetPayment", stored), media_type=CONTENT_TYPE)

    return fault("AQUACO_NO_SUCH_OPERATION", f"this service has no operation {operation!r}", 404)


def main() -> None:
    run(app, DEFAULT_PORT)


if __name__ == "__main__":
    main()
