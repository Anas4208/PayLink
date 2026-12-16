"""Which message a payment owes, and how to reach the customer it is for.

*What* a customer is told is the Notifications module's decision and it lives in
``src/notifications/templates.py``: ``notices_for`` picks the receipt, the
"being processed" message or the refusal with the money back, words it, and
says how many channels carry it (FR-22: a completion and a failure go out over
SMS and push). The money core asks that same function
(``payments._customer_notices``), so a payment cannot be described one way when
it is paid and another way when a re-query is what settles it.

What this module adds is the two lookups that question needs and the money core
does for itself inside its own transaction: the customer's phone, and the name of
the biller that took the payment. The callers here are the ones that are not the
money core: the reconciliation worker when a pass settles a payment, and
``scripts/poll.py`` when a cron job runs the same pass.
"""

from __future__ import annotations

import psycopg

from src.core.types import Payment
from src.notifications.models import Message
from src.notifications.templates import notices_for, payment_refused


def customer_phone(conn: psycopg.Connection, customer_id) -> str:
    """Where to send this customer's messages."""
    row = conn.execute(
        "SELECT phone FROM customers WHERE id = %s", (customer_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"no customer {customer_id}")
    return row[0]


def biller_name(conn: psycopg.Connection, service_id) -> str:
    """The provider's name as the customer knows it, for a message about its bill."""
    row = conn.execute(
        "SELECT b.name FROM biller_services s JOIN billers b ON b.id = s.biller_id "
        "WHERE s.id = %s",
        (service_id,),
    ).fetchone()
    return row[0] if row is not None else "your biller"


def customer_notices(conn: psycopg.Connection, payment: Payment) -> list[Message]:
    """Every message this payment owes the customer, one per channel, in the module's words."""
    return notices_for(
        payment,
        to=customer_phone(conn, payment.customer_id),
        biller=biller_name(conn, payment.service_id),
    )


def refusal_notice(
    conn: psycopg.Connection, *, customer_id, code: str, detail: str
) -> Message:
    """What a customer is told when a payment is refused before it exists.

    The fraud chain (FR-18, FR-19, FR-21) refuses a payment before a row is
    written, so there is no payment for ``customer_notices`` to describe and no
    later state change that would send one. The caller that has the refusal in
    hand asks for this instead, and the wording still comes from
    src/notifications/templates.py.

    One message, over SMS, and not a list: FR-22 names a completion and a failure
    for the second channel, and a payment that was never made is neither.
    """
    return payment_refused(
        to=customer_phone(conn, customer_id), code=code, detail=detail
    )


__all__ = [
    "biller_name",
    "customer_notices",
    "customer_phone",
    "refusal_notice",
]
