"""What the API tests share: the request bodies, and the ids they use.

The fixtures themselves stay in each test module, so a module can be read on its
own; only the values that must agree across modules live here.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from conftest import Seeded

IDEMPOTENCY_HEADER = "Idempotency-Key"


def idempotent(key: str) -> dict[str, str]:
    """The header a create request needs. The core refuses a payment without one."""
    return {IDEMPOTENCY_HEADER: key}


def payment_body(
    seeded: Seeded,
    *,
    amount: str | float = "250.00",
    account: str = "01001234567",
    service_id: Any = None,
    customer_id: Any = None,
    **extra: Any,
) -> dict[str, Any]:
    """One create request for the seeded TopUpNet service (1.5%, 1.00 minimum)."""
    body: dict[str, Any] = {
        "customer_id": str(customer_id or seeded.customer_id),
        "service_id": str(service_id or seeded.service_id),
        "account": account,
        "amount": amount,
    }
    body.update(extra)
    return body


def funded(conn, seeded: Seeded, amount: Decimal = Decimal("1000.00")) -> None:
    """Put money in the customer's AVAILABLE bucket, so a hold can succeed."""
    from conftest import fund_wallet

    fund_wallet(conn, seeded.customer_wallet, amount)
