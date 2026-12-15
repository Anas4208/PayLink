"""Looking things up by the handle a client holds.

A payment is addressed by its reference: that is what a customer quotes to
support and what the biller knows. Two routers take that reference and need the
row behind it, and both must answer the same 404 when there is none, so the
lookup lives here once instead of twice.
"""

from __future__ import annotations

import psycopg

from src.core.payments import get_payment
from src.core.types import Payment


def payment_at(conn: psycopg.Connection, reference: str) -> Payment:
    """One payment by reference, or NotFoundError."""
    return get_payment(conn, reference=reference)
