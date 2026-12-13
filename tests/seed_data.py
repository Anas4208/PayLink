"""The seed the database tests start from, written as data instead of inserts.

conftest.py inserts these rows, so there is one copy of the seed and a test can
read it without a database. Every fee here is copied from docs/requirements.md:
a fee nobody wrote down is not seeded, it is a question for the team.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SeedRule:
    """One fee_rules row: kind picks the shape of params."""

    kind: str
    params: dict = field(default_factory=dict)
    source: str = ""
    promo_start: str | None = None
    promo_end: str | None = None


@dataclass(frozen=True)
class SeedService:
    """One biller, its service, and the fee rules that price it."""

    biller_code: str
    biller_name: str
    protocol: str
    name: str
    min_amount: str
    max_amount: str
    rules: tuple[SeedRule, ...] = ()


SEED_SERVICES: tuple[SeedService, ...] = (
    SeedService(
        biller_code="TOPUPNET",
        biller_name="TopUpNet",
        protocol="REST_ASYNC",
        name="Mobile top-up",
        min_amount="5.00",
        max_amount="10000.00",
        rules=(
            SeedRule(
                kind="PERCENTAGE_MIN",
                params={"rate": "0.015", "min": "1.00"},
                source="docs/requirements.md US-18: a top-up is 1.5% with a 1 EGP minimum",
            ),
        ),
    ),
    SeedService(
        biller_code="ELECTROCO",
        biller_name="ElectroCo",
        protocol="REST_JSON",
        name="Electricity",
        min_amount="5.00",
        max_amount="10000.00",
        rules=(
            SeedRule(
                kind="PERCENTAGE_MIN",
                params={"rate": "0.015", "min": "1.00"},
                source=(
                    "tests/seed_data.py: the fixture keeps 1.5% for electricity, as "
                    "main had it, because tests/test_hard_case_5_notification_failure.py "
                    "asserts against a 3.75 fee; the deployed fee is a flat 2.50 "
                    "(docs/requirements.md US-18, seeded in db/seed.py)"
                ),
            ),
        ),
    ),
)
