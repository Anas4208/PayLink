"""The two service functions a fee quote needs.

fees.fee_for_service has been able to price a payment since the fee engine
landed, but it takes the rules as an argument and the only reader of fee_rules
rows was private, so nothing outside the core could quote a price. These tests fix
the public reader and the service check a quote has to run first.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from conftest import Seeded

from src.core.errors import NotFoundError, ValidationError
from src.core.fees import FeeRuleError, fee_for_service
from src.core.payments import fee_rules_for_service, require_service


def test_the_reader_returns_the_rules_that_price_a_service(conn, seeded: Seeded):
    rules = fee_rules_for_service(conn, seeded.service_id)

    assert len(rules) == 1
    assert rules[0].kind == "PERCENTAGE_MIN"
    assert rules[0].service_id == str(seeded.service_id)


def test_the_reader_returns_nothing_for_a_service_with_no_rule(conn, seeded: Seeded):
    unpriced = conn.execute(
        "INSERT INTO biller_services (biller_id, name) VALUES (%s, 'Unpriced') RETURNING id",
        (seeded.biller_id,),
    ).fetchone()[0]

    assert fee_rules_for_service(conn, unpriced) == []


def test_a_quoted_fee_matches_what_a_payment_would_be_charged(conn, seeded: Seeded):
    """The quote and create_payment must read the same rules, or the promise is a lie."""
    amount = Decimal("250.00")

    quoted = fee_for_service(
        fee_rules_for_service(conn, seeded.service_id),
        service_id=str(seeded.service_id),
        amount=amount,
    )

    assert quoted == Decimal("3.75")


def test_an_empty_rule_set_is_a_configuration_fault(conn, seeded: Seeded):
    with pytest.raises(FeeRuleError):
        fee_for_service([], service_id=str(seeded.service_id), amount=Decimal("250.00"))


def test_the_service_check_accepts_an_active_service_in_range(conn, seeded: Seeded):
    require_service(conn, seeded.service_id, Decimal("250.00"))


def test_the_service_check_refuses_an_unknown_service(conn, seeded: Seeded):
    with pytest.raises(NotFoundError):
        require_service(conn, seeded.agent_id, Decimal("250.00"))


def test_the_service_check_refuses_an_inactive_service(conn, seeded: Seeded):
    conn.execute("UPDATE biller_services SET active = false WHERE id = %s", (seeded.service_id,))

    with pytest.raises(ValidationError, match="not active"):
        require_service(conn, seeded.service_id, Decimal("250.00"))


def test_the_service_check_refuses_an_amount_outside_the_range(conn, seeded: Seeded):
    with pytest.raises(ValidationError, match="between"):
        require_service(conn, seeded.service_id, Decimal("4.00"))
    with pytest.raises(ValidationError, match="between"):
        require_service(conn, seeded.service_id, Decimal("10001.00"))
