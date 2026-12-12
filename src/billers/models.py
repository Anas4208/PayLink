"""Value objects shared by every biller adapter.

Money is always an exact Decimal in EGP. Nothing here refers to a database
table, a wallet, a hold, a ledger entry or a payment state: those belong to the
money core. The core maps BillerOutcome onto its own states.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

CURRENCY = "EGP"


class BillerOutcome(str, Enum):
    """What the biller said. Not a payment state."""

    ACCEPTED = "ACCEPTED"
    PENDING = "PENDING"
    REJECTED = "REJECTED"
    NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True)
class BillRequest:
    """Ask a biller what is owed for one account (meter number, phone number)."""

    account: str
    amount: Decimal | None = None


@dataclass(frozen=True)
class BillResult:
    """A bill, or the statement that this service has no bill to fetch."""

    biller: str
    account: str
    amount: Decimal | None
    currency: str = CURRENCY
    customer_name: str | None = None
    due_date: str | None = None
    note: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class PaymentRequest:
    """One payment instruction. reference is ours and is also the idempotency key."""

    reference: str
    account: str
    amount: Decimal
    currency: str = CURRENCY


@dataclass(frozen=True)
class PaymentResult:
    """What came back. REJECTED is a definite refusal; a timeout is an exception, not a result."""

    biller: str
    reference: str
    outcome: BillerOutcome
    amount: Decimal
    biller_reference: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CallbackEvent:
    """One async callback as it would arrive over HTTP. event_id is the dedupe key."""

    biller: str
    reference: str
    biller_reference: str
    outcome: BillerOutcome
    amount: Decimal
    event_id: str
    payload: dict = field(default_factory=dict)
