"""The seed data is a contract: every active service can be priced, and no
seeded promotion is left open.

These read tests/seed_data.py, so they need no database. The last one checks
the database the fixtures build, which catches the seed drifting from conftest.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from seed_data import SEED_SERVICES

from src.core.fees import FeeRule, quote_fee

ROOT = Path(__file__).resolve().parents[1]


def rules_of(service_name: str):
    for service in SEED_SERVICES:
        if service.name == service_name:
            return service.rules
    raise AssertionError(f"no seeded service called {service_name!r}")


def fee_for(service_name: str, amount: str) -> Decimal:
    rule = rules_of(service_name)[0]
    priced = FeeRule(kind=rule.kind, params=rule.params)
    return quote_fee(Decimal(amount), priced).fee


def test_every_seeded_service_has_a_fee_rule():
    # A service with no rule refuses payments now, so a ruleless seed would
    # break every test that pays for that service.
    for service in SEED_SERVICES:
        assert service.rules, f"{service.name} has no fee rule"


def test_no_seeded_rule_starts_a_promo_without_an_end():
    for service in SEED_SERVICES:
        for rule in service.rules:
            if rule.promo_start is not None:
                assert rule.promo_end is not None, (
                    f"{service.name}: a promotion must end, and the migration "
                    "refuses to run while one does not"
                )


def test_every_seeded_fee_names_where_the_value_is_documented():
    for service in SEED_SERVICES:
        for rule in service.rules:
            assert rule.source, f"{service.name}: {rule.kind} has no source"
            cited = ROOT / rule.source.split()[0]
            assert cited.is_file(), f"{service.name}: {rule.source} is not a file"


def test_a_top_up_of_fifty_costs_the_documented_one_egp():
    # docs/requirements.md US-18: 1.5% with a 1 EGP minimum, so 0.75 becomes 1.00.
    assert fee_for("Mobile top-up", "50.00") == Decimal("1.00")


def test_electricity_costs_the_documented_two_fifty():
    # docs/requirements.md US-18: electricity or water, fee 2.50 EGP.
    assert fee_for("Electricity", "350.00") == Decimal("2.50")


def test_the_seeded_database_can_price_every_active_service(conn, seeded):
    offenders = conn.execute(
        """
        SELECT s.name
          FROM biller_services s
         WHERE s.active
           AND NOT EXISTS (SELECT 1 FROM fee_rules r WHERE r.service_id = s.id)
        """
    ).fetchall()
    assert offenders == []

    open_promos = conn.execute(
        "SELECT count(*) FROM fee_rules "
        "WHERE promo_start IS NOT NULL AND promo_end IS NULL"
    ).fetchone()[0]
    assert open_promos == 0
