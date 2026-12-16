"""Types the money core passes around.

Money is an exact Decimal in EGP. These are plain frozen dataclasses, one per
row shape the core reads or returns; nothing here talks to a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from uuid import UUID

from src.billers.interface import DEFAULT_DEADLINE_SECONDS

CURRENCY = "EGP"


class PaymentState(str, Enum):
    INITIATED = "INITIATED"
    FUNDS_HELD = "FUNDS_HELD"
    SENT_TO_BILLER = "SENT_TO_BILLER"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    REJECTED = "REJECTED"
    REFUNDED = "REFUNDED"


class VerificationLevel(str, Enum):
    """What a customer has proved. Basic pays less a day than Verified (US-02)."""

    BASIC = "BASIC"
    VERIFIED = "VERIFIED"


class RefundStatus(str, Enum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    PAID = "PAID"


@dataclass(frozen=True)
class Customer:
    """One row of customers, without the password hash.

    The hash never leaves src/core/accounts.py: nothing that renders a customer
    has any use for it, and a field that is never carried cannot leak.
    """

    id: UUID
    phone: str
    level: VerificationLevel
    blocked: bool
    blocked_until: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class Agent:
    """One agents row, and the wallet its commission and cash top-ups live in.

    The wallet id is carried because nothing else answers "where does this agent's
    money sit": US-19 pays commission into it and US-05 takes cash out of it.
    """

    id: UUID
    name: str
    phone: str
    active: bool
    wallet_id: UUID


@dataclass(frozen=True)
class Payment:  # one row of payments, no joins
    id: UUID
    reference: str
    idempotency_key: str
    customer_id: UUID
    agent_id: UUID | None
    service_id: UUID
    account: str
    amount: Decimal
    fee: Decimal
    total: Decimal
    currency: str
    state: PaymentState
    biller_reference: str | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    # the re-query clock: when to ask the biller again, and how many times we have
    next_check_at: datetime | None = None
    check_attempts: int = 0


@dataclass(frozen=True)
class NewPayment:
    """One create request, already validated by the API layer."""

    customer_id: UUID
    service_id: UUID
    amount: Decimal
    account: str
    idempotency_key: str
    request_hash: str
    agent_id: UUID | None = None
    # per call, from the caller
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS


@dataclass(frozen=True)
class CreateResult:
    payment: Payment
    replayed: bool  # the key was already used


@dataclass(frozen=True)
class WalletBalance:
    available: Decimal
    held: Decimal
    total: Decimal


@dataclass(frozen=True)
class LedgerEntry:
    """One row of ledger_entries: a signed amount in one bucket of one wallet."""

    id: UUID
    wallet_id: UUID
    payment_id: UUID | None
    entry_type: str
    bucket: str
    amount: Decimal
    reason: str
    created_at: datetime


@dataclass(frozen=True)
class PaymentEvent:
    """One row of payment_events: a state change and why."""

    id: UUID
    payment_id: UUID
    from_state: PaymentState | None
    to_state: PaymentState
    reason: str
    at: datetime


@dataclass(frozen=True)
class Refund:
    """One row of refunds."""

    id: UUID
    payment_id: UUID
    amount: Decimal
    status: RefundStatus
    reason: str
    approved_by: UUID | None
    requested_at: datetime
    decided_at: datetime | None


@dataclass(frozen=True)
class AuditEntry:
    """One row of audit_log: what happened, who claimed to do it, and why.

    ``before_state`` and ``after_state`` are the wallet bucket or the configuration
    row before and after the change; null where a before or an after makes no
    sense. ``authenticated`` is false on every row this API writes today: the
    caller ids come from the request body (docs/api-gaps.md, gap 1), so an actor
    is a claim and the column says so.
    """

    id: UUID
    at: datetime
    actor_type: str
    actor_id: str
    authenticated: bool
    action: str
    entity_type: str
    entity_id: str
    before_state: dict | None
    after_state: dict | None
    reason: str | None


@dataclass(frozen=True)
class CallbackResult:
    """What record_callback did with one delivery."""

    duplicate: bool  # the (biller, event_id) row already existed
    payment: Payment | None  # None: unknown reference
    applied: bool = True  # False: stored, but the payment did not move
    reason: str | None = None  # why it did not move: conflict, amount_mismatch
