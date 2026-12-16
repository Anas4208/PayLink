"""Fixtures for the tests that need a real Postgres.

These tests run only against the database named in PAYLINK_TEST_DATABASE_URL,
and only when every migration in db/migrations/ has already been applied to it.
They never create a table or patch a schema of their own: the migration layout
and the DATABASE_URL wiring are still open (docs/design/money-core-schema-proposal.md,
open points 1 and 6), so a missing database skips with the reason instead.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from seed_data import SEED_SERVICES

from src.billers.registry import reset_billers

TEST_DATABASE_URL_ENV = "PAYLINK_TEST_DATABASE_URL"

# The worked example from the spec: a 250.00 EGP top-up, fee 1.5% with a 1 EGP
# minimum, so fee 3.75 and total 253.75.
AMOUNT = Decimal("250.00")
FEE = Decimal("3.75")
TOTAL = AMOUNT + FEE

# The seeded electricity rule is a flat 2.50 (docs/requirements.md US-18), so a
# 250.00 bill costs 252.50; FEE and TOTAL above describe the top-up service.
ELECTROCO_FEE = Decimal("2.50")
ELECTROCO_TOTAL = AMOUNT + ELECTROCO_FEE
REFERENCE = "PL7F3A9C2E4B18"

TABLES = (
    "audit_log",
    "processed_callbacks",
    "ledger_entries",
    "payment_events",
    "refunds",
    "payments",
    "fee_rules",
    "biller_services",
    "billers",
    "wallets",
    "agents",
    "customers",
    "admin_users",
)

HOLDING_STATES = ("FUNDS_HELD", "SENT_TO_BILLER", "UNKNOWN")


@dataclass(frozen=True)
class Seeded:
    """One customer, one agent, their three wallets, an admin, and two services."""

    customer_id: UUID
    agent_id: UUID
    admin_id: UUID
    biller_id: UUID
    service_id: UUID
    electroco_biller_id: UUID
    electroco_service_id: UUID
    customer_wallet: UUID
    agent_wallet: UUID
    platform_wallet: UUID


@pytest.fixture(autouse=True)
def isolated_biller_state():
    """Every test starts with mock billers that know nothing.

    The billers' memory is shared by every request in the process
    (src/billers/state.py), which is what lets a retry or a callback reach the
    payment the original request made. The other side of that is that one test's
    payments would be visible to the next, so the store is emptied around every
    test. Nothing in the running stack does this: a deployment that emptied its
    biller state would be a deployment that lost its payments.
    """
    reset_billers()
    yield
    reset_billers()


@pytest.fixture(scope="session")
def db_url() -> str:
    url = os.environ.get(TEST_DATABASE_URL_ENV, "").strip()
    if not url:
        pytest.skip(
            f"{TEST_DATABASE_URL_ENV} is not set: these tests need a Postgres with "
            "db/migrations/0001_money_core.sql applied"
        )
    return url


@pytest.fixture()
def conn(db_url: str):
    """A clean database for one test: every table truncated, then the test runs."""
    try:
        connection = psycopg.connect(db_url, autocommit=True)
    except psycopg.OperationalError as error:  # pragma: no cover - environment
        pytest.skip(f"cannot connect to {TEST_DATABASE_URL_ENV}: {error}")
    with connection:
        for table in ("payments", "processed_callbacks", "ledger_entries", "wallets"):
            present = connection.execute(
                "SELECT to_regclass(%s)", (f"public.{table}",)
            ).fetchone()[0]
            if present is None:
                pytest.skip(
                    f"public.{table} is missing: apply "
                    "db/migrations/0001_money_core.sql to the test database"
                )
        connection.execute(f"TRUNCATE {', '.join(TABLES)} CASCADE")
        yield connection


@pytest.fixture()
def seeded(conn) -> Seeded:
    return seed(conn)


@pytest.fixture()
def make_payment(conn, seeded) -> Callable[..., UUID]:
    """Insert one payment in a chosen state, with its hold already written."""

    def _make(**kwargs) -> UUID:
        return create_test_payment(conn, seeded, **kwargs)

    return _make


@pytest.fixture()
def ledger(conn) -> Callable[[UUID, str], Decimal]:
    """The balance of one wallet and bucket, summed from the ledger."""

    def _balance(wallet_id: UUID, bucket: str) -> Decimal:
        return ledger_balance(conn, wallet_id, bucket)

    return _balance


def seed(conn) -> Seeded:
    """The rows tests run against, taken from tests/seed_data.py.

    Every active service gets its rule here, because a service without one
    refuses payments now; the module is where a missing or undocumented fee
    gets caught, before a test ever needs a database.
    """
    customer_id = conn.execute(
        "INSERT INTO customers (phone, password_hash) VALUES (%s, %s) RETURNING id",
        ("+201000000001", "not-a-real-hash"),
    ).fetchone()[0]
    agent_id = conn.execute(
        "INSERT INTO agents (name, phone) VALUES (%s, %s) RETURNING id",
        ("Agent One", "+201000000002"),
    ).fetchone()[0]

    billers: dict[str, UUID] = {}
    services: dict[str, UUID] = {}
    for service in SEED_SERVICES:
        billers[service.biller_code] = conn.execute(
            "INSERT INTO billers (code, name, protocol) VALUES (%s, %s, %s) RETURNING id",
            (service.biller_code, service.biller_name, service.protocol),
        ).fetchone()[0]
        services[service.biller_code] = conn.execute(
            "INSERT INTO biller_services (biller_id, name, min_amount, max_amount) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (
                billers[service.biller_code],
                service.name,
                Decimal(service.min_amount),
                Decimal(service.max_amount),
            ),
        ).fetchone()[0]
        for rule in service.rules:
            conn.execute(
                "INSERT INTO fee_rules (service_id, kind, params, promo_start, promo_end) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    services[service.biller_code],
                    rule.kind,
                    Jsonb(rule.params),
                    rule.promo_start,
                    rule.promo_end,
                ),
            )

    admin_id = conn.execute(
        "INSERT INTO admin_users (email, role) VALUES (%s, 'SUPPORT') RETURNING id",
        ("support@paylink.test",),
    ).fetchone()[0]
    return Seeded(
        customer_id=customer_id,
        agent_id=agent_id,
        admin_id=admin_id,
        biller_id=billers["TOPUPNET"],
        service_id=services["TOPUPNET"],
        electroco_biller_id=billers["ELECTROCO"],
        electroco_service_id=services["ELECTROCO"],
        customer_wallet=create_wallet(conn, "CUSTOMER", customer_id),
        agent_wallet=create_wallet(conn, "AGENT", agent_id),
        platform_wallet=create_wallet(conn, "PLATFORM", uuid4()),
    )


def create_wallet(conn, owner_type: str, owner_id: UUID) -> UUID:
    return conn.execute(
        "INSERT INTO wallets (owner_type, owner_id) VALUES (%s, %s) RETURNING id",
        (owner_type, owner_id),
    ).fetchone()[0]


def create_test_payment(
    conn,
    seeded: Seeded,
    *,
    state: str = "SENT_TO_BILLER",
    reference: str = REFERENCE,
    amount: Decimal = AMOUNT,
    fee: Decimal = FEE,
    with_agent: bool = True,
) -> UUID:
    """One payment row in the given state, with the hold the state implies."""
    payment_id = conn.execute(
        """
        INSERT INTO payments (reference, idempotency_key, request_hash, customer_id,
                              agent_id, service_id, account, amount, fee, total, state)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            reference,
            f"key-{reference}",
            "hash",
            seeded.customer_id,
            seeded.agent_id if with_agent else None,
            seeded.service_id,
            "01001234567",
            amount,
            fee,
            amount + fee,
            state,
        ),
    ).fetchone()[0]
    if state in HOLDING_STATES:
        add_ledger_entry(
            conn, seeded.customer_wallet, payment_id, "HOLD", "AVAILABLE", -(amount + fee)
        )
        add_ledger_entry(
            conn, seeded.customer_wallet, payment_id, "HOLD", "HELD", amount + fee
        )
    return payment_id


def add_ledger_entry(
    conn,
    wallet_id: UUID,
    payment_id: UUID | None,
    entry_type: str,
    bucket: str,
    amount: Decimal,
    reason: str = "test",
) -> None:
    conn.execute(
        """
        INSERT INTO ledger_entries (wallet_id, payment_id, entry_type, bucket, amount, reason)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (wallet_id, payment_id, entry_type, bucket, amount, reason),
    )


def ledger_balance(conn, wallet_id: UUID, bucket: str) -> Decimal:
    return conn.execute(
        "SELECT coalesce(sum(amount), 0) FROM ledger_entries "
        "WHERE wallet_id = %s AND bucket = %s",
        (wallet_id, bucket),
    ).fetchone()[0]


def count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def payment_state(conn, payment_id: UUID) -> str:
    return conn.execute(
        "SELECT state FROM payments WHERE id = %s", (payment_id,)
    ).fetchone()[0]


def event_states(conn, payment_id: UUID) -> list[str]:
    """The states a payment moved to, oldest first.

    Ordered by ``at``, which is the order the product itself uses for a payment's
    history (``payments.get_payment_history``). Without an ORDER BY the rows come
    back in whatever order the planner picks: ``payment_events`` carries
    ``payment_events_payment_idx`` on (payment_id, at DESC), so the same rows can
    arrive newest first from an index scan and oldest first from a sequential
    scan, and a test that reads them unordered passes or fails on the plan.

    Two events written in one transaction share their timestamp, because ``at``
    defaults to now() and the schema has no sequence to break the tie; the same
    caveat applies to the product's own history query.
    """
    return [
        row[0]
        for row in conn.execute(
            "SELECT to_state FROM payment_events WHERE payment_id = %s ORDER BY at",
            (payment_id,),
        ).fetchall()
    ]


PAYMENT_FIELDS = (
    "state",
    "reference",
    "amount",
    "fee",
    "total",
    "biller_reference",
    "error_code",
    "error_message",
    "next_check_at",
    "check_attempts",
)


def fund_wallet(conn, wallet_id: UUID, amount: Decimal, entry_type: str = "TOPUP_CARD") -> None:
    """Money in: the only way a wallet has an AVAILABLE balance to hold."""
    add_ledger_entry(conn, wallet_id, None, entry_type, "AVAILABLE", amount, "test top-up")


def payment_row(conn, payment_id: UUID) -> dict:
    row = conn.execute(
        f"SELECT {', '.join(PAYMENT_FIELDS)} FROM payments WHERE id = %s", (payment_id,)
    ).fetchone()
    return dict(zip(PAYMENT_FIELDS, row, strict=True))


def set_next_check(
    conn, payment_id: UUID, *, minutes: float, attempts: int = 0
) -> None:
    """Put a payment on the re-query clock by hand, for the polling tests."""
    conn.execute(
        "UPDATE payments SET next_check_at = now() + make_interval(secs => %s), "
        "check_attempts = %s WHERE id = %s",
        (minutes * 60, attempts, payment_id),
    )


def rows(conn, query: str, params: tuple = ()) -> list[tuple]:
    return conn.execute(query, params).fetchall()
