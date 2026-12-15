"""The catalogue: billers, their services, and what each service asks for.

US-08 wants a customer to see every biller with its services, the input each one
needs and the amount range it accepts. Those are three tables the service layer
never read: billers, biller_services and required_fields. US-07 adds the other
half of the rule: a disabled biller is not offered, and neither is a disabled
service.
"""

from __future__ import annotations

from decimal import Decimal

from conftest import Seeded
from psycopg.types.json import Jsonb

from src.catalogue import billers_with_services


def test_every_active_biller_comes_with_its_services(conn, seeded: Seeded):
    catalogue = {biller.code: biller for biller in billers_with_services(conn)}

    assert set(catalogue) == {"TOPUPNET", "ELECTROCO"}
    electricity = catalogue["ELECTROCO"].services
    assert [service.name for service in electricity] == ["Electricity"]
    assert electricity[0].min_amount == Decimal("5.00")
    assert electricity[0].max_amount == Decimal("10000.00")
    assert catalogue["ELECTROCO"].protocol == "REST_JSON"


def test_a_service_says_which_fields_it_needs(conn, seeded: Seeded):
    conn.execute(
        "UPDATE biller_services SET required_fields = %s WHERE id = %s",
        (Jsonb([{"name": "meter", "label": "Meter number"}]), seeded.electroco_service_id),
    )

    catalogue = {biller.code: biller for biller in billers_with_services(conn)}
    service = catalogue["ELECTROCO"].services[0]
    assert service.required_fields == [{"name": "meter", "label": "Meter number"}]


def test_a_disabled_biller_is_not_offered(conn, seeded: Seeded):
    conn.execute("UPDATE billers SET active = false WHERE id = %s", (seeded.biller_id,))

    codes = {biller.code for biller in billers_with_services(conn)}
    assert codes == {"ELECTROCO"}


def test_a_disabled_service_is_not_offered(conn, seeded: Seeded):
    conn.execute("UPDATE biller_services SET active = false WHERE id = %s", (seeded.service_id,))

    catalogue = {biller.code: biller for biller in billers_with_services(conn)}
    assert catalogue["TOPUPNET"].services == []


def test_a_biller_with_no_service_is_still_a_biller(conn, seeded: Seeded):
    """Disabled services are dropped, but the biller that owns them is not."""
    conn.execute("UPDATE biller_services SET active = false WHERE id = %s", (seeded.service_id,))

    codes = {biller.code for biller in billers_with_services(conn)}
    assert "TOPUPNET" in codes


def test_the_catalogue_is_ordered_so_two_calls_agree(conn, seeded: Seeded):
    codes = [biller.code for biller in billers_with_services(conn)]

    assert codes == sorted(codes)
