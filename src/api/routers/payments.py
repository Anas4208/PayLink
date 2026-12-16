"""Payments: create one, read it back, read its history, refund it.

Every route here is a thin translation: parse the request into the core's own
command object, call one service function, render what came back. The reference
is the handle a client uses, because that is what a customer quotes to support
and what the biller knows; the id stays inside.
"""

from __future__ import annotations

import hashlib
import json
import logging
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, Response

from src.api import errors
from src.api.deps import Connection
from src.api.lookup import payment_at
from src.api.routing import biller_for_service
from src.api.schemas import (
    BillerStatusOut,
    CreatedPaymentOut,
    CreatePaymentIn,
    PaymentEventOut,
    PaymentOut,
    QuoteIn,
    QuoteOut,
    RefundApproveIn,
    RefundIn,
    RefundOut,
)
from src.billers.interface import DEFAULT_DEADLINE_SECONDS
from src.billers.registry import build_biller
from src.broker.publisher import default_publisher
from src.core.errors import AccountBlocked, CoreError, LimitExceeded, VelocityExceeded
from src.core.fees import quote_fee, select_fee_rule
from src.core.payments import (
    approve_refund,
    create_payment,
    fee_rules_for_service,
    get_payment_history,
    pay_bill,
    refund_payment,
    require_service,
)
from src.core.polling import biller_code
from src.core.types import NewPayment
from src.notifications.notices import refusal_notice

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["payments"])

# The refusals that stop a payment before it exists: a blocked account, the
# velocity rule, and the two limits. Nothing was held and nothing was sent, so
# the customer is told why by this module - the money core's own notice step
# describes a payment, and there is no payment to describe.
REFUSALS = (AccountBlocked, VelocityExceeded, LimitExceeded)

IDEMPOTENCY_HEADER = "Idempotency-Key"
MONEY_QUANTUM = Decimal("0.01")


def canonical_hash(payload: CreatePaymentIn) -> str:
    """The fingerprint the core stores to tell a replay from a different request.

    Same key and same fingerprint returns the stored payment; same key and a
    different fingerprint is an IdempotencyConflict. The amount is normalised to
    two decimals first, so "250" and "250.00" are one request and not two.
    """
    body = {
        "customer_id": str(payload.customer_id),
        "service_id": str(payload.service_id),
        "account": payload.account,
        "amount": format(payload.amount.quantize(MONEY_QUANTUM), "f"),
        "agent_id": None if payload.agent_id is None else str(payload.agent_id),
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def tell_the_customer(
    conn: psycopg.Connection, customer_id: UUID, refusal: CoreError
) -> None:
    """Send the reason a payment was refused, and never let the send matter.

    The code comes from the same mapping that writes the HTTP answer, so the
    message and the status say the same thing. Best effort on purpose: section
    2.7 case 5 says a message must never fail, roll back or delay a payment, and
    a refusal is no different.
    """
    try:
        default_publisher().notify(
            refusal_notice(
                conn,
                customer_id=customer_id,
                code=errors.code_of(refusal),
                detail=str(refusal),
            )
        )
    except Exception:  # noqa: BLE001 - a message must not turn a refusal into a 500
        logger.exception(
            "could not tell customer %s why a payment was refused", customer_id
        )


def command(payload: CreatePaymentIn, idempotency_key: str) -> NewPayment:
    """The request as the core's own command object."""
    return NewPayment(
        customer_id=payload.customer_id,
        service_id=payload.service_id,
        account=payload.account,
        amount=payload.amount,
        idempotency_key=idempotency_key,
        request_hash=canonical_hash(payload),
        agent_id=payload.agent_id,
        deadline_seconds=(
            DEFAULT_DEADLINE_SECONDS
            if payload.deadline_seconds is None
            else payload.deadline_seconds
        ),
    )


@router.post("", status_code=201, response_model=CreatedPaymentOut)
def create(
    payload: CreatePaymentIn,
    response: Response,
    idempotency_key: Annotated[
        str, Header(alias=IDEMPOTENCY_HEADER, min_length=1, max_length=200)
    ],
    conn: psycopg.Connection = Connection,
) -> CreatedPaymentOut:
    """Create a payment in INITIATED, priced by the fee engine.

    201 for a new payment, 200 for a key that was already used with the same
    body: the stored payment comes back and nothing moves a second time.
    """
    try:
        result = create_payment(conn, command(payload, idempotency_key))
    except REFUSALS as refusal:
        tell_the_customer(conn, payload.customer_id, refusal)
        raise
    if result.replayed:
        response.status_code = 200
    return CreatedPaymentOut(
        payment=PaymentOut.model_validate(result.payment), replayed=result.replayed
    )


@router.post("/quote", response_model=QuoteOut)
def quote(payload: QuoteIn, conn: psycopg.Connection = Connection) -> QuoteOut:
    """What this service would charge for this amount (US-09).

    The same three steps a payment runs: the service check, the rule that prices
    it today, and the fee itself. A quote that a payment would refuse is refused
    here first, with the same status code. The biller's adapter is resolved too,
    because a service whose biller has none is a payment that fails after the
    money is held: the quote is where that has to be visible.
    """
    biller_for_service(conn, payload.service_id)
    require_service(conn, payload.service_id, payload.amount)
    rule = select_fee_rule(
        fee_rules_for_service(conn, payload.service_id),
        service_id=str(payload.service_id),
        amount=payload.amount,
    )
    quoted = quote_fee(payload.amount, rule)
    return QuoteOut(
        service_id=payload.service_id,
        amount=quoted.amount,
        fee=quoted.fee,
        total=quoted.total,
        rule_kind=rule.kind,
    )


@router.post("/pay", response_model=PaymentOut)
def pay(
    payload: CreatePaymentIn,
    idempotency_key: Annotated[
        str, Header(alias=IDEMPOTENCY_HEADER, min_length=1, max_length=200)
    ],
    conn: psycopg.Connection = Connection,
) -> PaymentOut:
    """Pay a bill end to end: create, hold, send, call the biller, settle (US-10).

    The biller is the one the service belongs to, resolved from the database, so
    a request cannot choose an adapter. A key that was already used returns the
    stored payment and never calls the biller twice.
    """
    biller = biller_for_service(conn, payload.service_id)
    try:
        return PaymentOut.model_validate(
            pay_bill(conn, command(payload, idempotency_key), biller)
        )
    except REFUSALS as refusal:
        tell_the_customer(conn, payload.customer_id, refusal)
        raise


@router.get("/{reference}", response_model=PaymentOut)
def read(reference: str, conn: psycopg.Connection = Connection) -> PaymentOut:
    """One payment, by the reference the customer quotes."""
    return PaymentOut.model_validate(payment_at(conn, reference))


@router.get("/{reference}/events", response_model=list[PaymentEventOut])
def events(
    reference: str, conn: psycopg.Connection = Connection
) -> list[PaymentEventOut]:
    """Every state change for one payment, oldest first (US-22)."""
    payment = payment_at(conn, reference)
    return [
        PaymentEventOut.model_validate(event)
        for event in get_payment_history(conn, payment.id)
    ]


@router.post("/{reference}/refund", status_code=201, response_model=RefundOut)
def refund(
    reference: str,
    payload: RefundIn,
    conn: psycopg.Connection = Connection,
) -> RefundOut:
    """Refund a COMPLETED payment (FR-27).

    With ``approved_by`` the refund is PAID and the customer wallet is credited
    in the same transaction; without it the refund is only REQUESTED and no
    money moves until an admin approves it.
    """
    payment = payment_at(conn, reference)
    return RefundOut.model_validate(
        refund_payment(
            conn,
            payment.id,
            reason=payload.reason,
            amount=payload.amount,
            approved_by=payload.approved_by,
        )
    )


@router.post("/{reference}/refunds/{refund_id}/approve", response_model=RefundOut)
def approve(
    reference: str,
    refund_id: UUID,
    payload: RefundApproveIn,
    conn: psycopg.Connection = Connection,
) -> RefundOut:
    """Approve a REQUESTED refund: PAID, and the customer wallet is credited (US-30).

    This is the second half of a refund. Before it, a refund was either approved
    as it was requested or never: the only way to approve one was to post it again
    with ``approved_by``, and that was always refused as over-refunding because the
    request counted against itself.
    """
    payment = payment_at(conn, reference)
    return RefundOut.model_validate(
        approve_refund(
            conn,
            payment.id,
            refund_id,
            approved_by=payload.approved_by,
            reason=payload.reason,
        )
    )


@router.get("/{reference}/biller-status", response_model=BillerStatusOut)
def biller_status(
    reference: str, conn: psycopg.Connection = Connection
) -> BillerStatusOut:
    """Ask the payment's own biller what it knows about our reference.

    A read of the biller, not of our database: this is what support runs when a
    payment is UNKNOWN and the re-queries have run out. It changes nothing.
    """
    payment = payment_at(conn, reference)
    code = biller_code(conn, payment)
    result = build_biller(code).check_status(payment.reference)
    return BillerStatusOut(
        biller=result.biller,
        reference=result.reference,
        outcome=result.outcome,
        amount=result.amount,
        biller_reference=result.biller_reference,
        error_code=result.error_code,
        error_message=result.error_message,
    )
