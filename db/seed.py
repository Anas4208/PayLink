"""The rows a deployed PayLink starts with: billers, their services, and fees.

This is not the test fixture seed in tests/seed_data.py. This is what a real
deployment loads, so every biller that ships has its services and every active
service has one fee rule that applies from the day the seed is run.

Every fee here names where its value is documented, in docs/requirements.md or
the student brief. A fee nobody wrote down does not go in this file: it goes to
the team as a question.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class FeeRuleSeed:
    """One fee_rules row. kind picks the shape of params, as 0001 documents."""

    kind: str
    params: dict = field(default_factory=dict)
    source: str = ""
    free: bool = False
    promo_start: str | None = None
    promo_end: str | None = None


@dataclass(frozen=True)
class ServiceSeed:
    """One biller_services row and the rules that price it."""

    biller_code: str
    name: str
    min_amount: str
    max_amount: str
    required_fields: tuple[dict, ...] = ()
    rules: tuple[FeeRuleSeed, ...] = ()


@dataclass(frozen=True)
class BillerSeed:
    """One billers row: the code the adapter answers to, and its protocol."""

    code: str
    name: str
    protocol: str
    source: str = ""


BILLERS: tuple[BillerSeed, ...] = (
    BillerSeed(code="TOPUPNET", name="TopUpNet", protocol="REST_ASYNC"),
    BillerSeed(code="ELECTROCO", name="ElectroCo", protocol="REST_JSON"),
)

SERVICES: tuple[ServiceSeed, ...] = (
    ServiceSeed(
        biller_code="TOPUPNET",
        name="Mobile top-up",
        min_amount="5.00",
        max_amount="10000.00",
        required_fields=({"name": "phone", "label": "Phone number"},),
        rules=(
            FeeRuleSeed(
                kind="PERCENTAGE_MIN",
                params={"rate": "0.015", "min": "1.00"},
            ),
        ),
    ),
    ServiceSeed(
        biller_code="ELECTROCO",
        name="Electricity",
        min_amount="5.00",
        max_amount="10000.00",
        required_fields=({"name": "meter", "label": "Meter number"},),
        rules=(
            FeeRuleSeed(
                kind="FIXED",
                params={"fee": "2.50"},
            ),
        ),
    ),
)
