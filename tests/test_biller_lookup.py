"""Which adapter a service is paid through, decided by the database.

The client names a service, never a biller. If it could name a biller, a request
could send an AquaCo service through the ElectroCo adapter and the money would go
to the wrong place; this lookup is what makes that impossible, so it gets its own
tests before any route uses it.
"""

from __future__ import annotations

import pytest
from conftest import Seeded

from src.billers.aquaco import AquaCoBiller
from src.billers.electroco import ElectroCoBiller
from src.billers.lookup import biller_for_service
from src.billers.topupnet import TopUpNetBiller
from src.core.errors import BillerNotConfigured, NotFoundError, ValidationError


def test_the_lookup_returns_the_adapter_that_owns_the_service(conn, seeded: Seeded):
    assert isinstance(biller_for_service(conn, seeded.service_id), TopUpNetBiller)
    assert isinstance(
        biller_for_service(conn, seeded.electroco_service_id), ElectroCoBiller
    )


def test_a_second_service_can_have_its_own_adapter(conn, seeded: Seeded):
    """Two services, two adapters: the code comes from the row, not from a default."""
    biller_id = conn.execute(
        "INSERT INTO billers (code, name, protocol) VALUES ('AQUACO', 'AquaCo', 'SOAP_XML') "
        "RETURNING id"
    ).fetchone()[0]
    service_id = conn.execute(
        "INSERT INTO biller_services (biller_id, name) VALUES (%s, 'Water') RETURNING id",
        (biller_id,),
    ).fetchone()[0]

    assert isinstance(biller_for_service(conn, service_id), AquaCoBiller)


def test_an_unknown_service_is_not_found(conn, seeded: Seeded):
    with pytest.raises(NotFoundError):
        biller_for_service(conn, seeded.agent_id)  # a real id, but not a service


def test_an_inactive_service_is_refused(conn, seeded: Seeded):
    conn.execute("UPDATE biller_services SET active = false WHERE id = %s", (seeded.service_id,))

    with pytest.raises(ValidationError, match="not active"):
        biller_for_service(conn, seeded.service_id)


def test_an_inactive_biller_is_refused(conn, seeded: Seeded):
    conn.execute("UPDATE billers SET active = false WHERE id = %s", (seeded.biller_id,))

    with pytest.raises(ValidationError, match="not active"):
        biller_for_service(conn, seeded.service_id)


def test_a_code_with_no_adapter_is_a_configuration_fault(conn, seeded: Seeded):
    """A billers row nobody wrote an adapter for is our fault, not the caller's."""
    biller_id = conn.execute(
        "INSERT INTO billers (code, name, protocol) VALUES ('GHOSTCO', 'GhostCo', 'REST_JSON') "
        "RETURNING id"
    ).fetchone()[0]
    service_id = conn.execute(
        "INSERT INTO biller_services (biller_id, name) VALUES (%s, 'Nothing') RETURNING id",
        (biller_id,),
    ).fetchone()[0]

    with pytest.raises(BillerNotConfigured, match="GHOSTCO"):
        biller_for_service(conn, service_id)
