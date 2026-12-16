"""The fraud checks a payment runs, as a chain of rules (FR-18, FR-19, FR-21).

The brief's section 3.1 asks for "Fraud Checks (extra): daily limit, velocity and
blocked-account checks as a chain of rules", and section 2.6 fixes the numbers.
Before this module the daily and single-payment limits were two `if` statements
inside ``payments.create_payment``, the velocity rule did not exist at all
(nothing ever wrote ``customers.blocked_until``) and a block could only be set
with psql.

What the chain looks like, in the order a payment meets it:

    BlockedAccountRule            the account is not blocked, and no block is running
      -> VelocityRule             more than 5 payments in 60 s blocks it for 10 min
        -> SinglePaymentLimitRule the level's ceiling for one payment
          -> DailyLimitRule       the level's ceiling for one Cairo day

Each rule is a class with one ``check`` method, holds the next rule and passes
the payment along only when it passes: Chain of Responsibility, with the order
built in ``build_chain`` and nowhere else. A rule refuses by raising a
``CoreError``, which unwinds the chain: the payment stops at the first rule that
refuses it, and no rule after that one runs.

Two decisions worth reading before the code:

* Every rule reads the database itself and the chain is built per payment, so
  there is no shared state between requests and no cached limit that a
  configuration change can leave stale (US-24).
* Velocity counts every payment row in the window whatever became of it, because
  docs/requirements.md ambiguity 2 decides that every attempt counts toward
  velocity. A payment this chain refuses leaves no row behind, so a refusal
  cannot feed the next count.

The clock is the database's in every rule: the window is ``now() - 60 s``, the
block is ``now() + 10 min`` and "still blocked" is ``blocked_until > now()``. One
clock, and a test can move it with an UPDATE instead of sleeping.
"""

from __future__ import annotations

import abc
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from src.core import accounts, audit, limits
from src.core.errors import (
    AccountBlocked,
    LimitExceeded,
    NotFoundError,
    VelocityExceeded,
)

logger = logging.getLogger(__name__)

# Section 2.6 of the brief: "more than 5 payments in 60 s blocks the account for
# 10 min". Five payments pass; the sixth is refused and starts the block.
VELOCITY_WINDOW_SECONDS = 60
VELOCITY_MAX_PAYMENTS = 5
VELOCITY_BLOCK_MINUTES = 10

# Every payment row this account has made inside the window, in any state: see
# ambiguity 2 in the module docstring.
RECENT_PAYMENTS_SQL = """
    SELECT count(*)
      FROM payments
     WHERE customer_id = %s
       AND created_at > now() - make_interval(secs => %s)
"""

# Is this account blocked right now? `blocked` is support's switch, which stays
# on until support unblocks it; `blocked_until` is the velocity rule's, which
# expires by itself. One query answers both.
BLOCK_STATE_SQL = """
    SELECT blocked,
           blocked_until IS NOT NULL AND blocked_until > now() AS running_block,
           blocked_until
      FROM customers
     WHERE id = %s
"""


@dataclass(frozen=True)
class PaymentCheck:
    """One payment as the rules see it: the account, and what it would cost.

    ``amount`` is the bill and ``total`` is the bill with the fee, because the
    single-payment limit is checked against the bill and the daily limit against
    the total (docs/requirements.md ambiguity 1). Both are exact Decimals and
    neither is ever a float.
    """

    conn: psycopg.Connection
    customer_id: UUID
    amount: Decimal
    total: Decimal
    day: date | None = None
    """The business day the daily limit is measured in; today in Cairo by default."""


class FraudRule(abc.ABC):
    """One check, and a pointer to the next one.

    ``handle`` is the chain: run this rule's check, then hand the payment to the
    next rule. ``check`` is the only method a subclass writes, and it refuses by
    raising, so a rule that passes says nothing and returns.
    """

    code: str
    """The reason code a refusal carries, for the wording and for the log."""

    def __init__(self) -> None:
        self._next: FraudRule | None = None

    def set_next(self, rule: FraudRule) -> FraudRule:
        """Link the next rule and return it, so a chain reads as a sentence."""
        self._next = rule
        return rule

    @property
    def next_rule(self) -> FraudRule | None:
        """The rule this one hands a payment to, or None at the end of the chain."""
        return self._next

    def handle(self, check: PaymentCheck) -> None:
        """Check this rule, then pass the payment to the next one."""
        self.check(check)
        if self._next is not None:
            self._next.handle(check)

    @abc.abstractmethod
    def check(self, check: PaymentCheck) -> None:
        """Refuse the payment by raising, or return and let the chain go on."""


# --- rule one: the account ---------------------------------------------------


def refuse_blocked_account(conn: psycopg.Connection, customer_id: UUID) -> None:
    """Refuse an account that is blocked, or whose timed block is still running.

    Public and on its own because ``create_payment`` runs it before it prices the
    service: an account that cannot pay is told it is blocked, not told its amount
    is wrong. The rule below calls the same function, so "can this account pay at
    all" has one implementation.
    """
    row = conn.execute(BLOCK_STATE_SQL, (customer_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"no customer {customer_id}")
    blocked, running_block, blocked_until = row
    if blocked:
        raise AccountBlocked("this customer account is blocked")
    if running_block:
        raise AccountBlocked(_blocked_until_message(blocked_until))


def _blocked_until_message(blocked_until) -> str:
    """Why the account cannot pay and when that ends.

    The message starts with the words the API contract already used ("this
    customer account is blocked"), so a client that matched on them still does;
    the time it lifts is added because a customer blocked for ten minutes wants
    to know whether that means in a moment or tomorrow.
    """
    lifts = blocked_until.astimezone(ZoneInfo(limits.LIMIT_TIMEZONE))
    return (
        "this customer account is blocked until "
        f"{lifts:%Y-%m-%d %H:%M} ({limits.LIMIT_TIMEZONE})"
    )


class BlockedAccountRule(FraudRule):
    """Rule one: the account exists and is not blocked (FR-21, US-23)."""

    code = "ACCOUNT_BLOCKED"

    def check(self, check: PaymentCheck) -> None:
        refuse_blocked_account(check.conn, check.customer_id)


# --- rule two: velocity ------------------------------------------------------


class VelocityRule(FraudRule):
    """Rule two: too many payments in a minute blocks the account (FR-19, US-21).

    Five payments inside the window pass. The sixth is refused and blocks the
    account for ten minutes, so a burst stops there instead of running on to the
    daily limit. The block expires by itself: nothing sweeps the table, and the
    next payment after the ten minutes is allowed because ``blocked_until`` is
    then in the past.
    """

    code = "VELOCITY"

    def check(self, check: PaymentCheck) -> None:
        recent = check.conn.execute(
            RECENT_PAYMENTS_SQL, (check.customer_id, VELOCITY_WINDOW_SECONDS)
        ).fetchone()[0]
        if recent < VELOCITY_MAX_PAYMENTS:
            return

        # The block is not written here. This runs inside the refused payment's
        # transaction, which rolls back, and a block that a rollback erases is not
        # a block: the refusal carries what the rule decided on and the caller
        # applies it after the rollback (apply_block below).
        lifts = check.conn.execute(
            "SELECT now() + make_interval(secs => %s)",
            (VELOCITY_BLOCK_MINUTES * 60,),
        ).fetchone()[0]
        logger.warning(
            "customer %s tripped the velocity rule after %d payments in %d seconds",
            check.customer_id,
            recent,
            VELOCITY_WINDOW_SECONDS,
        )
        raise VelocityExceeded(
            f"this is payment number {recent + 1} from this account in "
            f"{VELOCITY_WINDOW_SECONDS} seconds, and more than "
            f"{VELOCITY_MAX_PAYMENTS} blocks the account for "
            f"{VELOCITY_BLOCK_MINUTES} minutes; it can pay again after "
            f"{lifts.astimezone(ZoneInfo(limits.LIMIT_TIMEZONE)):%H:%M} "
            f"({limits.LIMIT_TIMEZONE})",
            customer_id=check.customer_id,
            block_seconds=VELOCITY_BLOCK_MINUTES * 60,
            reason=(
                f"velocity rule: {recent} payments in {VELOCITY_WINDOW_SECONDS} "
                f"seconds, so the account is blocked for {VELOCITY_BLOCK_MINUTES} "
                "minutes"
            ),
        )


def apply_block(conn: psycopg.Connection, refusal: VelocityExceeded) -> None:
    """Write the block a velocity refusal decided on, in its own transaction.

    Called by ``payments.create_payment`` once the refused payment's transaction
    has rolled back. The audit row says the rule did it and not a person (FR-25),
    and it is written here rather than by the rule because only now is there a
    transaction that commits.

    The commit at the end is the point of the function, not tidiness. The refusal
    is on its way to a caller that will roll this connection back - the API layer
    commits a request only when the route returns, and a refused payment's route
    raises (src/api/deps.py) - so a block left pending would be erased and the
    account would pay again a second later. The block is not part of the refused
    payment and does not belong in its transaction. Nothing else is pending here:
    the payment's own work was rolled back before this runs.
    """
    if refusal.customer_id is None or refusal.block_seconds <= 0:  # pragma: no cover
        return
    accounts.block_account(
        conn,
        refusal.customer_id,
        for_seconds=refusal.block_seconds,
        reason=refusal.reason,
        actor=audit.Actor.system("velocity-rule"),
    )
    if not conn.autocommit:
        conn.commit()


# --- rule three: the single-payment limit ------------------------------------


class SinglePaymentLimitRule(FraudRule):
    """Rule three: the most one payment may be, for this level (FR-18, US-20).

    Checked against the bill and not the total, which is ambiguity 1 in
    docs/requirements.md: the ceiling is on the payment, and the fee is what the
    daily limit counts.
    """

    code = "SINGLE_PAYMENT_LIMIT"

    def check(self, check: PaymentCheck) -> None:
        limits_of_level = limits.limits_for(
            check.conn, limits.level_of(check.conn, check.customer_id)
        )
        if check.amount > limits_of_level.single_payment:
            raise LimitExceeded(
                f"this payment is {check.amount} EGP and a "
                f"{limits_of_level.level} account can pay at most "
                f"{limits_of_level.single_payment} EGP in one payment"
            )


# --- rule four: the daily limit ----------------------------------------------


class DailyLimitRule(FraudRule):
    """Rule four: the most a customer may pay in one business day (FR-18, US-20).

    The advisory lock is taken before today's spending is read, so two payments
    for one customer cannot both fit under the limit by reading the same "spent
    today". It is released at the end of the caller's transaction.
    """

    code = "DAILY_LIMIT"

    def check(self, check: PaymentCheck) -> None:
        limits_of_level = limits.limits_for(
            check.conn, limits.level_of(check.conn, check.customer_id)
        )
        check.conn.execute(limits.CUSTOMER_LOCK_SQL, (str(check.customer_id),))
        spent = limits.spent_today(check.conn, check.customer_id, day=check.day)
        if spent + check.total > limits_of_level.daily:
            raise LimitExceeded(
                f"this payment would make {spent + check.total} EGP paid today "
                f"and a {limits_of_level.level} account can pay "
                f"{limits_of_level.daily} EGP a day; {spent} has already been "
                "paid today"
            )


# --- the chain ---------------------------------------------------------------


def build_chain() -> FraudRule:
    """The four rules, composed in the order the brief lists them.

    The only place the order is written down. A new check is a class and one
    ``set_next`` here; tests/test_fraud_chain.py reads the chain back and fails if
    the order changes by accident.
    """
    # set_next returns the rule it was given, so the expression builds the links
    # and the head is kept separately: a chain that starts at the last rule would
    # run one check and report the rest of the chain as never reached.
    head = BlockedAccountRule()
    head.set_next(VelocityRule()).set_next(SinglePaymentLimitRule()).set_next(
        DailyLimitRule()
    )
    return head


def rules(chain: FraudRule | None = None) -> list[FraudRule]:
    """The chain as a list, head first: for a reviewer, a log line or a test."""
    found: list[FraudRule] = []
    rule: FraudRule | None = chain if chain is not None else build_chain()
    while rule is not None:
        found.append(rule)
        rule = rule.next_rule
    return found


def enforce(
    conn: psycopg.Connection,
    *,
    customer_id: UUID,
    amount: Decimal,
    total: Decimal,
    day: date | None = None,
) -> None:
    """Run every rule against this payment, in order, before anything is written.

    Called from ``payments.create_payment`` once the fee is known and before the
    payment row is inserted, so a payment this refuses leaves nothing behind and
    no biller ever sees it. Must run inside the caller's transaction: the daily
    rule's advisory lock and the velocity block both belong to it.
    """
    build_chain().handle(
        PaymentCheck(
            conn=conn,
            customer_id=customer_id,
            amount=amount,
            total=total,
            day=day,
        )
    )
