"""The state machine's own steps, for support tooling and the billers' drivers.

A customer's normal path is one call that holds, sends and settles a payment.
These routes exist because every step of that path is a public function of the
money core, and support has to be able to run one step on its own: refuse a
payment that never got sent, give a stuck hold back, or record an answer that
arrived by telephone instead of by callback.

They are grouped under /ops/payments on purpose. They are not customer
endpoints: nothing here checks who is calling, because the service layer has no
identity to check (docs/api-gaps.md, gap 1).
"""

from __future__ import annotations

import psycopg
from fastapi import APIRouter

from src.api.deps import Connection
from src.api.schemas import OutcomeIn, PaymentOut, RejectIn, ReleaseIn
from src.billers.models import BillerOutcome, PaymentResult
from src.core.payments import (
    apply_biller_outcome,
    get_payment,
    hold_funds,
    mark_sent,
    reject_payment,
    release_hold,
)
from src.core.polling import biller_code

router = APIRouter(prefix="/ops/payments", tags=["ops"])


def payment_at(conn: psycopg.Connection, reference: str):
    return get_payment(conn, reference=reference)


@router.post("/{reference}/hold", response_model=PaymentOut)
def hold(reference: str, conn: psycopg.Connection = Connection) -> PaymentOut:
    """INITIATED -> FUNDS_HELD: take the total out of AVAILABLE and into HELD."""
    payment = payment_at(conn, reference)
    return PaymentOut.model_validate(hold_funds(conn, payment.id))


@router.post("/{reference}/send", response_model=PaymentOut)
def send(reference: str, conn: psycopg.Connection = Connection) -> PaymentOut:
    """FUNDS_HELD -> SENT_TO_BILLER, and start the 1/5/15 minute re-query clock."""
    payment = payment_at(conn, reference)
    return PaymentOut.model_validate(mark_sent(conn, payment.id))


@router.post("/{reference}/reject", response_model=PaymentOut)
def reject(
    reference: str, payload: RejectIn, conn: psycopg.Connection = Connection
) -> PaymentOut:
    """INITIATED -> REJECTED. No money has moved at this point, so none moves now."""
    payment = payment_at(conn, reference)
    return PaymentOut.model_validate(
        reject_payment(
            conn,
            payment.id,
            reason=payload.reason,
            error_code=payload.error_code,
        )
    )


@router.post("/{reference}/release", response_model=PaymentOut)
def release(
    reference: str, payload: ReleaseIn, conn: psycopg.Connection = Connection
) -> PaymentOut:
    """Give a held payment back: HELD out, AVAILABLE in, then FAILED -> REFUNDED."""
    payment = payment_at(conn, reference)
    return PaymentOut.model_validate(
        release_hold(
            conn,
            payment.id,
            reason=payload.reason,
            error_code=payload.error_code,
        )
    )


@router.post("/{reference}/outcome", response_model=PaymentOut)
def outcome(
    reference: str, payload: OutcomeIn, conn: psycopg.Connection = Connection
) -> PaymentOut:
    """Record what a biller said, through the same mapping a callback uses.

    The outcome is applied by ``apply_biller_outcome``, which is the function the
    TopUpNet callback and the re-query pass both go through, so an answer that
    arrives by telephone lands in exactly the state a callback would have put it
    in. The core expects to be inside a transaction here, the way ``pay_bill``
    calls it.
    """
    payment = payment_at(conn, reference)
    result = PaymentResult(
        biller=biller_code(conn, payment),
        reference=payment.reference,
        outcome=BillerOutcome(payload.outcome),
        amount=payload.amount,
        biller_reference=payload.biller_reference,
        error_code=payload.error_code,
        error_message=payload.error_message,
    )
    with conn.transaction():
        updated = apply_biller_outcome(conn, payment.id, result)
    return PaymentOut.model_validate(updated)
