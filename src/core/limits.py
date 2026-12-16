"""FR-18: the two limits a payment is checked against, and where they come from.

A single payment may not be more than the level's single-payment limit, and a
customer may not pay more than the level's daily limit in one day. Both are read
from ``payment_limits`` (db/migrations/0005_payment_limits.sql) so an admin can
change them without a deploy (US-24), and both are checked in
``payments.create_payment`` before anything is inserted or sent anywhere: a
refused payment never reaches a biller.

Three decisions this module makes, all of them from docs/requirements.md and
none of them invented here:

* The single-payment limit is checked against the bill amount, and the daily
  limit against the total with the fee (ambiguity 1). The customer pays the
  total, so the total is what a day's spending is.
* A rejected payment does not count toward the daily limit (ambiguity 2). Nor
  does a refunded one: the money went back, so the customer did not spend it.
  A payment that is still INITIATED does count, because otherwise a client could
  open ten payments under the limit and hold every one of them; a payment the
  customer abandons stops counting when it is rejected.
* A day is a day in Africa/Cairo, the timezone the business and its customers
  keep. A day boundary in UTC would let a customer pay twice into one Cairo day.

Money stays an exact Decimal: every number here comes from a numeric column or
from the caller's own Decimal, and nothing is ever converted to a float.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import psycopg

from src.core import audit
from src.core.errors import LimitExceeded, NotFoundError, ValidationError

logger = logging.getLogger(__name__)

# The numbers docs/requirements.md section 3 sets, kept as the fallback for a
# database where the row for a level has been deleted. The migration seeds the
# same two rows; this is not a second source of truth, it is what stops a
# deleted configuration row from turning into "no limits at all".
DEFAULT_SINGLE_PAYMENT_LIMIT = Decimal("10000.00")
DEFAULT_DAILY_LIMITS = {
    "BASIC": Decimal("5000.00"),
    "VERIFIED": Decimal("30000.00"),
}

# The day the daily limit is measured in.
LIMIT_TIMEZONE = "Africa/Cairo"

# The states whose total counts toward today's spending: everything that has not
# been refused and has not been given back. See the module docstring for why a
# payment that is only INITIATED is in this list.
COUNTED_STATES = ("INITIATED", "FUNDS_HELD", "SENT_TO_BILLER", "COMPLETED", "UNKNOWN")

# A session-independent advisory lock, so two payments for one customer cannot
# both read the same "spent today" and both pass. hashtextextended turns the
# customer's uuid into the bigint pg_advisory_xact_lock takes.
CUSTOMER_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"

SPENT_TODAY_SQL = """
    SELECT coalesce(sum(total), 0) AS spent
      FROM payments
     WHERE customer_id = %s
       AND state = ANY(%s)
       AND (created_at AT TIME ZONE %s)::date = %s
"""


@dataclass(frozen=True)
class Limits:
    """One level's two limits, as the table holds them."""

    level: str
    single_payment: Decimal
    daily: Decimal


def today(now: datetime | None = None) -> date:
    """The business day a payment falls in: a day in Africa/Cairo.

    Exists so a test can name the day it is checking instead of guessing, and so
    the timezone is written down once.
    """
    from zoneinfo import ZoneInfo

    moment = now or datetime.now(ZoneInfo(LIMIT_TIMEZONE))
    return moment.astimezone(ZoneInfo(LIMIT_TIMEZONE)).date()


def limits_for(conn: psycopg.Connection, level: str) -> Limits:
    """This level's limits, from the table, with the brief's numbers as a fallback.

    A missing row is logged: it means the configuration was deleted, and the
    customer is still checked against the number the brief sets rather than
    against nothing.
    """
    row = conn.execute(
        "SELECT single_payment_limit, daily_limit FROM payment_limits WHERE level = %s",
        (level,),
    ).fetchone()
    if row is None:
        logger.warning("no payment_limits row for level %s; using the documented defaults", level)
        if level not in DEFAULT_DAILY_LIMITS:
            raise NotFoundError(f"no limits for verification level {level!r}")
        return Limits(
            level=level,
            single_payment=DEFAULT_SINGLE_PAYMENT_LIMIT,
            daily=DEFAULT_DAILY_LIMITS[level],
        )
    return Limits(level=level, single_payment=row[0], daily=row[1])


def level_of(conn: psycopg.Connection, customer_id: UUID) -> str:
    row = conn.execute("SELECT level FROM customers WHERE id = %s", (customer_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"no customer {customer_id}")
    return row[0]


def spent_today(
    conn: psycopg.Connection, customer_id: UUID, *, day: date | None = None
) -> Decimal:
    """What this customer has paid, or committed to pay, on one business day."""
    row = conn.execute(
        SPENT_TODAY_SQL,
        (customer_id, list(COUNTED_STATES), LIMIT_TIMEZONE, day or today()),
    ).fetchone()
    return row[0]


def enforce(
    conn: psycopg.Connection,
    *,
    customer_id: UUID,
    amount: Decimal,
    total: Decimal,
    day: date | None = None,
) -> Limits:
    """Refuse a payment over either limit, before anything is written.

    Raises LimitExceeded with a reason a customer can act on: which limit, what
    the limit is, and what this payment would make it. Must be called inside the
    caller's transaction: the advisory lock that keeps two payments from passing
    the daily check at the same time is released at the end of that transaction.
    """
    limits = limits_for(conn, level_of(conn, customer_id))
    if amount > limits.single_payment:
        raise LimitExceeded(
            f"this payment is {amount} EGP and a {limits.level} account can pay at most "
            f"{limits.single_payment} EGP in one payment"
        )

    # One customer, one payment at a time through this check: without the lock
    # two requests for the same customer both read the same "spent today" and
    # both fit under the limit.
    conn.execute(CUSTOMER_LOCK_SQL, (str(customer_id),))
    spent = spent_today(conn, customer_id, day=day)
    if spent + total > limits.daily:
        raise LimitExceeded(
            f"this payment would make {spent + total} EGP paid today and a "
            f"{limits.level} account can pay {limits.daily} EGP a day; "
            f"{spent} has already been paid today"
        )
    return limits


def set_limits(
    conn: psycopg.Connection,
    level: str,
    *,
    single_payment: Decimal,
    daily: Decimal,
    actor: audit.Actor,
    reason: str | None = None,
) -> Limits:
    """Change one level's limits, and record the change (US-24, FR-25).

    Raises ValidationError for a limit that is not positive, NotFoundError for a
    level that does not exist. The audit row carries the limits before and after,
    because "who changed the daily limit and from what" is exactly what an
    auditor asks.
    """
    if single_payment <= 0 or daily <= 0:
        raise ValidationError("a limit must be positive")
    with conn.transaction():
        before = conn.execute(
            "SELECT single_payment_limit, daily_limit FROM payment_limits WHERE level = %s",
            (level,),
        ).fetchone()
        if before is None:
            raise NotFoundError(f"no limits for verification level {level!r}")
        after = conn.execute(
            "UPDATE payment_limits "
            "SET single_payment_limit = %s, daily_limit = %s, updated_at = now(), "
            "    updated_by = %s "
            "WHERE level = %s "
            "RETURNING single_payment_limit, daily_limit",
            (single_payment, daily, actor.id, level),
        ).fetchone()
        audit.record(
            conn,
            actor=actor,
            action="PAYMENT_LIMITS_UPDATED",
            entity_type="PAYMENT_LIMIT",
            entity_id=level,
            before={"single_payment_limit": audit.money(before[0]), "daily_limit": audit.money(before[1])},
            after={"single_payment_limit": audit.money(after[0]), "daily_limit": audit.money(after[1])},
            reason=reason,
        )
    return Limits(level=level, single_payment=after[0], daily=after[1])
