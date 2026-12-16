"""The re-query path: check_status at 1, 5 and 15 minutes.

pay_bill and the callback both leave payments whose answer is not final:
SENT_TO_BILLER while the biller is still working, UNKNOWN when no answer came.
This module asks the biller again on the schedule in
``payments.RECHECK_MINUTES`` and applies whatever comes back through the same
``apply_biller_outcome`` the callback uses, so a re-query and a callback can
never disagree about what a status means.

The clock lives on the payment row: ``next_check_at`` says when to ask next and
``check_attempts`` says how many re-queries have happened. After the last rung
``next_check_at`` is cleared: the settlement file is the only thing left that can
settle that payment.

Run one pass with ``python -m scripts.poll``.

The connection must be in autocommit mode. Each payment gets one transaction of
its own, opened with ``conn.transaction()``, and the biller is called between
two of them; on a connection that opens a transaction implicitly, that block
would only be a savepoint and the pass would never commit.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from src.billers.interface import (
    DEFAULT_DEADLINE_SECONDS,
    BillerInterface,
    BillerTimeout,
    BillerUnavailable,
)
from src.billers.models import PaymentResult
from src.core import payments
from src.core.errors import InvalidTransition, NotFoundError
from src.core.types import Payment, PaymentState

WATCHED_STATES = (PaymentState.SENT_TO_BILLER, PaymentState.UNKNOWN)
# The two states the customer has to hear about: the receipt for one that went
# through, "being processed" for one whose answer is still not known.
NOTIFIABLE_STATES = (PaymentState.COMPLETED, PaymentState.UNKNOWN)
SETTLED_STATES = (
    PaymentState.COMPLETED,
    PaymentState.FAILED,
    PaymentState.REFUNDED,
    PaymentState.REJECTED,
)


@dataclass(frozen=True)
class PollSummary:
    """What one pass did, in the words an operator needs."""

    checked: int = 0
    completed: int = 0
    failed: int = 0
    still_waiting: int = 0
    gave_up: int = 0

    def report(self) -> str:
        return (
            f"checked {self.checked}: completed {self.completed}, failed {self.failed}, "
            f"still waiting {self.still_waiting}, gave up {self.gave_up}"
        )


def due_payments(
    conn: psycopg.Connection, *, limit: int = 100, now: datetime | None = None
) -> list[Payment]:
    """The payments whose next re-query is due now, the oldest first."""
    moment = now or datetime.now(timezone.utc)
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            f"""
            SELECT {payments.PAYMENT_COLUMNS}
              FROM payments
             WHERE state = ANY(%s)
               AND next_check_at IS NOT NULL
               AND next_check_at <= %s
             ORDER BY next_check_at
             LIMIT %s
            """,
            ([state.value for state in WATCHED_STATES], moment, limit),
        )
        rows = cursor.fetchall()
    return [payments.payment_from_row(row) for row in rows]


def biller_code(conn: psycopg.Connection, payment: Payment) -> str:
    """Which biller a payment went to, through its service."""
    row = conn.execute(
        "SELECT b.code FROM biller_services s JOIN billers b ON b.id = s.biller_id "
        "WHERE s.id = %s",
        (payment.service_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"payment {payment.id} has no service with a biller")
    return row[0]


def poll_payment(
    conn: psycopg.Connection,
    payment_id,
    biller: BillerInterface,
    *,
    now: datetime | None = None,
) -> Payment:
    """One re-query: ask the biller again, apply the answer, move the clock.

    The biller call happens with no transaction open. A payment that is already
    settled is returned untouched, and one that something else settles while the
    question is in flight keeps that answer instead of this one.
    """
    payment = payments.get_payment(conn, payment_id=payment_id)
    if payment.state not in WATCHED_STATES:
        return payment
    moment = now or datetime.now(timezone.utc)

    try:
        result = biller.check_status(
            payment.reference, deadline_seconds=DEFAULT_DEADLINE_SECONDS
        )
    except (BillerTimeout, BillerUnavailable) as error:
        result = payments.unknown_result(biller.code, payment, error)

    return _apply_answer(conn, payment, result, moment)


def _apply_answer(
    conn: psycopg.Connection, payment: Payment, result: PaymentResult, moment: datetime
) -> Payment:
    """Apply one answer in its own transaction, and move the clock with it."""
    with conn.transaction():
        try:
            updated = payments.apply_biller_outcome(conn, payment.id, result)
        except InvalidTransition:
            # A callback or another worker settled it while we were asking.
            payments.schedule_recheck(conn, payment.id, payment.check_attempts, settled=True)
            return payments.get_payment(conn, payment_id=payment.id)
        payments.schedule_recheck(
            conn,
            updated.id,
            payment.check_attempts + 1,
            now=moment,
            settled=updated.state in SETTLED_STATES,
        )
        return payments.get_payment(conn, payment_id=updated.id)


def poll_due(
    conn: psycopg.Connection,
    billers: Mapping[str, BillerInterface],
    *,
    limit: int = 100,
    now: datetime | None = None,
    on_settled: Callable[[psycopg.Connection, Payment], None] | None = None,
) -> PollSummary:
    """One pass over every payment that is due, each with its own biller.

    ``on_settled`` is called for each payment this pass moved to COMPLETED or
    UNKNOWN, with the same connection, after its transaction is closed. The
    reconciliation worker uses it to publish the customer's message through the
    broker: a payment a re-query settled used to settle silently, which is the
    one case the customer most needs to hear about. A payment whose state did not
    change is not announced, so a pass over a payment that is still waiting says
    nothing.
    """
    if not conn.autocommit:
        raise ValueError(
            "poll_due needs an autocommit connection: one transaction per payment, "
            "or the pass never commits"
        )
    checked = completed = failed = still_waiting = gave_up = 0
    for payment in due_payments(conn, limit=limit, now=now):
        biller = billers[biller_code(conn, payment)]
        updated = poll_payment(conn, payment.id, biller, now=now)
        if (
            on_settled is not None
            and updated.state is not payment.state
            and updated.state in NOTIFIABLE_STATES
        ):
            on_settled(conn, updated)
        checked += 1
        if updated.state is PaymentState.COMPLETED:
            completed += 1
        elif updated.state in (
            PaymentState.FAILED,
            PaymentState.REFUNDED,
            PaymentState.REJECTED,
        ):
            failed += 1
        elif updated.next_check_at is None:
            gave_up += 1
        else:
            still_waiting += 1
    return PollSummary(
        checked=checked,
        completed=completed,
        failed=failed,
        still_waiting=still_waiting,
        gave_up=gave_up,
    )
