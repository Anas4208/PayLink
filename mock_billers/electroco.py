"""ElectroCo as its own service: REST JSON, fast, live inquiry.

What src/billers/electroco.py does in process, over the wire the brief describes
for this biller:

  GET  /health                liveness
  GET  /bills/{account}       the bill for one meter
  POST /payments              take a payment and answer now
  GET  /payments/{reference}  what became of one of our references

Three modes, from MOCK_ELECTROCO_MODE:

  normal       answers at once with a fixed bill and an ACCEPTED payment
  slow         takes MOCK_ELECTROCO_SLOW_SECONDS (default 12) to answer, so a
               client holding the brief's 10 s deadline gives up first and the
               payment is Unknown until it asks again (hard case 2)
  slow_refuse  the same wait, and the answer it finally gives is a refusal, so
               the re-query collects REJECTED and the hold is released

The payment is written down before the wait starts, exactly as in the fake: a
client that gave up has not made the payment disappear, and the request that
re-queries it a minute later finds it here.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mock_billers.common import (
    deterministic_reference,
    mode_from,
    money,
    run,
    seconds_from,
    tail_of,
)

DEFAULT_PORT = 8101
MODE_ENV = "MOCK_ELECTROCO_MODE"
SLOW_SECONDS_ENV = "MOCK_ELECTROCO_SLOW_SECONDS"
MODES = ("normal", "slow", "slow_refuse")
SLOW_MODES = ("slow", "slow_refuse")

BILL_BASE = Decimal("250.00")
REFUSAL_CODE = "ELECTROCO_METER_BLOCKED"
REFUSAL_MESSAGE = "ElectroCo has blocked this meter; no payment can be taken."
UNKNOWN_REFERENCE_CODE = "ELECTROCO_UNKNOWN_REFERENCE"

AMOUNT_PATTERN = r"^(0|[1-9][0-9]*)\.[0-9]{2}$"

#: Every payment this service has taken, by our reference. One process and one
#: container, so a plain dictionary is the biller's own record.
PAYMENTS: dict[str, dict] = {}

app = FastAPI(title="ElectroCo mock biller", version="1.0.0")


class PaymentIn(BaseModel):
    """One payment instruction, exactly as the adapter sends it."""

    reference: str = Field(min_length=1)
    account: str = Field(min_length=1)
    amount: str = Field(pattern=AMOUNT_PATTERN)
    currency: str = "EGP"


def bill_amount(account: str) -> Decimal:
    """Fixed per meter: 250.00 EGP plus the last two digits of the meter number."""
    return BILL_BASE + Decimal(tail_of(account))


def answer(payload: PaymentIn) -> dict:
    """What this biller decides about one payment, whatever it takes to say it."""
    if mode_from(MODE_ENV, MODES) == "slow_refuse":
        return {
            "reference": payload.reference,
            "outcome": "REJECTED",
            "amount": money(payload.amount),
            "biller_reference": None,
            "error_code": REFUSAL_CODE,
            "error_message": REFUSAL_MESSAGE,
        }
    return {
        "reference": payload.reference,
        "outcome": "ACCEPTED",
        "amount": money(payload.amount),
        "biller_reference": deterministic_reference("EL-", payload.reference),
        "error_code": None,
        "error_message": None,
    }


@app.get("/health")
def health() -> dict:
    return {"status": "UP", "service": "electroco"}


@app.get("/bills/{account}")
def bill(account: str) -> dict:
    return {
        "account": account,
        "amount": money(bill_amount(account)),
        "currency": "EGP",
        "customer_name": "ElectroCo customer",
    }


@app.post("/payments")
async def pay(payload: PaymentIn) -> JSONResponse:
    stored = PAYMENTS.get(payload.reference)
    if stored is None:
        # Taken before the answer is given: the payment exists at ElectroCo even
        # if this client never hears the answer.
        stored = answer(payload)
        PAYMENTS[payload.reference] = stored
    if mode_from(MODE_ENV, MODES) in SLOW_MODES:
        await asyncio.sleep(seconds_from(SLOW_SECONDS_ENV, 12.0))
    return JSONResponse(content=stored)


@app.get("/payments/{reference}")
def payment_status(reference: str) -> JSONResponse:
    stored = PAYMENTS.get(reference)
    if stored is None:
        return JSONResponse(
            status_code=404,
            content={
                "reference": reference,
                "outcome": "NOT_FOUND",
                "error_code": UNKNOWN_REFERENCE_CODE,
                "error_message": "ElectroCo has no payment with this reference.",
            },
        )
    return JSONResponse(content=stored)


def main() -> None:
    run(app, DEFAULT_PORT)


if __name__ == "__main__":
    main()
