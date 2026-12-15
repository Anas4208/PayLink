"""Which adapter a service is paid through.

The client names a service and never a biller. A request that could name a biller
could send an AquaCo service through the ElectroCo adapter, and the money would
reach the wrong system with the right ledger rows around it, so the mapping is
read from biller_services and billers and nowhere else.

It lives in src/api and not in src/billers or src/core on purpose. Hard case 8
keeps the two apart in both directions, and tests/test_hard_case_8_new_biller.py
enforces it: an adapter module never imports the money core, and the money core
never imports an adapter or the registry. Joining them is a composition decision,
and the HTTP layer is where this app composes: the same reason scripts/poll.py
builds the adapters it hands to poll_due.
"""

from __future__ import annotations

from uuid import UUID

import psycopg

from src.billers.interface import BillerInterface
from src.billers.registry import build_biller
from src.core.errors import BillerNotConfigured, NotFoundError, ValidationError


def biller_for_service(conn: psycopg.Connection, service_id: UUID) -> BillerInterface:
    """The adapter that owns this service, ready to call.

    Raises NotFoundError for a service that does not exist, ValidationError for a
    service or a biller that is switched off, and BillerNotConfigured when the
    billers row names a code no adapter implements, which is our fault and not
    the caller's.
    """
    row = conn.execute(
        "SELECT b.code, b.active, s.active "
        "FROM biller_services s JOIN billers b ON b.id = s.biller_id "
        "WHERE s.id = %s",
        (service_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"no service {service_id}")
    code, biller_active, service_active = row
    if not service_active:
        raise ValidationError("this service is not active")
    if not biller_active:
        raise ValidationError(f"the biller {code} is not active")
    try:
        return build_biller(code)
    except KeyError as error:
        raise BillerNotConfigured(
            f"biller {code} has no adapter: add one to src/billers/registry.py"
        ) from error
