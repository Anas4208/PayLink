"""The money core: payment signatures, not yet implemented.

Every function takes an open psycopg connection and runs inside one
``with conn.transaction():`` block. Money moves and the state change that
explains it commit together or not at all.

Each body raises NotImplementedError for now. The signatures and the rules in
the docstrings are what the API layer, the biller adapters and the tests are
being written against.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from src.billers.interface import BillerInterface
from src.billers.models import CallbackEvent, PaymentResult
from src.core.types import (
    CallbackResult,
    CreateResult,
    NewPayment,
    Payment,
    PaymentEvent,
    Refund,
    WalletBalance,
)

if TYPE_CHECKING:  # psycopg is not a dependency of the skeleton yet
    import psycopg


def create_payment(conn: psycopg.Connection, cmd: NewPayment) -> CreateResult:
    """Read the service and its fee rule, compute the fee, insert the payment in
    INITIATED with its first event.

    Same key and same request_hash: return the stored payment with
    replayed=True and touch no money. Same key, different hash:
    IdempotencyConflict.

    Raises NotFoundError, ValidationError, AccountBlocked, LimitExceeded,
    IdempotencyConflict.
    """
    raise NotImplementedError


def hold_funds(conn: psycopg.Connection, payment_id: UUID) -> Payment:
    """INITIATED -> FUNDS_HELD.

    Locks the wallet row FOR UPDATE, reads the AVAILABLE balance from the
    ledger, then writes AVAILABLE -total and HELD +total. Two payments racing
    for one balance serialize on that lock, so the second sees the reduced
    balance and cannot go below zero.

    Raises InsufficientFunds (state untouched), InvalidTransition,
    NotFoundError.
    """
    raise NotImplementedError


def reject_payment(
    conn: psycopg.Connection,
    payment_id: UUID,
    *,
    reason: str,
    error_code: str | None = None,
) -> Payment:
    """INITIATED -> REJECTED, with the reason on the event.

    Raises InvalidTransition, NotFoundError.
    """
    raise NotImplementedError


def mark_sent(conn: psycopg.Connection, payment_id: UUID) -> Payment:
    """FUNDS_HELD -> SENT_TO_BILLER, immediately before the biller call.

    Raises InvalidTransition, NotFoundError.
    """
    raise NotImplementedError


def apply_biller_outcome(
    conn: psycopg.Connection, payment_id: UUID, result: PaymentResult
) -> Payment:
    """Map BillerOutcome onto the payment.

      ACCEPTED  -> COMPLETED (HELD -total, FEE_INCOME +fee, COMMISSION)
      PENDING   -> state unchanged, hold stays, waits for the callback
      REJECTED  -> FAILED, then REFUNDED, hold out
      NOT_FOUND -> UNKNOWN, hold stays, no refund

    Writes result.biller_reference when it is not None.

    Raises InvalidTransition, NotFoundError.
    """
    raise NotImplementedError


def record_callback(conn: psycopg.Connection, event: CallbackEvent) -> CallbackResult:
    """Insert (biller, event_id) into processed_callbacks; on conflict return
    duplicate=True and change nothing, so a repeated callback is logged by
    existing.

    Otherwise apply the outcome to the payment found by event.reference.
    Raises NotFoundError when the reference is unknown; the callback row is
    stored either way.
    """
    raise NotImplementedError


def release_hold(
    conn: psycopg.Connection,
    payment_id: UUID,
    *,
    reason: str,
    error_code: str | None = None,
) -> Payment:
    """HELD -total, AVAILABLE +total, then SENT_TO_BILLER or UNKNOWN -> FAILED ->
    REFUNDED in one transaction.

    Raises InvalidTransition, NotFoundError.
    """
    raise NotImplementedError


def refund_payment(
    conn: psycopg.Connection,
    payment_id: UUID,
    *,
    reason: str,
    amount: Decimal | None = None,
    approved_by: UUID | None = None,
) -> Refund:
    """FR-27 refund of a COMPLETED payment.

    Creates the refunds row and, when approved_by is set, credits the customer
    wallet. Does not change the payment state: COMPLETED is final.

    Raises NotFoundError, ValidationError, InvalidTransition.
    """
    raise NotImplementedError


def get_payment(
    conn: psycopg.Connection,
    *,
    reference: str | None = None,
    payment_id: UUID | None = None,
) -> Payment:
    """Read one payment by reference or by id.

    Raises NotFoundError.
    """
    raise NotImplementedError


def get_payment_history(
    conn: psycopg.Connection, payment_id: UUID
) -> list[PaymentEvent]:
    """Every state change for one payment, oldest first.

    Raises NotFoundError.
    """
    raise NotImplementedError


def get_wallet_balance(conn: psycopg.Connection, wallet_id: UUID) -> WalletBalance:
    """Available, held and total, summed from the ledger.

    Raises NotFoundError.
    """
    raise NotImplementedError


def pay_bill(
    conn: psycopg.Connection, cmd: NewPayment, biller: BillerInterface
) -> Payment:
    """The whole path: three transactions, none open across the biller call.

      1. create_payment
      2. hold_funds, then mark_sent
      3. biller.pay(PaymentRequest(reference=payment.reference,
                                   account=cmd.account,
                                   amount=payment.amount,
                                   currency=payment.currency),
                    deadline_seconds=cmd.deadline_seconds)
      4. apply_biller_outcome, or BillerTimeout / BillerUnavailable -> UNKNOWN

    A replayed key returns at step 1, so the biller is never called twice.
    Insufficient funds, a blocked account or a failed check end in
    reject_payment.
    """
    raise NotImplementedError
