"""The deployment seed: after `python -m scripts.seed`, every active service
can be priced, and it is priced at the fee docs/requirements.md documents.

These tests run the real seed runner against the test database, so the file a
deploy applies is the file under test. The point of the first one is the build
failing here instead of a payment failing at runtime: a service with no fee rule
is refused by create_payment, and 0002 will not even migrate while one exists.

The fees asserted below are section 3 and US-18 of docs/requirements.md:
electricity and water 2.50 flat, a top-up 1.5% with a 1 EGP minimum, internet
2 EGP up to 200 and 4 EGP above.
"""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

from conftest import fund_wallet, ledger_balance
from psycopg.rows import dict_row

from scripts.seed import discover, run
from src.billers.models import BillerOutcome, PaymentResult
from src.core.fees import FeeRule, fee_for_service
from src.core.payments import (
    apply_biller_outcome,
    create_payment,
    hold_funds,
    mark_sent,
)
from src.core.types import NewPayment, PaymentState


def apply_seed(conn) -> None:
    """Run the seed the way a deploy does, through the runner, quietly."""
    run(conn, discover(), out=io.StringIO())


def active_services(conn) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT s.id, b.code, s.name, s.min_amount, s.max_amount
              FROM biller_services s
              JOIN billers b ON b.id = s.biller_id
             WHERE s.active
             ORDER BY b.code, s.name
            """
        )
        return cursor.fetchall()


def rules_of(conn, service_id) -> list[FeeRule]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT kind, params, promo_start, promo_end, effective_from, service_id
              FROM fee_rules
             WHERE service_id = %s
            """,
            (service_id,),
        )
        return [FeeRule.from_row(row) for row in cursor.fetchall()]


def fee(conn, service_id, amount: str, today: date | None = None) -> Decimal:
    return fee_for_service(
        rules_of(conn, service_id),
        service_id=str(service_id),
        amount=Decimal(amount),
        today=today or date.today(),
    )


def service_id(conn, code: str, name: str):
    row = conn.execute(
        """
        SELECT s.id
          FROM biller_services s
          JOIN billers b ON b.id = s.biller_id
         WHERE b.code = %s AND s.name = %s
        """,
        (code, name),
    ).fetchone()
    assert row is not None, f"the seed has no {name} service for {code}"
    return row[0]


def test_the_seed_file_is_discovered_by_the_runner():
    # The runner reads db/seeds, refuses a file that opens its own transaction
    # and refuses two files with one version, so this fails on a seed a deploy
    # would not pick up.
    seeds = discover()
    # 0004 is the next version after the two seeds 0002 and 0003: the runner
    # refuses two files with one version, so it cannot reuse a number.
    assert [seed.filename for seed in seeds] == [
        "0001_billers_services_and_fees.sql",
        "0002_platform_wallet.sql",
        "0003_service_required_fields.sql",
        "0004_admin_user_for_refund_approval.sql",
    ]


def test_the_seed_creates_the_four_billers_the_brief_names(conn):
    apply_seed(conn)
    codes = [
        row[0]
        for row in conn.execute("SELECT code FROM billers ORDER BY code").fetchall()
    ]
    assert codes == ["AQUACO", "ELECTROCO", "NETCO", "TOPUPNET"]


def test_every_active_service_has_a_fee_rule_that_applies_on_a_normal_day(conn):
    # "Applicable" means the engine picks a rule today, for an amount inside the
    # service's own range: a rule dated in the future, a promotion-only rule, or
    # a tiered rule whose tiers stop short all fail here rather than in a
    # customer's payment.
    apply_seed(conn)
    today = date.today()
    for service in active_services(conn):
        rules = rules_of(conn, service["id"])
        assert rules, f"{service['code']} {service['name']}: no fee rule at all"
        for amount in (
            service["min_amount"],
            Decimal("200.00"),
            Decimal("201.00"),
            service["max_amount"],
        ):
            picked = fee_for_service(
                rules,
                service_id=str(service["id"]),
                amount=amount,
                today=today,
            )
            assert picked >= Decimal("0.00"), (service["code"], amount)


def test_the_seeded_fees_are_the_documented_ones(conn):
    apply_seed(conn)

    electricity = service_id(conn, "ELECTROCO", "Electricity")
    water = service_id(conn, "AQUACO", "Water")
    top_up = service_id(conn, "TOPUPNET", "Mobile top-up")
    internet = service_id(conn, "NETCO", "Internet")

    # US-18: electricity or water, 2.50 whatever the bill is.
    assert fee(conn, electricity, "350.00") == Decimal("2.50")
    assert fee(conn, water, "350.00") == Decimal("2.50")

    # US-18: 1.5% with a 1.00 minimum, so 50.00 costs 0.75 rounded up to 1.00
    # and 250.00 costs 3.75.
    assert fee(conn, top_up, "50.00") == Decimal("1.00")
    assert fee(conn, top_up, "250.00") == Decimal("3.75")

    # US-18: internet 2.00 up to 200.00, 4.00 above it.
    assert fee(conn, internet, "200.00") == Decimal("2.00")
    assert fee(conn, internet, "201.00") == Decimal("4.00")


def test_no_seeded_rule_is_a_promotion_without_an_end(conn):
    # 0002 refuses to run while one exists, and a promotion here would charge
    # 0.00 for a biller nobody chose.
    apply_seed(conn)
    assert conn.execute("SELECT count(*) FROM fee_rules").fetchone()[0] == 4
    open_promos = conn.execute(
        "SELECT count(*) FROM fee_rules WHERE promo_start IS NOT NULL "
        "OR promo_end IS NOT NULL"
    ).fetchone()[0]
    assert open_promos == 0


def test_applying_the_seed_twice_changes_nothing(conn):
    apply_seed(conn)
    before = conn.execute(
        "SELECT (SELECT count(*) FROM billers), "
        "(SELECT count(*) FROM biller_services), "
        "(SELECT count(*) FROM fee_rules)"
    ).fetchone()
    apply_seed(conn)
    after = conn.execute(
        "SELECT (SELECT count(*) FROM billers), "
        "(SELECT count(*) FROM biller_services), "
        "(SELECT count(*) FROM fee_rules)"
    ).fetchone()
    assert after == before


def test_the_seed_does_not_undo_an_admins_fee_change(conn):
    # US-24: an admin changes a fee without a deploy. The seed must not put its
    # own value back on top, and must not add a second rule beside it.
    apply_seed(conn)
    water = service_id(conn, "AQUACO", "Water")
    conn.execute(
        "UPDATE fee_rules SET params = %s WHERE service_id = %s",
        ('{"fee": "3.00"}', water),
    )
    apply_seed(conn)
    assert len(rules_of(conn, water)) == 1
    assert fee(conn, water, "350.00") == Decimal("3.00")


# --- what a fresh database needs that the seed did not create ---------------
#
# The live run on 16 Dec started a real stack on a fresh database, ran the five
# migrations and these seeds, and could not complete a single payment: the fee
# income wallet did not exist, so `_complete()` raised "no PLATFORM wallet" and
# the whole request rolled back. The suite was green because tests/conftest.py
# inserts that wallet itself, which is why the seed was never asked for one.


def test_the_seed_creates_the_platform_wallet_every_completed_payment_needs(conn):
    apply_seed(conn)

    rows = conn.execute(
        "SELECT count(*) FROM wallets WHERE owner_type = 'PLATFORM'"
    ).fetchone()[0]
    assert rows == 1


def test_a_payment_completes_on_a_database_that_only_ran_the_seeds(conn):
    """Seed, one customer, one payment: the fee lands and the payment settles."""
    apply_seed(conn)
    service_id = conn.execute(
        """
        SELECT s.id
          FROM biller_services s
          JOIN billers b ON b.id = s.biller_id
         WHERE b.code = 'ELECTROCO' AND s.name = 'Electricity'
        """
    ).fetchone()[0]
    customer = conn.execute(
        "INSERT INTO customers (phone, password_hash) VALUES (%s, %s) RETURNING id",
        ("+201000000091", "not-a-real-hash"),
    ).fetchone()[0]
    wallet = conn.execute(
        "INSERT INTO wallets (owner_type, owner_id) VALUES ('CUSTOMER', %s) RETURNING id",
        (customer,),
    ).fetchone()[0]
    fund_wallet(conn, wallet, Decimal("500.00"))

    created = create_payment(
        conn,
        NewPayment(
            customer_id=customer,
            service_id=service_id,
            amount=Decimal("250.00"),
            account="MTR-10042",
            idempotency_key="fresh-1",
            request_hash="hash",
        ),
    )
    hold_funds(conn, created.payment.id)
    mark_sent(conn, created.payment.id)
    with conn.transaction():
        settled = apply_biller_outcome(
            conn,
            created.payment.id,
            PaymentResult(
                biller="ELECTROCO",
                reference=created.payment.reference,
                outcome=BillerOutcome.ACCEPTED,
                amount=Decimal("250.00"),
                biller_reference="EL-FRESH",
            ),
        )

    assert settled.state is PaymentState.COMPLETED
    assert ledger_balance(conn, wallet, "HELD") == Decimal("0.00")
    platform = conn.execute(
        "SELECT id FROM wallets WHERE owner_type = 'PLATFORM'"
    ).fetchone()[0]
    assert ledger_balance(conn, platform, "AVAILABLE") == Decimal("2.50")


def test_the_seed_gives_every_service_the_input_us_08_asks_it_for(conn):
    """US-08: a client has to be told it needs a meter number before it pays."""
    apply_seed(conn)

    fields = {
        (code, name): required
        for code, name, required in conn.execute(
            """
            SELECT b.code, s.name, s.required_fields
              FROM biller_services s
              JOIN billers b ON b.id = s.biller_id
            """
        ).fetchall()
    }
    assert fields[("ELECTROCO", "Electricity")] == [
        {"name": "meter", "label": "Meter number"}
    ]
    assert fields[("AQUACO", "Water")] == [{"name": "meter", "label": "Meter number"}]
    assert fields[("TOPUPNET", "Mobile top-up")] == [
        {"name": "phone", "label": "Phone number"}
    ]
    assert fields[("NETCO", "Internet")] == [
        {"name": "subscriber", "label": "Subscriber number"}
    ]
