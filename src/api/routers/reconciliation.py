"""The re-query path, run on demand instead of by the nightly script.

``python -m scripts.poll`` is the scheduled caller of the same functions. These
routes let support run one pass, or one payment, without shell access.

The connection is autocommit here on purpose: ``poll_due`` opens one transaction
per payment and calls the biller between two of them, so a pass that fails on
payment 40 still commits the 39 before it.
"""

from __future__ import annotations

import psycopg
from fastapi import APIRouter, Query

from src.api.deps import AutocommitConnection
from src.api.schemas import DuePaymentOut, PaymentOut, PollIn, PollSummaryOut
from src.billers.registry import build_all, build_biller
from src.core.payments import get_payment
from src.core.polling import biller_code, due_payments, poll_due, poll_payment

router = APIRouter(prefix="/reconciliation", tags=["reconciliation"])


@router.get("/due", response_model=list[DuePaymentOut])
def due(
    limit: int = Query(default=100, ge=1, le=500),
    conn: psycopg.Connection = AutocommitConnection,
) -> list[DuePaymentOut]:
    """The payments whose next re-query is due now, oldest first."""
    return [DuePaymentOut.model_validate(payment) for payment in due_payments(conn, limit=limit)]


@router.post("/poll", response_model=PollSummaryOut)
def poll(
    payload: PollIn,
    conn: psycopg.Connection = AutocommitConnection,
) -> PollSummaryOut:
    """One pass over every due payment, each with its own biller adapter.

    This is the 1/5/15 minute retry (FR-13): a biller that never answered gets
    asked again, and its answer goes through the same mapping a callback uses.
    """
    summary = poll_due(conn, build_all(), limit=payload.limit)
    return PollSummaryOut(
        checked=summary.checked,
        completed=summary.completed,
        failed=summary.failed,
        still_waiting=summary.still_waiting,
        gave_up=summary.gave_up,
        report=summary.report(),
    )


@router.post("/payments/{reference}", response_model=PaymentOut)
def recheck(
    reference: str, conn: psycopg.Connection = AutocommitConnection
) -> PaymentOut:
    """Re-query one payment, whatever its clock says."""
    payment = get_payment(conn, reference=reference)
    biller = build_biller(biller_code(conn, payment))
    return PaymentOut.model_validate(poll_payment(conn, payment.id, biller))
