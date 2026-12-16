"""TopUpNet as its own service: REST JSON now, a signed callback later.

What src/billers/topupnet.py does in process, over the wire the brief describes
for this biller:

  GET  /bills/{account}       no bill: the customer types the amount
  POST /payments              take a top-up and answer PENDING
  GET  /payments/{reference}  PENDING until the callback lands, then ACCEPTED
  GET  /health                liveness

The point of this biller is that the answer arrives by itself. When a payment
comes in, this service queues its own callback and posts it to the application a
moment later (MOCK_TOPUPNET_CALLBACK_SECONDS, default 1), signed with
PAYLINK_TOPUPNET_CALLBACK_SECRET, to PAYLINK_APP_CALLBACK_URL. Nothing in the
application has to deliver it: the biller does, which is what a real one does and
what hard case 6 describes.

Two modes, from MOCK_TOPUPNET_MODE:

  normal              one success callback per payment
  duplicate_callback  the same callback is posted twice with the same event_id,
                      which is hard case 6: the second delivery must be ignored,
                      logged, and change nothing

Without the shared secret nothing can be signed, so nothing is posted and the
payment stays PENDING here, exactly as the in-process fake behaves.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mock_billers.common import (
    deterministic_reference,
    mode_from,
    money,
    run,
    seconds_from,
)

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8103
MODE_ENV = "MOCK_TOPUPNET_MODE"
MODES = ("normal", "duplicate_callback")
CALLBACK_SECONDS_ENV = "MOCK_TOPUPNET_CALLBACK_SECONDS"

CALLBACK_URL_ENV = "PAYLINK_APP_CALLBACK_URL"
DEFAULT_CALLBACK_URL = "http://app:8000/billers/topupnet/callback"
SECRET_ENV = "PAYLINK_TOPUPNET_CALLBACK_SECRET"
SIGNATURE_HEADER = "X-TopUpNet-Signature"
EVENT_TYPE = "payment.result"

AMOUNT_PATTERN = r"^(0|[1-9][0-9]*)\.[0-9]{2}$"
UNKNOWN_REFERENCE_CODE = "TOPUPNET_UNKNOWN_REFERENCE"

#: What this service has taken, by our reference: PENDING until the callback is
#: accepted by the application, then ACCEPTED.
PAYMENTS: dict[str, dict] = {}

app = FastAPI(title="TopUpNet mock biller", version="1.0.0")


class PaymentIn(BaseModel):
    reference: str = Field(min_length=1)
    account: str = Field(min_length=1)
    amount: str = Field(pattern=AMOUNT_PATTERN)
    currency: str = "EGP"


def callback_url() -> str:
    return (os.environ.get(CALLBACK_URL_ENV) or DEFAULT_CALLBACK_URL).strip()


def callback_secret() -> str:
    return os.environ.get(SECRET_ENV, "")


def callback_body(reference: str) -> tuple[bytes, dict[str, str]]:
    """The exact bytes TopUpNet posts for one payment, and the signature on them.

    Same body and same header name as the in-process fake builds, because the
    route that receives it is the same route: the application cannot tell which
    of the two sent it, which is the point.
    """
    payment = PAYMENTS[reference]
    body = json.dumps(
        {
            "event_id": deterministic_reference("CB-", reference),
            "event_type": EVENT_TYPE,
            "reference": reference,
            "biller_reference": payment["biller_reference"],
            "status": "SUCCESS",
            "amount": money(payment["amount"]),
            "currency": payment["currency"],
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hmac.new(callback_secret().encode("utf-8"), body, hashlib.sha256).hexdigest()
    return body, {"Content-Type": "application/json", SIGNATURE_HEADER: f"sha256={digest}"}


async def post_callback(reference: str, attempts: int = 3) -> bool:
    """Post one callback until the application takes it. At least once, not at most once."""
    body, headers = callback_body(reference)
    url = callback_url()
    async with httpx.AsyncClient(timeout=5.0) as client:
        for attempt in range(1, attempts + 1):
            try:
                response = await client.post(url, content=body, headers=headers)
            except httpx.HTTPError as error:
                logger.warning("callback for %s did not reach %s: %s", reference, url, error)
            else:
                if response.status_code < 300:
                    logger.info("callback for %s delivered to %s", reference, url)
                    return True
                logger.warning(
                    "callback for %s was answered %s by %s", reference, response.status_code, url
                )
            if attempt < attempts:
                await asyncio.sleep(1.0)
    return False


async def deliver_later(reference: str) -> None:
    """Wait a moment, then answer the payment the way this biller answers: by callback."""
    await asyncio.sleep(seconds_from(CALLBACK_SECONDS_ENV, 1.0))
    if not callback_secret():
        logger.error(
            "%s is not set: TopUpNet cannot sign a callback, so %s stays PENDING",
            SECRET_ENV,
            reference,
        )
        return
    copies = 2 if mode_from(MODE_ENV, MODES) == "duplicate_callback" else 1
    for _ in range(copies):
        if await post_callback(reference):
            PAYMENTS[reference]["outcome"] = "ACCEPTED"


@app.get("/health")
def health() -> dict:
    return {"status": "UP", "service": "topupnet"}


@app.get("/bills/{account}")
def bill(account: str) -> dict:
    """No bill to fetch: a top-up is whatever the customer types."""
    return {
        "account": account,
        "amount": None,
        "currency": "EGP",
        "note": "Top-up: the customer enters the amount, there is no bill to fetch.",
    }


@app.post("/payments")
async def pay(payload: PaymentIn) -> JSONResponse:
    stored = PAYMENTS.get(payload.reference)
    if stored is None:
        stored = {
            "reference": payload.reference,
            "biller_reference": deterministic_reference("TU-", payload.reference),
            "amount": payload.amount,
            "currency": payload.currency,
            "outcome": "PENDING",
        }
        PAYMENTS[payload.reference] = stored
        # The biller answers later, on its own schedule, not in this request.
        asyncio.create_task(deliver_later(payload.reference))
    return JSONResponse(status_code=202, content=stored)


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
                "error_message": "TopUpNet has no payment with this reference.",
            },
        )
    return JSONResponse(content=stored)


def main() -> None:
    run(app, DEFAULT_PORT)


if __name__ == "__main__":
    main()
