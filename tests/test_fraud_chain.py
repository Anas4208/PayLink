"""FR-19 and FR-21: the fraud chain, rule by rule, against a real database.

The brief's section 3.1 asks for the account checks as a chain of rules, and
section 2.6 fixes the numbers: more than 5 payments in 60 seconds blocks the
account for 10 minutes. Until this module existed nothing ever wrote
``customers.blocked_until``, so US-21 ("a sixth payment, then the account is
blocked for 10 minutes") could not happen at all.

What these tests hold down, in the order the brief puts the rules:

* the chain is four rules in one fixed order, each its own class, and it stops at
  the first rule that refuses;
* the fifth payment inside the minute passes, the sixth is refused and blocks the
  account, and the block lifts by itself once the ten minutes have passed;
* a blocked account cannot pay, and the refusal says so;
* the two limits still refuse exactly what they refused before (the existing
  tests in tests/test_payment_limits.py are the contract for those messages);
* a refused payment leaves no row, no hold and no biller call behind.

Time is moved with an UPDATE rather than by sleeping: the rules read the
database's own clock (``now()``), so "ten minutes later" is a statement about the
rows, not about the test runner's patience.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from conftest import create_test_payment, fund_wallet, ledger_balance

from src.core import accounts, audit, fraud
from src.core.errors import (
    AccountBlocked,
    LimitExceeded,
    NotFoundError,
    VelocityExceeded,
)
from src.core.payments import create_payment, pay_bill
from src.core.types import NewPayment

# The numbers from section 2.6, repeated here so a change to them fails a test
# instead of quietly redefining what the tests are checking.
WINDOW = 60
LIMIT = 5
BLOCK_MINUTES = 10


def create(conn, seeded, amount: str = "250.00", *, key: str | None = None):
    """One create request for the seeded TopUpNet service (1.5%, 1.00 minimum)."""
    return create_payment(
        conn,
        NewPayment(
            customer_id=seeded.customer_id,
            service_id=seeded.service_id,
            amount=Decimal(amount),
            account="01001234567",
            idempotency_key=key or f"key-{uuid4()}",
            request_hash="hash",
        ),
    )


def rows(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def block_state(conn, customer_id):
    return conn.execute(
        "SELECT blocked, blocked_until, "
        "blocked_until IS NOT NULL AND blocked_until > now() AS running "
        "FROM customers WHERE id = %s",
        (customer_id,),
    ).fetchone()


def pay_something(conn, seeded):
    """Five payments inside the window: the most that still passes."""
    for _ in range(LIMIT):
        create(conn, seeded)


# --- the shape of the chain --------------------------------------------------


def test_the_chain_is_four_rules_in_the_order_the_brief_lists_them():
    """Blocked account, velocity, single payment, daily: one order, in one place."""
    assert [rule.code for rule in fraud.rules()] == [
        "ACCOUNT_BLOCKED",
        "VELOCITY",
        "SINGLE_PAYMENT_LIMIT",
        "DAILY_LIMIT",
    ]
    assert [type(rule).__name__ for rule in fraud.rules()] == [
        "BlockedAccountRule",
        "VelocityRule",
        "SinglePaymentLimitRule",
        "DailyLimitRule",
    ]


def test_every_rule_is_its_own_class_with_one_check_method():
    """A reviewer should see the pattern, not take it on trust."""
    chain = fraud.rules()
    assert len({type(rule) for rule in chain}) == len(chain) == 4
    for rule in chain:
        assert isinstance(rule, fraud.FraudRule)
        assert callable(rule.check)
        # The rule it hands a payment to is the next one in the chain.
        assert rule.next_rule is not None or rule is chain[-1]


def test_the_last_rule_hands_the_payment_nowhere():
    assert fraud.rules()[-1].next_rule is None


def test_a_rule_that_passes_calls_the_next_rule(conn, seeded):
    """The chain moves along: a spy as the last rule sees a payment that passed."""
    seen: list[fraud.PaymentCheck] = []

    class Spy(fraud.FraudRule):
        code = "SPY"

        def __init__(self) -> None:
            super().__init__()

        def check(self, check):
            seen.append(check)

    head = fraud.BlockedAccountRule()
    head.set_next(fraud.SinglePaymentLimitRule()).set_next(Spy())

    head.handle(
        fraud.PaymentCheck(
            conn=conn,
            customer_id=seeded.customer_id,
            amount=Decimal("10.00"),
            total=Decimal("10.15"),
        )
    )

    assert len(seen) == 1


def test_the_chain_stops_at_the_first_rule_that_refuses(conn, seeded):
    """A blocked account over the single-payment limit is refused as blocked.

    Both rules would refuse it; the order decides which reason the customer sees,
    and "your account is blocked" is the one they can act on.
    """
    accounts.block_account(conn, seeded.customer_id, reason="fraud review")

    with pytest.raises(AccountBlocked):
        fraud.enforce(
            conn,
            customer_id=seeded.customer_id,
            amount=Decimal("20000.00"),
            total=Decimal("20300.00"),
        )


# --- rule one: a blocked account cannot pay ----------------------------------


def test_a_blocked_account_is_refused_before_anything_is_written(conn, seeded):
    accounts.block_account(conn, seeded.customer_id, reason="fraud review")

    with pytest.raises(AccountBlocked) as refused:
        create(conn, seeded)

    assert "blocked" in str(refused.value)
    assert rows(conn, "payments") == 0


def test_an_unknown_account_is_not_found(conn):
    with pytest.raises(NotFoundError):
        fraud.refuse_blocked_account(conn, uuid4())


def test_support_blocking_and_unblocking_is_audited(conn, seeded):
    """FR-25: who blocked the account, when, and why, before and after."""
    blocked = accounts.block_account(
        conn,
        seeded.customer_id,
        reason="three chargebacks in a week",
        actor=audit.Actor.admin("admin-42"),
    )

    assert blocked.blocked is True
    assert blocked.blocked_until is None  # until somebody unblocks it

    row = conn.execute(
        "SELECT actor_type, actor_id, action, entity_type, entity_id, "
        "before_state, after_state, reason FROM audit_log "
        "WHERE action = 'CUSTOMER_BLOCKED'"
    ).fetchone()
    assert row[0] == "ADMIN"
    assert row[1] == "admin-42"
    assert row[3] == "CUSTOMER"
    assert row[4] == str(seeded.customer_id)
    assert row[5] == {"blocked": False, "blocked_until": None}
    assert row[6] == {"blocked": True, "blocked_until": None}
    assert row[7] == "three chargebacks in a week"

    unblocked = accounts.unblock_account(
        conn,
        seeded.customer_id,
        reason="the customer sent the receipts",
        actor=audit.Actor.admin("admin-42"),
    )

    assert unblocked.blocked is False
    assert unblocked.blocked_until is None
    unblocked_row = conn.execute(
        "SELECT actor_id, before_state, after_state, reason FROM audit_log "
        "WHERE action = 'CUSTOMER_UNBLOCKED'"
    ).fetchone()
    assert unblocked_row[0] == "admin-42"
    assert unblocked_row[1] == {"blocked": True, "blocked_until": None}
    assert unblocked_row[2] == {"blocked": False, "blocked_until": None}
    assert unblocked_row[3] == "the customer sent the receipts"


def test_blocking_an_account_twice_writes_one_audit_row(conn, seeded):
    """Idempotent, like set_level: a log full of "blocked it again" hides the blocks."""
    accounts.block_account(conn, seeded.customer_id, reason="first")
    accounts.block_account(conn, seeded.customer_id, reason="second")

    assert (
        conn.execute(
            "SELECT count(*) FROM audit_log WHERE action = 'CUSTOMER_BLOCKED'"
        ).fetchone()[0]
        == 1
    )


def test_a_blocked_account_can_still_sign_in(conn, seeded):
    """US-23 blocks payments, not the customer's view of their own money."""
    registered = accounts.register(conn, phone="+201000000777", password="a-password")
    accounts.block_account(conn, registered.id, reason="fraud review")

    signed_in = accounts.authenticate(
        conn, phone="+201000000777", password="a-password"
    )

    assert signed_in.id == registered.id
    assert signed_in.blocked is True


# --- rule two: velocity ------------------------------------------------------


def test_five_payments_in_a_minute_all_pass(conn, seeded):
    pay_something(conn, seeded)

    assert rows(conn, "payments") == LIMIT
    assert block_state(conn, seeded.customer_id)[0] is False


def test_the_sixth_payment_in_a_minute_is_refused(conn, seeded):
    """US-21: five payments, a sixth arrives, and the sixth is the one refused."""
    pay_something(conn, seeded)

    with pytest.raises(VelocityExceeded) as refused:
        create(conn, seeded)

    assert "60 seconds" in str(refused.value)
    assert "10 minutes" in str(refused.value)
    assert rows(conn, "payments") == LIMIT  # the refused payment left no row


def test_the_payment_that_trips_the_rule_blocks_the_account_for_ten_minutes(
    conn, seeded
):
    pay_something(conn, seeded)

    with pytest.raises(VelocityExceeded):
        create(conn, seeded)

    blocked, blocked_until, running = block_state(conn, seeded.customer_id)
    assert blocked is False, "the velocity block is timed, not support's switch"
    assert running is True
    remaining = conn.execute(
        "SELECT blocked_until - now() FROM customers WHERE id = %s",
        (seeded.customer_id,),
    ).fetchone()[0]
    assert remaining.total_seconds() / 60 == pytest.approx(BLOCK_MINUTES, abs=1)


def test_the_velocity_block_is_audited_as_the_rule_and_not_as_a_person(conn, seeded):
    """FR-25: an automatic block still says who did it, and the answer is the rule."""
    pay_something(conn, seeded)
    with pytest.raises(VelocityExceeded):
        create(conn, seeded)

    row = conn.execute(
        "SELECT actor_type, actor_id, entity_type, entity_id, after_state, reason "
        "FROM audit_log WHERE action = 'CUSTOMER_BLOCKED'"
    ).fetchone()

    assert row[0] == "SYSTEM"
    assert row[1] == "velocity-rule"
    assert row[2] == "CUSTOMER"
    assert row[3] == str(seeded.customer_id)
    assert row[4]["blocked"] is False
    assert row[4]["blocked_until"] is not None
    assert "velocity rule" in row[5]


def test_the_next_attempt_while_blocked_is_refused_as_blocked(conn, seeded):
    """The block is the state that does the refusing, not the rule that set it."""
    pay_something(conn, seeded)
    with pytest.raises(VelocityExceeded):
        create(conn, seeded)

    with pytest.raises(AccountBlocked) as refused:
        create(conn, seeded)

    assert "blocked until" in str(refused.value)


def test_the_block_lifts_by_itself_when_the_ten_minutes_pass(conn, seeded):
    """US-21: "given 10 minutes have passed, the account can pay again".

    Ten minutes later the five payments are outside the 60-second window and the
    block has expired, so nothing has to unblock the account: both are rows whose
    time has passed.
    """
    pay_something(conn, seeded)
    with pytest.raises(VelocityExceeded):
        create(conn, seeded)

    conn.execute(
        "UPDATE payments SET created_at = now() - make_interval(secs => %s + 1)",
        (WINDOW,),
    )
    conn.execute(
        "UPDATE customers SET blocked_until = now() - interval '1 second' "
        "WHERE id = %s",
        (seeded.customer_id,),
    )

    created = create(conn, seeded)

    assert created.payment.amount == Decimal("250.00")
    assert block_state(conn, seeded.customer_id)[2] is False


def test_every_attempt_counts_toward_velocity(conn, seeded):
    """Ambiguity 2: rejected payments do not count toward the daily limit, but
    every attempt counts toward velocity - five refusals are five attempts."""
    for index in range(LIMIT):
        create_test_payment(
            conn,
            seeded,
            state="REJECTED",
            reference=f"PL00000000R{index}",
            amount=Decimal("10.00"),
        )

    with pytest.raises(VelocityExceeded):
        create(conn, seeded)


def test_the_refused_attempts_do_not_feed_the_count(conn, seeded):
    """A refused payment leaves no row, so retrying does not build a longer history.

    The first retry is refused by the velocity rule and every one after it by the
    block that rule left behind; neither writes a payment, so the count the next
    window reads is still the five real payments.
    """
    pay_something(conn, seeded)
    with pytest.raises(VelocityExceeded):
        create(conn, seeded)
    for _ in range(2):
        with pytest.raises(AccountBlocked):
            create(conn, seeded)

    assert rows(conn, "payments") == LIMIT


# --- the two limits, still the contract the old tests hold -------------------


def test_the_chain_refuses_a_payment_over_the_single_payment_limit(conn, seeded):
    """The same refusal, from the chain instead of an if statement."""
    conn.execute(
        "UPDATE payment_limits SET single_payment_limit = 1000.00, "
        "daily_limit = 5000.00 WHERE level = 'BASIC'"
    )
    try:
        with pytest.raises(LimitExceeded) as refused:
            create(conn, seeded, "1000.01")

        assert "1000.01" in str(refused.value)
        assert "1000.00" in str(refused.value)
        assert "one payment" in str(refused.value)
    finally:
        conn.execute(
            "UPDATE payment_limits SET single_payment_limit = 10000.00, "
            "daily_limit = 5000.00 WHERE level = 'BASIC'"
        )


def test_the_chain_refuses_a_payment_over_the_daily_limit(conn, seeded):
    create(conn, seeded, "4900.00")

    with pytest.raises(LimitExceeded) as refused:
        create(conn, seeded, "200.00")

    assert "a day" in str(refused.value)
    assert "5000.00" in str(refused.value)


# --- nothing reaches the biller or the ledger --------------------------------


class CountingBiller:
    """A biller that counts how often it was called. It should never be called."""

    code = "TOPUPNET"
    name = "Counting"

    def __init__(self) -> None:
        self.payments = 0

    def inquiry(self, request, *, deadline_seconds=10.0):
        raise NotImplementedError

    def pay(self, request, *, deadline_seconds=10.0):
        self.payments += 1
        raise NotImplementedError

    def check_status(self, reference: str, *, deadline_seconds=10.0):
        raise NotImplementedError


def test_a_payment_the_chain_refuses_holds_nothing_and_calls_no_biller(conn, seeded):
    pay_something(conn, seeded)
    fund_wallet(conn, seeded.customer_wallet, Decimal("1000.00"))
    biller = CountingBiller()

    with pytest.raises(VelocityExceeded):
        pay_bill(
            conn,
            NewPayment(
                customer_id=seeded.customer_id,
                service_id=seeded.service_id,
                amount=Decimal("250.00"),
                account="01001234567",
                idempotency_key="key-velocity",
                request_hash="hash",
            ),
            biller,
        )

    assert biller.payments == 0
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == Decimal("1000.00")
    assert ledger_balance(conn, seeded.customer_wallet, "HELD") == Decimal("0.00")
