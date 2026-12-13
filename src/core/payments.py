"""The money core.

Every function takes an open psycopg connection and runs inside one
``with conn.transaction():`` block. Money moves and the state change that
explains it commit together or not at all.

Implemented here: ``create_payment`` (the payment reference and the row it
lives in), ``apply_biller_outcome`` and ``record_callback`` (the async biller
callback). The rest still raise NotImplementedError: their signatures and the
rules in their docstrings are what the API layer, the biller adapters and the
tests are being written against.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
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
from src.core.errors import (
    AccountBlocked,
    IdempotencyConflict,
    InsufficientFunds,
    InvalidTransition,
    NotFoundError,
    ReferenceExhausted,
    ValidationError,
)
from src.core.types import (
    CallbackResult,
    CreateResult,
    NewPayment,
    Payment,
    PaymentEvent,
    PaymentState,
    Refund,
    RefundStatus,
    WalletBalance,
)
from src.notifications import (
    Message,
    Notifier,
    default_notifier,
    payment_completed,
    payment_processing,
)

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
COMMISSION_RATE = Decimal("0.40")  # 40% of the fee, to the agent that sold it
REFERENCE_PREFIX = "PL"
REFERENCE_ATTEMPTS = 3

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


def _refunded_total(conn: psycopg.Connection, payment_id: UUID) -> Decimal:
    row = _fetchone(
        conn,
        "SELECT coalesce(sum(amount), 0) AS total FROM refunds "
        "WHERE payment_id = %s AND status <> 'REJECTED'",
        (payment_id,),
    )
    return row["total"]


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
            if error.diag.constraint_name != "payments_reference_key":
                raise
            logger.warning("payment reference %s was already taken; generating another", reference)
    raise ReferenceExhausted(
        f"no free payment reference in {REFERENCE_ATTEMPTS} attempts"
    )


def _require_customer(conn: psycopg.Connection, customer_id: UUID) -> None:
    """The account exists and may pay: not blocked, and not blocked until later."""
    customer = _fetchone(
        conn, "SELECT blocked, blocked_until FROM customers WHERE id = %s", (customer_id,)
    )
    if customer is None:
        raise NotFoundError(f"no customer {customer_id}")
    blocked_until = customer["blocked_until"]
    if customer["blocked"] or (
        blocked_until is not None and blocked_until > datetime.now(timezone.utc)
    ):
        raise AccountBlocked("this customer account is blocked")


def _require_service(conn: psycopg.Connection, service_id: UUID, amount: Decimal) -> None:
    """The service exists, is on, and the amount is inside its range."""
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


def _fee_for(conn: psycopg.Connection, service_id: UUID, amount: Decimal) -> Decimal:
    """The service's fee for this amount. No rule means no fee."""
    rule = _fetchone(
        conn,
        """
        SELECT kind, params, promo_start, promo_end
          FROM fee_rules
         WHERE service_id = %s
         ORDER BY created_at DESC
         LIMIT 1
        """,
        (service_id,),
    )
    if rule is None:
        return Decimal("0.00")
    if _in_promo(rule, date.today()):
        return Decimal("0.00")

    kind, params = rule["kind"], rule["params"]
    if kind == "FIXED":
        fee = Decimal(str(params["fee"]))
    elif kind == "PERCENTAGE_MIN":
        fee = max(amount * Decimal(str(params["rate"])), Decimal(str(params["min"])))
    elif kind == "TIERED":
        fee = Decimal(str(_tier_fee(params["tiers"], amount)))
    else:  # the CHECK on fee_rules.kind should make this impossible
        raise ValidationError(f"unknown fee rule {kind}")
    return fee.quantize(CENT, rounding=ROUND_HALF_UP)


def _in_promo(rule: dict, today: date) -> bool:
    start, end = rule["promo_start"], rule["promo_end"]
    if start is None and end is None:
        return False
    if start is not None and today < start:
        return False
    if end is not None and today > end:
        return False
    return True


def _tier_fee(tiers: list[dict], amount: Decimal) -> Decimal:
    for tier in tiers:
        up_to = tier["up_to"]
        if up_to is None or amount <= Decimal(str(up_to)):
            return tier["fee"]
    return tiers[-1]["fee"]


def create_payment(conn: psycopg.Connection, cmd: NewPayment) -> CreateResult:
    """Read the service and its fee rule, compute the fee, insert the payment in
    INITIATED with its first event.

    Same key and same request_hash: return the stored payment with
    replayed=True and touch no money. Same key, different hash:
    IdempotencyConflict.

    Raises NotFoundError, ValidationError, AccountBlocked, LimitExceeded,
    IdempotencyConflict.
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

        _require_customer(conn, cmd.customer_id)
        _require_service(conn, cmd.service_id, cmd.amount)

        fee = _fee_for(conn, cmd.service_id, cmd.amount)
        payment_id = _insert_payment(conn, cmd, fee, cmd.amount + fee)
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


def _ledger_entry(
    conn: psycopg.Connection,
    wallet_id: UUID,
    payment_id: UUID,
    entry_type: str,
    bucket: str,
    amount: Decimal,
    reason: str,
) -> None:
    if amount == 0:  # the schema refuses a zero row, and a zero fee is real
        return
    conn.execute(
        """
        INSERT INTO ledger_entries (wallet_id, payment_id, entry_type, bucket, amount, reason)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (wallet_id, payment_id, entry_type, bucket, amount, reason),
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


def _complete(conn: psycopg.Connection, payment: Payment, result: PaymentResult) -> Payment:
    """ACCEPTED: the hold becomes the charge, the fee and the commission land."""
    payment = _write_biller_reference(conn, payment, result)
    customer_wallet = _wallet_id(conn, "CUSTOMER", payment.customer_id)
    platform_wallet = _wallet_id(conn, "PLATFORM")
    _ledger_entry(
        conn, customer_wallet, payment.id, "CHARGE", "HELD", -payment.total, "payment completed"
    )
    _ledger_entry(conn, platform_wallet, payment.id, "FEE_INCOME", "AVAILABLE", payment.fee, "fee income")
    if payment.agent_id is not None:
        commission = (payment.fee * COMMISSION_RATE).quantize(CENT, rounding=ROUND_HALF_UP)
        _ledger_entry(
            conn,
            _wallet_id(conn, "AGENT", payment.agent_id),
            payment.id,
            "COMMISSION",
            "AVAILABLE",
            commission,
            "agent commission",
        )
    return _transition(conn, payment, PaymentState.COMPLETED, "the biller accepted the payment")


def _release_held_funds(conn: psycopg.Connection, payment: Payment, reason: str) -> None:
    """HELD -total, AVAILABLE +total: the only automatic release."""
    wallet = _wallet_id(conn, "CUSTOMER", payment.customer_id)
    _ledger_entry(conn, wallet, payment.id, "HOLD_RELEASE", "HELD", -payment.total, reason)
    _ledger_entry(conn, wallet, payment.id, "HOLD_RELEASE", "AVAILABLE", payment.total, reason)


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
    payment = _lock_payment(conn, payment_id)

    if result.outcome is BillerOutcome.ACCEPTED:
        _require_state(payment, CALLBACK_STATES, result.outcome)
        return _complete(conn, payment, result)

    if result.outcome is BillerOutcome.PENDING:
        _require_state(payment, CALLBACK_STATES, result.outcome)
        return _write_biller_reference(conn, payment, result)

    if result.outcome is BillerOutcome.REJECTED:
        _require_state(payment, CALLBACK_STATES, result.outcome)
        reason = result.error_message or "the biller rejected the payment"
        _release_held_funds(conn, payment, reason)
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


def record_callback(conn: psycopg.Connection, event: CallbackEvent) -> CallbackResult:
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
        elif payment is None:
            unknown = True
            result = _stored_not_applied(conn, callback_id, None, "unknown_reference")
        elif event.amount != payment.amount:
            result = _stored_not_applied(conn, callback_id, payment, "amount_mismatch")
        else:
            try:
                # A savepoint, so a refused transition keeps the callback row.
                with conn.transaction():
                    applied = apply_biller_outcome(conn, payment.id, _payment_result(event))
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


def hold_funds(conn: psycopg.Connection, payment_id: UUID) -> Payment:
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
        _ledger_entry(conn, wallet, payment.id, "HOLD", "AVAILABLE", -payment.total, "hold")
        _ledger_entry(conn, wallet, payment.id, "HOLD", "HELD", payment.total, "hold")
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
) -> Payment:
    """HELD -total, AVAILABLE +total, then SENT_TO_BILLER or UNKNOWN -> FAILED ->
    REFUNDED in one transaction.

    Raises InvalidTransition, NotFoundError.
    """
    with conn.transaction():
        payment = _lock_payment(conn, payment_id)
        _require_state(payment, CALLBACK_STATES, BillerOutcome.REJECTED)
        _release_held_funds(conn, payment, reason)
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
            _ledger_entry(conn, wallet, payment.id, "REFUND", "AVAILABLE", requested, reason)
        return _refund_from_row(row)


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


def _customer_phone(conn: psycopg.Connection, customer_id: UUID) -> str:
    row = _fetchone(conn, "SELECT phone FROM customers WHERE id = %s", (customer_id,))
    if row is None:
        raise NotFoundError(f"no customer {customer_id}")
    return row["phone"]


def _customer_notice(conn: psycopg.Connection, payment: Payment) -> Message | None:
    """What this payment needs the customer to hear, or nothing.

    Two states are worth a message: COMPLETED gets the receipt (section 2.2 step
    8) and UNKNOWN is told it is being processed (section 2.7 case 2). Anything
    else, including a rejection, is silent for now.

    Built inside the payment's transaction, because it needs the customer's
    phone, and sent outside it, because a provider must never hold a transaction
    open.
    """
    if payment.state is PaymentState.COMPLETED:
        return payment_completed(payment, to=_customer_phone(conn, payment.customer_id))
    if payment.state is PaymentState.UNKNOWN:
        return payment_processing(payment, to=_customer_phone(conn, payment.customer_id))
    return None


def pay_bill(
    conn: psycopg.Connection,
    cmd: NewPayment,
    biller: BillerInterface,
    *,
    notifier: Notifier | None = None,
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

    A payment that ends COMPLETED or UNKNOWN also tells the customer: the receipt
    for a completed payment (section 2.2 step 8), and "being processed" for one
    whose outcome is not known yet (section 2.7 case 2). That message is handed to
    the notifier after the payment is committed and never inside its transaction,
    and notify() only queues it: a message that cannot be sent must not be able to
    fail, roll back or delay a payment (section 2.7 case 5).
    """
    created = create_payment(conn, cmd)
    payment = created.payment
    if created.replayed:
        return payment  # the same request again: same payment, no second biller call

    try:
        hold_funds(conn, payment.id)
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
            payment = apply_biller_outcome(conn, payment.id, result)
        except InvalidTransition:
            # A callback arrived while the biller call was in flight and already
            # decided this payment.
            payment = get_payment(conn, payment_id=payment.id)
        notice = _customer_notice(conn, payment)

    if notice is not None:
        (notifier or default_notifier()).notify(notice)
    return payment
