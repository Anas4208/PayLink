"""The rows a deployed PayLink starts with: billers, their services, and fees.

This is not the fixture seed in tests/seed_data.py. This is what a real
deployment loads, so every biller that ships has its services and every active
service has one fee rule that applies from the day the seed is run.

Every fee here names where its value is documented, in docs/requirements.md or
the student brief. A fee nobody wrote down does not go in this file: it goes to
the team as a question.

The four billers are the adapters in src/billers that ship, listed in
src/billers/registry.py. The fees are section 2.6 of the brief and US-18 of
docs/requirements.md, which agree: electricity and water are a flat 2.50, a
mobile top-up is 1.5% with a 1 EGP minimum, internet is 2.00 up to 200.00 and
4.00 above. The 5.00 to 10,000.00 range on every service is the single payment
limit in section 3.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MIN_AMOUNT = "5.00"
MAX_AMOUNT = "10000.00"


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
    min_amount: str = MIN_AMOUNT
    max_amount: str = MAX_AMOUNT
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
    BillerSeed(
        code="ELECTROCO",
        name="ElectroCo",
        protocol="REST_JSON",
        source="src/billers/electroco.py",
    ),
    BillerSeed(
        code="AQUACO",
        name="AquaCo",
        protocol="SOAP_XML",
        source="src/billers/aquaco.py",
    ),
    BillerSeed(
        code="TOPUPNET",
        name="TopUpNet",
        protocol="REST_ASYNC",
        source="src/billers/topupnet.py",
    ),
    BillerSeed(
        code="NETCO",
        name="NetCo",
        protocol="FILE_CSV",
        source="src/billers/netco.py",
    ),
)

SERVICES: tuple[ServiceSeed, ...] = (
    ServiceSeed(
        biller_code="ELECTROCO",
        name="Electricity",
        required_fields=({"name": "meter", "label": "Meter number"},),
        rules=(
            FeeRuleSeed(
                kind="FIXED",
                params={"fee": "2.50"},
                source="docs/requirements.md US-18: electricity or water, fee 2.50 EGP",
            ),
        ),
    ),
    ServiceSeed(
        biller_code="AQUACO",
        name="Water",
        required_fields=({"name": "meter", "label": "Meter number"},),
        rules=(
            FeeRuleSeed(
                kind="FIXED",
                params={"fee": "2.50"},
                source="docs/requirements.md US-18: electricity or water, fee 2.50 EGP",
            ),
        ),
    ),
    ServiceSeed(
        biller_code="TOPUPNET",
        name="Mobile top-up",
        required_fields=({"name": "phone", "label": "Phone number"},),
        rules=(
            FeeRuleSeed(
                kind="PERCENTAGE_MIN",
                params={"rate": "0.015", "min": "1.00"},
                source="docs/requirements.md US-18: a top-up is 1.5% with a 1 EGP minimum",
            ),
        ),
    ),
    ServiceSeed(
        biller_code="NETCO",
        name="Internet",
        # NetCo's own files call the column "account" (src/billers/netco.py), and
        # no document names the field a customer types. Seeded from the adapter.
        required_fields=({"name": "account", "label": "Account number"},),
        rules=(
            FeeRuleSeed(
                kind="TIERED",
                params={
                    "tiers": [
                        {"up_to": "200.00", "fee": "2.00"},
                        {"up_to": None, "fee": "4.00"},
                    ]
                },
                source=(
                    "docs/requirements.md US-18: internet 2 EGP up to 200 EGP, "
                    "4 EGP above"
                ),
            ),
        ),
    ),
)
