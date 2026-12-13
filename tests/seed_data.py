"""The fixture seed: the two services the database tests need.

It is the deployment seed in db/seed.py, cut down to the billers these tests
use, so the fee kinds and params are written once. One value is overridden: the
fixture prices electricity at 1.5% because
tests/test_hard_case_5_notification_failure.py asserts against a 3.75 fee, while
the deployed electricity fee is the documented flat 2.50. That override says so
in its source line.
"""

from __future__ import annotations

from dataclasses import replace

from db.seed import BILLERS, SERVICES, FeeRuleSeed, ServiceSeed

FIXTURE_BILLERS = ("TOPUPNET", "ELECTROCO")

OVERRIDES: dict[str, FeeRuleSeed] = {
    "ELECTROCO": FeeRuleSeed(
        kind="PERCENTAGE_MIN",
        params={"rate": "0.015", "min": "1.00"},
        source=(
            "tests/seed_data.py: the fixture keeps 1.5% for electricity, as main "
            "had it, because tests/test_hard_case_5_notification_failure.py "
            "asserts against a 3.75 fee; the deployed fee is a flat 2.50 "
            "(docs/requirements.md US-18, seeded in db/seed.py)"
        ),
    ),
}

SEED_SERVICES: tuple[ServiceSeed, ...] = tuple(
    replace(service, rules=(OVERRIDES[service.biller_code],))
    if service.biller_code in OVERRIDES
    else service
    for service in SERVICES
    if service.biller_code in FIXTURE_BILLERS
)


def biller_of(code: str):
    """The billers row a seeded service belongs to."""
    for biller in BILLERS:
        if biller.code == code:
            return biller
    raise KeyError(f"no seeded biller {code!r}")
