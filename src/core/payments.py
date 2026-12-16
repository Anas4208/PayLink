"""The money core.

Every function takes an open psycopg connection and runs inside one
``with conn.transaction():`` block. Money moves and the state change that
explains it commit together or not at all.

Implemented here: ``create_payment`` (the payment reference and the row it
lives in), ``apply_biller_outcome`` and ``record_callback`` (the async biller
callback). The rest still raise NotImplementedError: their signatures and the
rules in their docstrings are what the API layer, the biller adapters and the
tests are being written against.

What a service costs is not decided here: ``src/core/fees.py`` reads the
fee_rules rows and answers that, so there is one implementation of the fee
kinds and the promotion window rather than one per caller.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.billers.interface import BillerInterface, BillerTimeout, BillerUnavailable
from src.billers.models import (
    BillerOutcome,
    CallbackEvent,
    PaymentRequest,
    PaymentResult,
)
from src.broker.publisher import MessagePublisher, default_publisher
from src.core import audit, fraud
from src.core.errors import (
    IdempotencyConflict,
    InsufficientFunds,
    InvalidTransition,
    NotFoundError,
    ReferenceExhausted,
    ValidationError,
    VelocityExceeded,
)
from src.core.fees import FeeRule, commission_for, fee_for_service
from src.core.types import (
    CallbackResult,
    CreateResult,
    LedgerEntry,
    NewPayment,
    Payment,
    PaymentEvent,
    PaymentState,
    Refund,
    RefundStatus,
    WalletBalance,
)
from src.notifications import Message, Notifier, notices_for

logger = logging.getLogger(__name__)

REFERENCE_PREFIX = "PL"
REFERENCE_ATTEMPTS = 3

# The unique index that makes one idempotency key one payment per customer. A
# request that loses the race to insert it gets a UniqueViolation on this index,
# which is a replay and not a database failure (see _insert_payment).
IDEMPOTENCY_INDEX = "payments_idem_uk"


class _ConcurrentReplay(Exception):
    """Another request inserted this idempotency key first.

    Raised by _insert_payment and caught in create_payment, which answers it with
    the stored payment. It never leaves this module.
    """

# What a payment that nobody answered is marked with, so support can tell a biller
# that was too slow from one that could not be reached at all.
TIMEOUT_ERROR_CODE = "BILLER_TIMEOUT"
UNAVAILABLE_ERROR_CODE = "BILLER_UNAVAILABLE"

# The re-query rungs, in minutes from the previous answer. src/core/polling.py
# drives them; the last rung is the last automatic attempt before the
# settlement file, which is the only thing left after that.
RECHECK_MINUTES = (1, 5, 15)

PAYMENT_COLUMNS = (
    "id, reference, idempotency_key, customer_id, agent_id, service_id, account, "
    "amount, fee, total, currency, state, biller_reference, error_code, "
    "error_message, created_at, updated_at, next_check_at, check_attempts"
)

# The states a callback can still move. Everything else is terminal, or a bug.
CALLBACK_STATES = (PaymentState.SENT_TO_BILLER, PaymentState.UNKNOWN)
# NOT_FOUND only comes back from check_status; the hold stays either way.
NOT_FOUND_STATES = (
    PaymentState.FUNDS_HELD,
    PaymentState.SENT_TO_BILLER,
    PaymentState.UNKNOWN,
)


# --- rows -------------------------------------------------------------------


def _fetchone(conn: psycopg.Connection, query: str, params: tuple = ()) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, params)
        return cursor.fetchone()


def payment_from_row(row: dict) -> Payment:
    return Payment(
        id=row["id"],
        reference=row["reference"],
        idempotency_key=row["idempotency_key"],
        customer_id=row["customer_id"],
        agent_id=row["agent_id"],
        service_id=row["service_id"],
        account=row["account"],
        amount=row["amount"],
        fee=row["fee"],
        total=row["total"],
        currency=row["currency"],
        state=PaymentState(row["state"]),
        biller_reference=row["biller_reference"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        next_check_at=row["next_check_at"],
        check_attempts=row["check_attempts"],
    )


def _lock_payment(conn: psycopg.Connection, payment_id: UUID) -> Payment:
    """The one payment row a callback holds, locked until the transaction ends."""
    row = _fetchone(
        conn, f"SELECT {PAYMENT_COLUMNS} FROM payments WHERE id = %s FOR UPDATE", (payment_id,)
    )
    if row is None:
        raise NotFoundError(f"no payment {payment_id}")
    return payment_from_row(row)


def _balance(conn: psycopg.Connection, wallet_id: UUID, bucket: str) -> Decimal:
    """A bucket's balance: the sum of its ledger rows, never a stored column."""
    row = _fetchone(
        conn,
        "SELECT coalesce(sum(amount), 0) AS balance FROM ledger_entries "
        "WHERE wallet_id = %s AND bucket = %s",
        (wallet_id, bucket),
    )
    return row["balance"]


def _refunded_total(
    conn: psycopg.Connection, payment_id: UUID, *, exclude: UUID | None = None
) -> Decimal:
    """The money this payment is already committed to refunding.

    A REQUESTED refund has moved nothing yet, but it is a promise against the
    same money, so it counts here: two requests can never both be paid. The one
    row that must not count is the row being approved, which is what ``exclude``
    is for (US-30).
    """
    row = _fetchone(
        conn,
        "SELECT coalesce(sum(amount), 0) AS total FROM refunds "
        "WHERE payment_id = %s AND status <> 'REJECTED' "
        "AND (%s::uuid IS NULL OR id <> %s::uuid)",
        (payment_id, exclude, exclude),
    )
    return row["total"]


def _pending_refund_hint(conn: psycopg.Connection, payment_id: UUID) -> str:
    """Where to approve the refund that is holding part of this payment."""
    row = _fetchone(
        conn,
        "SELECT id FROM refunds WHERE payment_id = %s AND status = 'REQUESTED' "
        "ORDER BY requested_at LIMIT 1",
        (payment_id,),
    )
    if row is None:
        return ""
    return (
        f"; refund {row['id']} is REQUESTED for this payment and can be approved "
        "with POST /payments/{reference}/refunds/{refund_id}/approve"
    )


def _refund_from_row(row: dict) -> Refund:
    return Refund(
        id=row["id"],
        payment_id=row["payment_id"],
        amount=row["amount"],
        status=RefundStatus(row["status"]),
        reason=row["reason"],
        approved_by=row["approved_by"],
        requested_at=row["requested_at"],
        decided_at=row["decided_at"],
    )


def schedule_recheck(
    conn: psycopg.Connection,
    payment_id: UUID,
    attempt: int,
    *,
    now: datetime | None = None,
    settled: bool = False,
) -> None:
    """Point a payment at its next re-query, or stop asking.

    ``attempt`` is how many re-queries have happened: 0 is the first rung, one
    minute after the payment was sent. ``settled`` (or running out of rungs)
    clears the clock instead, and the payment is then left to the settlement
    file.
    """
    if settled or attempt >= len(RECHECK_MINUTES):
        conn.execute(
            "UPDATE payments SET next_check_at = NULL, check_attempts = %s WHERE id = %s",
            (attempt, payment_id),
        )
        return
    moment = (now or datetime.now(timezone.utc)) + timedelta(minutes=RECHECK_MINUTES[attempt])
    conn.execute(
        "UPDATE payments SET next_check_at = %s, check_attempts = %s WHERE id = %s",
        (moment, attempt, payment_id),
    )


def _transition(
    conn: psycopg.Connection,
    payment: Payment,
    to_state: PaymentState,
    reason: str,
    *,
    error_code: str | None = None,
    error_message: str | None = None,
) -> Payment:
    """Move one payment, with the event row that explains the move."""
    conn.execute(
        """
        UPDATE payments
           SET state = %s,
               error_code = coalesce(%s, error_code),
               error_message = coalesce(%s, error_message),
               updated_at = now()
         WHERE id = %s
        """,
        (to_state.value, error_code, error_message, payment.id),
    )
    conn.execute(
        "INSERT INTO payment_events (payment_id, from_state, to_state, reason) "
        "VALUES (%s, %s, %s, %s)",
        (payment.id, payment.state.value, to_state.value, reason),
    )
    return replace(
        payment,
        state=to_state,
        error_code=payment.error_code if error_code is None else error_code,
        error_message=payment.error_message if error_message is None else error_message,
    )


def _require_state(payment: Payment, allowed: tuple[PaymentState, ...], outcome: BillerOutcome) -> None:
    if payment.state not in allowed:
        raise InvalidTransition(
            f"{outcome.value} is not allowed from {payment.state.value} "
            f"on payment {payment.id}"
        )


# --- the payment reference ---------------------------------------------------


def _new_reference() -> str:
    """PL plus 12 uppercase hex characters, from a CSPRNG.

    Nothing about the customer, the account, the amount or the date is encoded,
    so nothing can leak from it and it cannot enumerate other payments.
    """
    return f"{REFERENCE_PREFIX}{secrets.token_hex(6).upper()}"


def _insert_payment(
    conn: psycopg.Connection, cmd: NewPayment, fee: Decimal, total: Decimal
) -> UUID:
    """Insert one payment, regenerating only when a reference is already taken."""
    for _ in range(REFERENCE_ATTEMPTS):
        reference = _new_reference()
        try:
            # A savepoint: a collision must not poison the caller's transaction.
            with conn.transaction():
                row = _fetchone(
                    conn,
                    """
                    INSERT INTO payments (reference, idempotency_key, request_hash,
                                          customer_id, agent_id, service_id, account,
                                          amount, fee, total, state)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        reference,
                        cmd.idempotency_key,
                        cmd.request_hash,
                        cmd.customer_id,
                        cmd.agent_id,
                        cmd.service_id,
                        cmd.account,
                        cmd.amount,
                        fee,
                        total,
                        PaymentState.INITIATED.value,
                    ),
                )
                return row["id"]
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name == IDEMPOTENCY_INDEX:
                # A concurrent request with the same key won: a replay, not a fault.
                raise _ConcurrentReplay from error
            if error.diag.constraint_name != "payments_reference_key":
                raise
            logger.warning("payment reference %s was already taken; generating another", reference)
    raise ReferenceExhausted(
        f"no free payment reference in {REFERENCE_ATTEMPTS} attempts"
    )


def require_service(conn: psycopg.Connection, service_id: UUID, amount: Decimal) -> None:
    """The service exists, is on, and the amount is inside its range.

    Public because a quote has to refuse exactly what a payment would refuse: a
    price promised for a service that cannot take the payment is worse than no
    price at all.

    Raises NotFoundError and ValidationError.
    """
    service = _fetchone(
        conn,
        "SELECT min_amount, max_amount, active FROM biller_services WHERE id = %s",
        (service_id,),
    )
    if service is None:
        raise NotFoundError(f"no service {service_id}")
    if not service["active"]:
        raise ValidationError("this service is not active")
    if not service["min_amount"] <= amount <= service["max_amount"]:
        raise ValidationError(
            f"amount must be between {service['min_amount']} and {service['max_amount']}"
        )


def fee_rules_for_service(conn: psycopg.Connection, service_id: UUID) -> list[FeeRule]:
    """This service's fee rules, in the shape the engine reads.

    The public reader: create_payment and the quote route both price a service
    through this one query, so a quote cannot read a different set of rows from
    the one a payment is charged against.

    Which of them applies is the engine's decision, not this query's: no
    ORDER BY here, because the answer does not depend on the order rows arrive
    in.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT kind, params, promo_start, promo_end, effective_from,
                   service_id, created_at
              FROM fee_rules
             WHERE service_id = %s
            """,
            (service_id,),
        )
        return [FeeRule.from_row(row) for row in cursor.fetchall()]


def create_payment(conn: psycopg.Connection, cmd: NewPayment) -> CreateResult:
    """Create one payment, and keep the fraud block a refusal decides on.

    Two transactions, in this order, because a block cannot live in the
    transaction that is about to roll back: ``_create_payment`` refuses the
    payment, its transaction rolls back with everything in it, and the account
    block the velocity rule decided on is then written on its own. Without that
    second step an account that tripped the rule would be refused once and stay
    open, which is the state US-21 says must not happen.

    Raises everything ``_create_payment`` raises, unchanged.
    """
    try:
        return _create_payment(conn, cmd)
    except VelocityExceeded as refusal:
        fraud.apply_block(conn, refusal)
        raise


def _create_payment(conn: psycopg.Connection, cmd: NewPayment) -> CreateResult:
    """Read the service, ask the fee engine what it costs, insert the payment in
    INITIATED with its first event.

    Same key and same request_hash: return the stored payment with
    replayed=True and touch no money. Same key, different hash:
    IdempotencyConflict.

    The fraud chain (FR-18, FR-19, FR-21 in src/core/fraud.py) runs after the fee
    is known, because the daily limit counts the total with the fee, and before
    the row is inserted, so a refused payment leaves nothing behind. A replayed
    key is answered before the chain runs: the payment it returns was already
    checked when it was made.

    Raises NotFoundError, ValidationError, AccountBlocked, VelocityExceeded,
    LimitExceeded, IdempotencyConflict. Also FeeRuleError when no rule covers
    the service today, which is a configuration fault rather than a bad request:
    it is not a CoreError, so the API layer answers it as a server error and
    nobody is charged a fee nobody chose.
    """
    with conn.transaction():
        replay = _fetchone(
            conn,
            f"SELECT request_hash, {PAYMENT_COLUMNS} FROM payments "
            "WHERE customer_id = %s AND idempotency_key = %s",
            (cmd.customer_id, cmd.idempotency_key),
        )
        if replay is not None:
            if replay["request_hash"] != cmd.request_hash:
                raise IdempotencyConflict(
                    "this idempotency key was already used for a different request"
                )
            return CreateResult(payment=payment_from_row(replay), replayed=True)

        # The account rule on its own, before the service and the fee: an account
        # that cannot pay is refused as blocked rather than as a bad amount. The
        # rest of the chain needs the total, which only exists once the fee engine
        # has priced the service, so it runs below - and its first rule is this
        # same check, which is what makes the chain complete on its own.
        fraud.refuse_blocked_account(conn, cmd.customer_id)
        require_service(conn, cmd.service_id, cmd.amount)

        fee = fee_for_service(
            fee_rules_for_service(conn, cmd.service_id),
            service_id=str(cmd.service_id),
            amount=cmd.amount,
        )
        # FR-18, FR-19 and FR-21 as one chain (src/core/fraud.py), and before
        # anything is written: a payment the chain refuses leaves no row behind
        # and no biller ever sees it. The total is what the daily limit counts.
        total = cmd.amount + fee
        fraud.enforce(
            conn,
            customer_id=cmd.customer_id,
            amount=cmd.amount,
            total=total,
        )
        try:
            payment_id = _insert_payment(conn, cmd, fee, total)
        except _ConcurrentReplay:
            # Two requests with one key both got past the SELECT above and the
            # other one inserted first. This request is the replay it would have
            # been a moment later, so it answers with the stored payment: a
            # retry on a slow network must never become a 5xx (US-11, NFR-1).
            stored = _fetchone(
                conn,
                f"SELECT request_hash, {PAYMENT_COLUMNS} FROM payments "
                "WHERE customer_id = %s AND idempotency_key = %s",
                (cmd.customer_id, cmd.idempotency_key),
            )
            if stored is None:  # the winner rolled back: nothing to replay
                raise
            if stored["request_hash"] != cmd.request_hash:
                raise IdempotencyConflict(
                    "this idempotency key was already used for a different request"
                ) from None
            return CreateResult(payment=payment_from_row(stored), replayed=True)
        _transition(
            conn,
            _lock_payment(conn, payment_id),
            PaymentState.INITIATED,
            "payment created",
        )
        return CreateResult(payment=get_payment(conn, payment_id=payment_id), replayed=False)


# --- the biller's answer -----------------------------------------------------


def _wallet_id(
    conn: psycopg.Connection, owner_type: str, owner_id: UUID | None = None
) -> UUID:
    if owner_id is None:
        row = _fetchone(
            conn,
            "SELECT id FROM wallets WHERE owner_type = %s ORDER BY created_at LIMIT 1",
            (owner_type,),
        )
    else:
        row = _fetchone(
            conn,
            "SELECT id FROM wallets WHERE owner_type = %s AND owner_id = %s",
            (owner_type, owner_id),
        )
    if row is None:
        raise NotFoundError(f"no {owner_type} wallet" + (f" for {owner_id}" if owner_id else ""))
    return row["id"]


def wallet_id_for_customer(conn: psycopg.Connection, customer_id: UUID) -> UUID:
    """The wallet a customer's money lives in.

    Public because registering and signing in both answer with it: without it the
    first three steps of a demo (register, top up, read the balance) need a psql
    query, because no endpoint returned a wallet id.

    Raises NotFoundError.
    """
    return _wallet_id(conn, "CUSTOMER", customer_id)


def _ledger_entry(
    conn: psycopg.Connection,
    wallet_id: UUID,
    payment_id: UUID,
    entry_type: str,
    bucket: str,
    amount: Decimal,
    reason: str,
    *,
    actor: audit.Actor | None = None,
) -> None:
    """One money movement, and the audit row that records it (FR-25).

    Every ledger row in the system is written here, which is what makes "100% of
    money movements have an audit record" (NFR-5) a property of the code rather
    than of remembering: the two inserts are in one transaction, so a movement
    that cannot be recorded does not happen either.

    The before and after are the bucket's balance around the row, read from the
    ledger itself rather than from a stored column, so the audit trail shows the
    balance move and not only the entry.
    """
    if amount == 0:  # the schema refuses a zero row, and a zero fee is real
        return
    before = _balance(conn, wallet_id, bucket)
    row = _fetchone(
        conn,
        """
        INSERT INTO ledger_entries (wallet_id, payment_id, entry_type, bucket, amount, reason)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (wallet_id, payment_id, entry_type, bucket, amount, reason),
    )
    audit.record(
        conn,
        actor=actor or audit.SYSTEM,
        action=f"LEDGER_{entry_type}",
        entity_type="LEDGER_ENTRY",
        entity_id=row["id"],
        before={"bucket": bucket, "balance": audit.money(before)},
        after={"bucket": bucket, "balance": audit.money(before + amount)},
        reason=reason,
    )


def _write_biller_reference(
    conn: psycopg.Connection, payment: Payment, result: PaymentResult
) -> Payment:
    """First write wins: a later answer never overwrites the stored reference."""
    if result.biller_reference is None:
        return payment
    if payment.biller_reference is not None:
        if payment.biller_reference != result.biller_reference:
            logger.warning(
                "payment %s keeps biller_reference %s; the biller sent %s",
                payment.id,
                payment.biller_reference,
                result.biller_reference,
            )
        return payment
    conn.execute(
        "UPDATE payments SET biller_reference = %s, updated_at = now() WHERE id = %s",
        (result.biller_reference, payment.id),
    )
    return replace(payment, biller_reference=result.biller_reference)


def _complete(
    conn: psycopg.Connection,
    payment: Payment,
    result: PaymentResult,
    *,
    actor: audit.Actor | None = None,
) -> Payment:
    """ACCEPTED: the hold becomes the charge, the fee and the commission land."""
    actor = actor or audit.Actor.customer(payment.customer_id)
    payment = _write_biller_reference(conn, payment, result)
    customer_wallet = _wallet_id(conn, "CUSTOMER", payment.customer_id)
    platform_wallet = _wallet_id(conn, "PLATFORM")
    _ledger_entry(
        conn,
        customer_wallet,
        payment.id,
        "CHARGE",
        "HELD",
        -payment.total,
        "payment completed",
        actor=actor,
    )
    _ledger_entry(
        conn,
        platform_wallet,
        payment.id,
        "FEE_INCOME",
        "AVAILABLE",
        payment.fee,
        "fee income",
        actor=actor,
    )
    if payment.agent_id is not None:
        commission = commission_for(payment.fee)
        _ledger_entry(
            conn,
            _wallet_id(conn, "AGENT", payment.agent_id),
            payment.id,
            "COMMISSION",
            "AVAILABLE",
            commission,
            "agent commission",
            actor=actor,
        )
    # Nothing is left to ask the biller about a settled payment, so the re-query
    # clock is cleared here: a COMPLETED payment must not read as "will be
    # checked again" on the wire. The row is what matters, and the value carried
    # on the payment is cleared with it so the answer says the same thing.
    schedule_recheck(conn, payment.id, payment.check_attempts, settled=True)
    payment = replace(payment, next_check_at=None)
    return _transition(conn, payment, PaymentState.COMPLETED, "the biller accepted the payment")


def _release_held_funds(
    conn: psycopg.Connection,
    payment: Payment,
    reason: str,
    *,
    actor: audit.Actor | None = None,
) -> None:
    """HELD -total, AVAILABLE +total: the only automatic release."""
    actor = actor or audit.Actor.customer(payment.customer_id)
    wallet = _wallet_id(conn, "CUSTOMER", payment.customer_id)
    _ledger_entry(
        conn, wallet, payment.id, "HOLD_RELEASE", "HELD", -payment.total, reason, actor=actor
    )
    _ledger_entry(
        conn, wallet, payment.id, "HOLD_RELEASE", "AVAILABLE", payment.total, reason, actor=actor
    )


def apply_biller_outcome(
    conn: psycopg.Connection,
    payment_id: UUID,
    result: PaymentResult,
    *,
    actor: audit.Actor | None = None,
) -> Payment:
    """Map BillerOutcome onto the payment.

      ACCEPTED  -> COMPLETED (HELD -total, FEE_INCOME +fee, COMMISSION)
      PENDING   -> state unchanged, hold stays, waits for the callback
      REJECTED  -> FAILED, then REFUNDED, hold out
      NOT_FOUND -> UNKNOWN, hold stays, no refund

    Writes result.biller_reference when it is not None.

    Raises InvalidTransition, NotFoundError.
    """
    payment = _lock_payment(conn, payment_id)

    if result.outcome is BillerOutcome.ACCEPTED:
        _require_state(payment, CALLBACK_STATES, result.outcome)
        return _complete(conn, payment, result, actor=actor)

    if result.outcome is BillerOutcome.PENDING:
        _require_state(payment, CALLBACK_STATES, result.outcome)
        return _write_biller_reference(conn, payment, result)

    if result.outcome is BillerOutcome.REJECTED:
        _require_state(payment, CALLBACK_STATES, result.outcome)
        reason = result.error_message or "the biller rejected the payment"
        _release_held_funds(conn, payment, reason, actor=actor)
        payment = _transition(
            conn,
            payment,
            PaymentState.FAILED,
            reason,
            error_code=result.error_code,
            error_message=result.error_message,
        )
        return _transition(conn, payment, PaymentState.REFUNDED, reason)

    _require_state(payment, NOT_FOUND_STATES, result.outcome)
    payment = _write_biller_reference(conn, payment, result)
    return _transition(
        conn,
        payment,
        PaymentState.UNKNOWN,
        result.error_message or "the biller has no record of it",
        error_code=result.error_code,
        error_message=result.error_message,
    )


def unknown_result(biller: str, payment: Payment, error: Exception) -> PaymentResult:
    """No answer is not an answer.

    A timeout or an unreachable biller becomes the outcome that already maps to
    UNKNOWN, so there is one rule for "we do not know yet" and not two. The code
    says which of the two it was, because support has to know whether the request
    may have reached the biller.
    """
    timed_out = isinstance(error, BillerTimeout)
    return PaymentResult(
        biller=biller,
        reference=payment.reference,
        outcome=BillerOutcome.NOT_FOUND,
        amount=payment.amount,
        error_code=TIMEOUT_ERROR_CODE if timed_out else UNAVAILABLE_ERROR_CODE,
        error_message=f"{type(error).__name__}: {error}",
    )


def _payment_result(event: CallbackEvent) -> PaymentResult:
    return PaymentResult(
        biller=event.biller,
        reference=event.reference,
        outcome=event.outcome,
        amount=event.amount,
        biller_reference=event.biller_reference,
        raw=event.payload,
    )


def _insert_callback(
    conn: psycopg.Connection, event: CallbackEvent, payment_id: UUID | None
) -> UUID | None:
    """The dedupe. No row back means this event was already processed."""
    row = _fetchone(
        conn,
        """
        INSERT INTO processed_callbacks (biller, event_id, payment_id, outcome, amount, payload)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (biller, event_id) DO NOTHING
        RETURNING id
        """,
        (
            event.biller,
            event.event_id,
            payment_id,
            event.outcome.value,
            event.amount,
            Jsonb(event.payload),
        ),
    )
    return None if row is None else row["id"]


def _stored_not_applied(
    conn: psycopg.Connection, callback_id: UUID, payment: Payment | None, reason: str
) -> CallbackResult:
    """Keep the callback row, record why the payment did not move, change nothing else."""
    conn.execute(
        "UPDATE processed_callbacks SET payload = payload || %s::jsonb WHERE id = %s",
        (Jsonb({"applied": False, "reason": reason}), callback_id),
    )
    return CallbackResult(duplicate=False, payment=payment, applied=False, reason=reason)


def record_callback(
    conn: psycopg.Connection,
    event: CallbackEvent,
    *,
    actor: audit.Actor | None = None,
) -> CallbackResult:
    """Insert (biller, event_id) into processed_callbacks; on conflict return
    duplicate=True and change nothing, so a repeated callback is logged by
    existing.

    Otherwise apply the outcome to the payment found by event.reference.
    Raises NotFoundError when the reference is unknown; the callback row is
    stored either way.
    """
    unknown = False
    result: CallbackResult

    with conn.transaction():
        found = _fetchone(
            conn, f"SELECT {PAYMENT_COLUMNS} FROM payments WHERE reference = %s", (event.reference,)
        )
        payment = None if found is None else payment_from_row(found)
        callback_id = _insert_callback(conn, event, None if payment is None else payment.id)

        if callback_id is None:
            # The first delivery already decided this event. Its body is the record.
            result = CallbackResult(
                duplicate=True, payment=payment, applied=False, reason="duplicate"
            )
            # Hard case 6: a duplicate is ignored, and being ignored is part of
            # the record. Nothing about the payment moves; the audit log says the
            # second delivery arrived and that it changed nothing.
            audit.record(
                conn,
                actor=audit.SYSTEM,
                action="CALLBACK_DUPLICATE",
                entity_type="PAYMENT",
                entity_id=payment.id if payment is not None else event.reference,
                after={"biller": event.biller, "event_id": event.event_id},
                reason=(
                    f"{event.biller} delivered event {event.event_id} for "
                    f"{event.reference} again; the first delivery already decided it"
                ),
            )
        elif payment is None:
            unknown = True
            result = _stored_not_applied(conn, callback_id, None, "unknown_reference")
        elif event.amount != payment.amount:
            result = _stored_not_applied(conn, callback_id, payment, "amount_mismatch")
        else:
            try:
                # A savepoint, so a refused transition keeps the callback row.
                with conn.transaction():
                    applied = apply_biller_outcome(
                        conn, payment.id, _payment_result(event), actor=actor
                    )
            except InvalidTransition:
                result = _stored_not_applied(
                    conn, callback_id, _lock_payment(conn, payment.id), "conflict"
                )
            else:
                result = CallbackResult(duplicate=False, payment=applied, applied=True)

    if unknown:
        raise NotFoundError(f"no payment with reference {event.reference}")
    return result


# --- the hold and the biller call -------------------------------------------


def hold_funds(
    conn: psycopg.Connection, payment_id: UUID, *, actor: audit.Actor | None = None
) -> Payment:
    """INITIATED -> FUNDS_HELD.

    Locks the wallet row FOR UPDATE, reads the AVAILABLE balance from the
    ledger, then writes AVAILABLE -total and HELD +total. Two payments racing
    for one balance serialize on that lock, so the second sees the reduced
    balance and cannot go below zero.

    Raises InsufficientFunds (state untouched), InvalidTransition,
    NotFoundError.
    """
    with conn.transaction():
        payment = _lock_payment(conn, payment_id)
        if payment.state is not PaymentState.INITIATED:
            raise InvalidTransition(
                f"a hold is not allowed from {payment.state.value} on payment {payment.id}"
            )
        wallet = _wallet_id(conn, "CUSTOMER", payment.customer_id)
        # Lock the wallet itself, not only its rows: the second of two payments
        # racing for one balance waits here and then reads what the first left.
        _fetchone(conn, "SELECT id FROM wallets WHERE id = %s FOR UPDATE", (wallet,))
        available = _balance(conn, wallet, "AVAILABLE")
        if available < payment.total:
            raise InsufficientFunds(
                f"payment {payment.id} needs {payment.total}, "
                f"the wallet has {available} available"
            )
        actor = actor or audit.Actor.customer(payment.customer_id)
        _ledger_entry(
            conn, wallet, payment.id, "HOLD", "AVAILABLE", -payment.total, "hold", actor=actor
        )
        _ledger_entry(
            conn, wallet, payment.id, "HOLD", "HELD", payment.total, "hold", actor=actor
        )
        return _transition(conn, payment, PaymentState.FUNDS_HELD, "funds held")


def mark_sent(conn: psycopg.Connection, payment_id: UUID) -> Payment:
    """FUNDS_HELD -> SENT_TO_BILLER, immediately before the biller call.

    Also starts the re-query clock: the first check is due one minute from now,
    so a biller that never answers is not left holding the money unattended.

    Raises InvalidTransition, NotFoundError.
    """
    with conn.transaction():
        payment = _lock_payment(conn, payment_id)
        if payment.state is not PaymentState.FUNDS_HELD:
            raise InvalidTransition(
                f"a send is not allowed from {payment.state.value} on payment {payment.id}"
            )
        _transition(conn, payment, PaymentState.SENT_TO_BILLER, "sent to the biller")
        schedule_recheck(conn, payment.id, 0)
        return get_payment(conn, payment_id=payment.id)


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
    with conn.transaction():
        payment = _lock_payment(conn, payment_id)
        if payment.state is not PaymentState.INITIATED:
            raise InvalidTransition(
                f"a rejection is not allowed from {payment.state.value} on payment {payment.id}"
            )
        return _transition(
            conn,
            payment,
            PaymentState.REJECTED,
            reason,
            error_code=error_code,
            error_message=reason,
        )


def release_hold(
    conn: psycopg.Connection,
    payment_id: UUID,
    *,
    reason: str,
    error_code: str | None = None,
    actor: audit.Actor | None = None,
) -> Payment:
    """HELD -total, AVAILABLE +total, then SENT_TO_BILLER or UNKNOWN -> FAILED ->
    REFUNDED in one transaction.

    Raises InvalidTransition, NotFoundError.
    """
    with conn.transaction():
        payment = _lock_payment(conn, payment_id)
        _require_state(payment, CALLBACK_STATES, BillerOutcome.REJECTED)
        _release_held_funds(conn, payment, reason, actor=actor)
        payment = _transition(
            conn,
            payment,
            PaymentState.FAILED,
            reason,
            error_code=error_code,
            error_message=reason,
        )
        return _transition(conn, payment, PaymentState.REFUNDED, reason)


def refund_payment(
    conn: psycopg.Connection,
    payment_id: UUID,
    *,
    reason: str,
    amount: Decimal | None = None,
    approved_by: UUID | None = None,
    actor: audit.Actor | None = None,
) -> Refund:
    """FR-27 refund of a COMPLETED payment.

    Creates the refunds row and, when approved_by is set, credits the customer
    wallet. Does not change the payment state: COMPLETED is final.

    Raises NotFoundError, ValidationError, InvalidTransition.
    """
    with conn.transaction():
        payment = _lock_payment(conn, payment_id)
        if payment.state is not PaymentState.COMPLETED:
            raise InvalidTransition(
                f"only a COMPLETED payment can be refunded, not {payment.state.value}"
            )
        requested = payment.amount if amount is None else amount
        if requested <= 0:
            raise ValidationError("a refund must be positive")
        already = _refunded_total(conn, payment.id)
        if already + requested > payment.amount:
            raise ValidationError(
                f"refunds for payment {payment.id} would total {already + requested}, "
                f"more than the {payment.amount} paid"
                + _pending_refund_hint(conn, payment.id)
            )
        status = RefundStatus.PAID if approved_by is not None else RefundStatus.REQUESTED
        row = _fetchone(
            conn,
            """
            INSERT INTO refunds (payment_id, amount, status, reason, approved_by, decided_at)
            VALUES (%s, %s, %s, %s, %s, CASE WHEN %s THEN now() END)
            RETURNING id, payment_id, amount, status, reason, approved_by,
                      requested_at, decided_at
            """,
            (payment.id, requested, status.value, reason, approved_by, approved_by is not None),
        )
        if approved_by is not None:
            wallet = _wallet_id(conn, "CUSTOMER", payment.customer_id)
            _ledger_entry(
                conn,
                wallet,
                payment.id,
                "REFUND",
                "AVAILABLE",
                requested,
                reason,
                actor=actor or audit.Actor.admin(approved_by),
            )
        return _refund_from_row(row)


REFUND_COLUMNS = (
    "id, payment_id, amount, status, reason, approved_by, requested_at, decided_at"
)


def approve_refund(
    conn: psycopg.Connection,
    payment_id: UUID,
    refund_id: UUID,
    *,
    approved_by: UUID,
    reason: str | None = None,
    actor: audit.Actor | None = None,
) -> Refund:
    """Approve a REQUESTED refund: PAID, and the customer wallet is credited (US-30).

    The cap counts every refund that has not been rejected *except this row*. That
    is the whole of the old bug: the request was counted against itself, so a full
    refund could never be approved - only a smaller one than was asked for.

    Raises NotFoundError, InvalidTransition, ValidationError.
    """
    with conn.transaction():
        payment = _lock_payment(conn, payment_id)
        row = _fetchone(
            conn,
            f"SELECT {REFUND_COLUMNS} FROM refunds "
            "WHERE id = %s AND payment_id = %s FOR UPDATE",
            (refund_id, payment.id),
        )
        if row is None:
            raise NotFoundError(f"no refund {refund_id} for payment {payment.id}")
        refund = _refund_from_row(row)
        if refund.status is not RefundStatus.REQUESTED:
            raise InvalidTransition(
                f"only a REQUESTED refund can be approved, not {refund.status.value}"
            )
        already = _refunded_total(conn, payment.id, exclude=refund.id)
        if already + refund.amount > payment.amount:
            raise ValidationError(
                f"refunds for payment {payment.id} would total {already + refund.amount}, "
                f"more than the {payment.amount} paid"
            )
        if _fetchone(conn, "SELECT 1 FROM admin_users WHERE id = %s", (approved_by,)) is None:
            raise NotFoundError(f"no admin {approved_by} to approve this refund")
        decided = _fetchone(
            conn,
            "UPDATE refunds SET status = %s, approved_by = %s, decided_at = now() "
            f"WHERE id = %s RETURNING {REFUND_COLUMNS}",
            (RefundStatus.PAID.value, approved_by, refund.id),
        )
        _ledger_entry(
            conn,
            _wallet_id(conn, "CUSTOMER", payment.customer_id),
            payment.id,
            "REFUND",
            "AVAILABLE",
            refund.amount,
            reason or refund.reason,
            actor=actor or audit.Actor.admin(approved_by),
        )
        return _refund_from_row(decided)


def get_payment(
    conn: psycopg.Connection,
    *,
    reference: str | None = None,
    payment_id: UUID | None = None,
) -> Payment:
    """Read one payment by reference or by id.

    Raises NotFoundError.
    """
    if reference is None and payment_id is None:
        raise ValidationError("get_payment needs a reference or a payment_id")
    if payment_id is not None:
        row = _fetchone(
            conn, f"SELECT {PAYMENT_COLUMNS} FROM payments WHERE id = %s", (payment_id,)
        )
    else:
        row = _fetchone(
            conn, f"SELECT {PAYMENT_COLUMNS} FROM payments WHERE reference = %s", (reference,)
        )
    if row is None:
        raise NotFoundError("no such payment")
    return payment_from_row(row)


def get_payment_history(
    conn: psycopg.Connection, payment_id: UUID
) -> list[PaymentEvent]:
    """Every state change for one payment, oldest first.

    Two events written in the same transaction share their timestamp, because
    ``at`` defaults to now(); the schema has no sequence to break that tie.

    Raises NotFoundError.
    """
    if _fetchone(conn, "SELECT id FROM payments WHERE id = %s", (payment_id,)) is None:
        raise NotFoundError(f"no payment {payment_id}")
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT id, payment_id, from_state, to_state, reason, at FROM payment_events "
            "WHERE payment_id = %s ORDER BY at",
            (payment_id,),
        )
        rows = cursor.fetchall()
    return [
        PaymentEvent(
            id=row["id"],
            payment_id=row["payment_id"],
            from_state=None if row["from_state"] is None else PaymentState(row["from_state"]),
            to_state=PaymentState(row["to_state"]),
            reason=row["reason"],
            at=row["at"],
        )
        for row in rows
    ]


def get_wallet_balance(conn: psycopg.Connection, wallet_id: UUID) -> WalletBalance:
    """Available, held and total, summed from the ledger.

    Raises NotFoundError.
    """
    if _fetchone(conn, "SELECT id FROM wallets WHERE id = %s", (wallet_id,)) is None:
        raise NotFoundError(f"no wallet {wallet_id}")
    available = _balance(conn, wallet_id, "AVAILABLE")
    held = _balance(conn, wallet_id, "HELD")
    return WalletBalance(available=available, held=held, total=available + held)


LEDGER_COLUMNS = (
    "id, wallet_id, payment_id, entry_type, bucket, amount, reason, created_at"
)


def _ledger_entry_from_row(row: dict) -> LedgerEntry:
    return LedgerEntry(
        id=row["id"],
        wallet_id=row["wallet_id"],
        payment_id=row["payment_id"],
        entry_type=row["entry_type"],
        bucket=row["bucket"],
        amount=row["amount"],
        reason=row["reason"],
        created_at=row["created_at"],
    )


def ledger_history(
    conn: psycopg.Connection, wallet_id: UUID, *, limit: int = 50
) -> list[LedgerEntry]:
    """A wallet's ledger rows, newest first (US-03).

    The balance is the sum of these rows, so this is the record behind the number
    get_wallet_balance returns. Raises NotFoundError for a wallet that does not
    exist, so an empty list always means an empty wallet and never a typo.
    """
    if _fetchone(conn, "SELECT id FROM wallets WHERE id = %s", (wallet_id,)) is None:
        raise NotFoundError(f"no wallet {wallet_id}")
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            f"SELECT {LEDGER_COLUMNS} FROM ledger_entries WHERE wallet_id = %s "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            (wallet_id, limit),
        )
        rows = cursor.fetchall()
    return [_ledger_entry_from_row(row) for row in rows]


def _require_positive(amount: Decimal, what: str) -> Decimal:
    if not isinstance(amount, Decimal):
        raise ValidationError(f"{what} must be a Decimal, not {type(amount).__name__}")
    if amount <= 0:
        raise ValidationError(f"{what} must be positive")
    return amount


def top_up_card(
    conn: psycopg.Connection,
    wallet_id: UUID,
    amount: Decimal,
    *,
    reason: str | None = None,
    actor: audit.Actor | None = None,
) -> WalletBalance:
    """Card top-up (US-04): one TOPUP_CARD row in AVAILABLE, and the new balance.

    A declined card never reaches this function: the decision belongs to whoever
    talks to the acquirer, and a refusal there means no row is written at all.
    Raises ValidationError for a non-positive amount, NotFoundError for a wallet
    that does not exist.
    """
    amount = _require_positive(amount, "a top-up amount")
    with conn.transaction():
        if _fetchone(conn, "SELECT id FROM wallets WHERE id = %s FOR UPDATE", (wallet_id,)) is None:
            raise NotFoundError(f"no wallet {wallet_id}")
        _ledger_entry(
            conn,
            wallet_id,
            None,
            "TOPUP_CARD",
            "AVAILABLE",
            amount,
            reason or "card top-up",
            actor=actor or audit.SYSTEM,
        )
        return get_wallet_balance(conn, wallet_id)


def agent_cash_top_up(
    conn: psycopg.Connection,
    agent_id: UUID,
    customer_id: UUID,
    amount: Decimal,
    *,
    reason: str | None = None,
    actor: audit.Actor | None = None,
) -> WalletBalance:
    """Agent cash top-up (US-05): two rows, the agent's out and the customer's in.

    The agent's wallet must cover it; a wallet that cannot is InsufficientFunds
    and nothing is written, because the two rows commit together or not at all.
    Both wallets are locked before either is read, in one statement, so two
    top-ups between the same pair cannot deadlock each other.

    Raises ValidationError, NotFoundError, InsufficientFunds.
    """
    amount = _require_positive(amount, "a top-up amount")
    with conn.transaction():
        agent_wallet = _wallet_id(conn, "AGENT", agent_id)
        customer_wallet = _wallet_id(conn, "CUSTOMER", customer_id)
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM wallets WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                ([agent_wallet, customer_wallet],),
            )
            cursor.fetchall()
        available = _balance(conn, agent_wallet, "AVAILABLE")
        if available < amount:
            raise InsufficientFunds(
                f"the agent wallet has {available} available, the top-up needs {amount}"
            )
        note = reason or "agent cash top-up"
        actor = actor or audit.Actor.agent(agent_id)
        _ledger_entry(
            conn, agent_wallet, None, "AGENT_CASH_DEBIT", "AVAILABLE", -amount, note, actor=actor
        )
        _ledger_entry(
            conn, customer_wallet, None, "AGENT_CASH_CREDIT", "AVAILABLE", amount, note, actor=actor
        )
        return get_wallet_balance(conn, customer_wallet)


def customer_for_wallet(conn: psycopg.Connection, wallet_id: UUID) -> UUID:
    """The customer a CUSTOMER wallet belongs to.

    A wallet is addressed by its id in the API and by its owner in the core, so
    this is the one translation between the two. Raises NotFoundError for a
    wallet that does not exist and ValidationError for an agent's or the
    platform's wallet, which no customer route may spend from.
    """
    row = _fetchone(conn, "SELECT owner_type, owner_id FROM wallets WHERE id = %s", (wallet_id,))
    if row is None:
        raise NotFoundError(f"no wallet {wallet_id}")
    if row["owner_type"] != "CUSTOMER":
        raise ValidationError(f"wallet {wallet_id} does not belong to a customer")
    return row["owner_id"]


def _customer_phone(conn: psycopg.Connection, customer_id: UUID) -> str:
    row = _fetchone(conn, "SELECT phone FROM customers WHERE id = %s", (customer_id,))
    if row is None:
        raise NotFoundError(f"no customer {customer_id}")
    return row["phone"]


def _biller_name(conn: psycopg.Connection, service_id: UUID) -> str:
    """The provider's name as the customer knows it, for a message about its bill.

    A message that says "the biller refused" leaves the customer asking which
    one, so the name comes from the service the payment was for.
    """
    row = _fetchone(
        conn,
        "SELECT b.name FROM biller_services s JOIN billers b ON b.id = s.biller_id "
        "WHERE s.id = %s",
        (service_id,),
    )
    return row["name"] if row is not None else "your biller"


def _customer_notices(conn: psycopg.Connection, payment: Payment) -> list[Message]:
    """Ask the Notifications module what this payment owes the customer.

    Which states speak, what they say, and how many channels carry them is the
    Notifications module's decision (src/notifications/templates.py): the money
    core only says which payment it is about, who to reach and which provider
    refused. A payment only reaches REFUNDED from FAILED, so the refusal message
    cannot be sent for a refund of a completed payment.

    A completion and a failure owe two messages, one per channel (FR-22), which
    is why the answer is a list: the money core notifies every message it is
    given and never has to know which states are said twice.

    Built inside the payment's transaction, because it needs the customer's
    phone and the biller's name, and sent outside it, because a provider must
    never hold a transaction open.
    """
    return notices_for(
        payment,
        to=_customer_phone(conn, payment.customer_id),
        biller=_biller_name(conn, payment.service_id),
    )


def pay_bill(
    conn: psycopg.Connection,
    cmd: NewPayment,
    biller: BillerInterface,
    *,
    notifier: Notifier | MessagePublisher | None = None,
    actor: audit.Actor | None = None,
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

    A payment that ends COMPLETED, UNKNOWN or REFUNDED also tells the customer,
    through ``notices_for``: the receipt, "being processed", or the refusal with
    the money back. A completion and a failure are told over SMS and push
    (FR-22), so that is two messages, and each one is handed to the publisher
    after the payment is committed and never inside its transaction. notify()
    only queues them: a message that cannot be sent must not be able to fail,
    roll back or delay a payment (section 2.7 case 5).

    Where it goes is the publisher's business. ``default_publisher()`` is the
    broker when ``PAYLINK_BROKER_URL`` is set (Compose always sets it) and the
    in-process notifier when it is not, so a test or a laptop run still works
    without RabbitMQ. A caller that passes ``notifier=`` keeps the old behaviour
    exactly, which is what the hard-case-5 tests rely on.
    """
    created = create_payment(conn, cmd)
    payment = created.payment
    if created.replayed:
        return payment  # the same request again: same payment, no second biller call

    try:
        hold_funds(conn, payment.id, actor=actor)
    except InsufficientFunds as error:
        return reject_payment(
            conn, payment.id, reason=str(error), error_code="INSUFFICIENT_FUNDS"
        )
    payment = mark_sent(conn, payment.id)

    # No transaction is open here: the biller call happens between two of them.
    try:
        result = biller.pay(
            PaymentRequest(
                reference=payment.reference,
                account=cmd.account,
                amount=payment.amount,
                currency=payment.currency,
            ),
            deadline_seconds=cmd.deadline_seconds,
        )
    except (BillerTimeout, BillerUnavailable) as error:
        # UNKNOWN keeps the hold and lets the re-query settle it.
        result = unknown_result(biller.code, payment, error)

    with conn.transaction():
        try:
            payment = apply_biller_outcome(conn, payment.id, result, actor=actor)
        except InvalidTransition:
            # A callback arrived while the biller call was in flight and already
            # decided this payment.
            payment = get_payment(conn, payment_id=payment.id)
        notices = _customer_notices(conn, payment)

    publisher = notifier or default_publisher()
    for notice in notices:
        publisher.notify(notice)
    return payment
