"""HTTP callbacks from the async billers.

Only TopUpNet for now. The route verifies the signature, parses the body, maps
it to a CallbackEvent and hands it to record_callback; every rule about
payments, holds and the ledger lives in the money core, so the in-process mock
(TopUpNetBiller.deliver_callbacks) and this route run the same function.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from decimal import Decimal
from typing import Literal

import psycopg
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from src.billers.models import BillerOutcome, CallbackEvent
from src.billers.topupnet import (
    CALLBACK_SECRET_ENV,
    CALLBACK_SIGNATURE_HEADER,
    TopUpNetBiller,
)
from src.core.db import connect
from src.core.errors import NotFoundError
from src.core.payments import record_callback
from src.core.types import CallbackResult

logger = logging.getLogger(__name__)

SECRET_ENV = CALLBACK_SECRET_ENV
SIGNATURE_HEADER = CALLBACK_SIGNATURE_HEADER
REFERENCE_PATTERN = r"^PL[0-9A-F]{12}$"
AMOUNT_PATTERN = r"^(0|[1-9][0-9]*)\.[0-9]{2}$"

STATUS_TO_OUTCOME = {
    "SUCCESS": BillerOutcome.ACCEPTED,
    "FAILED": BillerOutcome.REJECTED,
    "PENDING": BillerOutcome.PENDING,
}

router = APIRouter()


class TopUpNetCallback(BaseModel):
    """One TopUpNet payment result, exactly as it arrives.

    Only the fields the spec calls invalid get refused here: the types, the
    status, the currency, the amount format and the event type. Everything else
    is stored as it came.
    """

    event_id: str = Field(min_length=1, max_length=64)
    event_type: Literal["payment.result"]
    reference: str = Field(pattern=REFERENCE_PATTERN)
    biller_reference: str = Field(min_length=1)
    status: Literal["SUCCESS", "FAILED", "PENDING"]
    amount: str = Field(pattern=AMOUNT_PATTERN)
    currency: Literal["EGP"]
    occurred_at: AwareDatetime


def record_event(event: CallbackEvent) -> CallbackResult:
    """One connection, one call: the part the route does not do on the event loop."""
    with connect() as connection:
        return record_callback(connection, event)


def _answer(status_code: int, body: dict) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=body)


def _signature_is_valid(raw: bytes, received: str) -> bool:
    secret = os.environ.get(SECRET_ENV, "")
    if not secret:
        # Without the shared secret nothing can be verified, so nothing is accepted.
        raise RuntimeError(f"{SECRET_ENV} is not set")
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(expected, received)
    except TypeError:  # a non-ASCII header is not a hex digest
        return False


@router.post("/billers/topupnet/callback")
async def topupnet_callback(request: Request) -> JSONResponse:
    """Verify, parse, map, record. Nothing else happens here."""
    raw = await request.body()

    try:
        signed = _signature_is_valid(raw, request.headers.get(SIGNATURE_HEADER, ""))
    except RuntimeError:
        logger.error("%s is not set: refusing every TopUpNet callback", SECRET_ENV)
        return _answer(500, {"error": "unavailable"})
    if not signed:
        return _answer(401, {"error": "invalid_signature"})

    try:
        payload = TopUpNetCallback.model_validate_json(raw)
    except ValidationError:
        return _answer(400, {"error": "invalid_payload"})

    event = CallbackEvent(
        biller=TopUpNetBiller.code,
        reference=payload.reference,
        biller_reference=payload.biller_reference,
        outcome=STATUS_TO_OUTCOME[payload.status],
        amount=Decimal(payload.amount),
        event_id=payload.event_id,
        payload=json.loads(raw),
    )

    try:
        result = await run_in_threadpool(record_event, event)
    except NotFoundError:
        # A reference we do not know is a 200: a 404 would only make TopUpNet
        # retry four times for nothing. The row is kept for support.
        return _answer(200, {"status": "ignored", "reason": "unknown_reference"})
    except psycopg.Error:
        logger.exception("the database refused a TopUpNet callback")
        return _answer(500, {"error": "unavailable"})

    if result.duplicate:
        # The core wrote the audit row; the log line is for whoever is watching
        # the container. A duplicate is answered 200 so the biller stops retrying.
        logger.info(
            "ignored a duplicate callback %s for %s: it was already processed",
            event.event_id,
            event.reference,
        )
        return _answer(200, {"status": "duplicate"})
    if not result.applied:
        return _answer(200, {"status": "ignored", "reason": result.reason})
    return _answer(200, {"status": "processed"})
