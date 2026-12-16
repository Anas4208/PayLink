"""The wire shapes: what a client sends and what it gets back.

Money crosses this boundary as an exact Decimal and nothing else. JSON numbers
arrive in Python as floats, and a float has already lost the value by the time a
validator sees it, so a float is refused outright: money is sent as a decimal
string ("250.00") and comes back as one. The response models keep the value a
Decimal and only render it at the edge, so no route ever hands a float around.

Everything here is a shape and a check on the shape. Which service function to
call, and what it is allowed to do, belongs to the routers.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    WithJsonSchema,
)

from src.billers.models import BillerOutcome
from src.core.fees import AGENT_COMMISSION_RATE
from src.core.types import CURRENCY, PaymentState, RefundStatus, VerificationLevel
from src.notifications.models import ChannelKind, DeliveryStatus, Template

MONEY_QUANTUM = Decimal("0.01")
MAX_ACCOUNT_LENGTH = 64
MAX_REASON_LENGTH = 500


def _refuse_float(value: object) -> object:
    """A JSON float is not money: the exact value is gone before validation.

    ``isinstance(True, int)`` is true in Python, so a boolean is refused too.
    """
    if isinstance(value, float):
        raise ValueError(
            'money is an exact decimal: send it as a string such as "250.00", never a JSON float'
        )
    if isinstance(value, bool):
        raise ValueError("a boolean is not money")
    return value


def _render_money(value: Decimal) -> str:
    """Two decimals, always, so "0" and "0.00" never both appear on the wire."""
    return format(value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP), "f")


Money = Annotated[
    Decimal,
    BeforeValidator(_refuse_float),
    Field(max_digits=12, decimal_places=2),
    PlainSerializer(_render_money, return_type=str, when_used="json"),
    # pydantic would otherwise describe a Decimal as "number or string", which
    # would invite the float this type exists to refuse. The schema says string.
    WithJsonSchema(
        {
            "type": "string",
            "examples": ["250.00"],
            "description": (
                "An exact EGP amount with two decimals, as a string. A JSON number "
                "is refused: a float has already lost the value."
            ),
        }
    ),
]
"""An exact EGP amount: Decimal in the code, a two-decimal string on the wire."""

PositiveMoney = Annotated[Money, Field(gt=0)]
NonNegativeMoney = Annotated[Money, Field(ge=0)]
"""Zero is a real amount: a promoted payment has a 0.00 fee."""


# --- accounts ---------------------------------------------------------------

PHONE_PATTERN = r"^\+[1-9][0-9]{7,14}$"
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256


class RegisterIn(BaseModel):
    """A new customer: one phone number and one password, nothing else."""

    model_config = ConfigDict(extra="forbid")

    phone: str = Field(pattern=PHONE_PATTERN)
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class CustomerOut(BaseModel):
    """One customer, without the password hash: it never leaves the core."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    phone: str
    level: VerificationLevel
    blocked: bool
    """Support has blocked this account until somebody unblocks it (FR-21)."""

    blocked_until: datetime | None
    """A rule blocked this account until this moment, and it lifts by itself.

    The velocity rule blocks an account for ten minutes (FR-19). The two columns
    are separate because they end differently: this one passes, ``blocked`` stays
    until a person clears it. A payment is refused while either is in force.
    """

    created_at: datetime
    wallet_id: UUID
    """The wallet the money lives in, so register then top up needs no psql."""


class SignInIn(BaseModel):
    """The credentials a sign-in checks."""

    model_config = ConfigDict(extra="forbid")

    phone: str = Field(pattern=PHONE_PATTERN)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class SessionOut(BaseModel):
    """What a correct password earns, and what it does not.

    ``token`` is always null: this app has no session scheme yet, so the answer
    says so instead of handing back a string that means nothing.
    """

    customer_id: UUID
    level: VerificationLevel
    wallet_id: UUID
    token: str | None = None
    token_note: str = (
        "no session token: this API has no authentication scheme yet, so a caller "
        "must be trusted by the network it comes from (docs/api-gaps.md, gap 1)"
    )


class LevelIn(BaseModel):
    """A verification level change, with the reason an operator would give."""

    model_config = ConfigDict(extra="forbid")

    level: Literal["BASIC", "VERIFIED"]
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)
    actor_id: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Who is making the change, as the caller states it. Recorded on the "
            "audit row; not authenticated (gap 1)."
        ),
    )


# --- payments ---------------------------------------------------------------


class CreatePaymentIn(BaseModel):
    """One payment request. The idempotency key travels in a header, not here."""

    model_config = ConfigDict(extra="forbid")

    customer_id: UUID
    service_id: UUID
    account: str = Field(min_length=1, max_length=MAX_ACCOUNT_LENGTH)
    amount: PositiveMoney
    agent_id: UUID | None = None
    deadline_seconds: float | None = Field(default=None, gt=0, le=60)


class PaymentOut(BaseModel):
    """One payment row, as the API shows it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    reference: str
    state: PaymentState
    customer_id: UUID
    agent_id: UUID | None
    service_id: UUID
    account: str
    amount: Money
    fee: Money
    total: Money
    currency: str = CURRENCY
    biller_reference: str | None
    error_code: str | None
    error_message: str | None
    next_check_at: datetime | None
    check_attempts: int
    created_at: datetime
    updated_at: datetime


class QuoteIn(BaseModel):
    """What a bill would cost: one service and one amount, nothing else."""

    model_config = ConfigDict(extra="forbid")

    service_id: UUID
    amount: PositiveMoney


class QuoteOut(BaseModel):
    """The price before the payment, from the same engine the payment uses."""

    service_id: UUID
    amount: Money
    fee: Money
    total: Money
    currency: str = CURRENCY
    rule_kind: str


class CreatedPaymentOut(BaseModel):
    """The create result: the payment, and whether the key had been used already."""

    payment: PaymentOut
    replayed: bool


class PaymentEventOut(BaseModel):
    """One state change and why."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    payment_id: UUID
    from_state: PaymentState | None
    to_state: PaymentState
    reason: str
    at: datetime


class RefundIn(BaseModel):
    """A refund request. ``approved_by`` is what turns a request into a credit."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)
    amount: PositiveMoney | None = None
    approved_by: UUID | None = None


class RefundOut(BaseModel):
    """One refunds row."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    payment_id: UUID
    amount: Money
    status: RefundStatus
    reason: str
    approved_by: UUID | None
    requested_at: datetime
    decided_at: datetime | None


class RefundApproveIn(BaseModel):
    """Approving a REQUESTED refund: who approved it, and why if they said.

    ``approved_by`` is an admin_users id, the same claim a refund body carries
    today: nothing authenticates a caller yet (docs/api-gaps.md, gap 1).
    """

    model_config = ConfigDict(extra="forbid")

    approved_by: UUID
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


# --- the state machine's own steps (support tooling) ------------------------


class RejectIn(BaseModel):
    """Refuse a payment before any money moved: INITIATED -> REJECTED."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)
    error_code: str | None = Field(default=None, max_length=64)


class ReleaseIn(BaseModel):
    """Give a held payment back: SENT_TO_BILLER or UNKNOWN -> FAILED -> REFUNDED."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)
    error_code: str | None = Field(default=None, max_length=64)


class OutcomeIn(BaseModel):
    """What a biller said about a payment, for a result that arrived off-band."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["ACCEPTED", "PENDING", "REJECTED", "NOT_FOUND"]
    amount: PositiveMoney
    biller_reference: str | None = Field(default=None, max_length=128)
    error_code: str | None = Field(default=None, max_length=64)
    error_message: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


# --- wallets and fees -------------------------------------------------------


class WalletOut(BaseModel):
    """Available, held and total, summed from the ledger."""

    wallet_id: UUID
    available: Money
    held: Money
    total: Money
    currency: str = CURRENCY


class TopUpIn(BaseModel):
    """A top-up: by card, or in cash at an agent's terminal (US-04, US-05)."""

    model_config = ConfigDict(extra="forbid")

    amount: PositiveMoney
    method: Literal["CARD", "AGENT_CASH"] = "CARD"
    agent_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


class LedgerEntryOut(BaseModel):
    """One ledger row: a signed amount in one bucket, with the reason for it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    entry_type: str
    bucket: str
    amount: Money
    reason: str
    payment_id: UUID | None
    created_at: datetime


class CommissionOut(BaseModel):
    """What an agent earns on one fee (US-19)."""

    fee: Money
    commission: Money
    rate: Decimal = AGENT_COMMISSION_RATE


# --- billers ----------------------------------------------------------------


class ServiceOut(BaseModel):
    """One service a biller sells: what it is, what it needs, what it accepts."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    min_amount: Money
    max_amount: Money
    required_fields: list[dict] = Field(default_factory=list)


class BillerOut(BaseModel):
    """One biller, everything it sells, and whether the app can pay it.

    ``adapter`` is false for a billers row nobody wrote an adapter for: the row is
    real, it is listed, and a payment to it would fail, so the answer says which.
    """

    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    protocol: str
    services: list[ServiceOut] = Field(default_factory=list)
    adapter: bool


class InquiryIn(BaseModel):
    """Ask a biller what is owed for one account."""

    model_config = ConfigDict(extra="forbid")

    account: str = Field(min_length=1, max_length=MAX_ACCOUNT_LENGTH)
    amount: PositiveMoney | None = None


class BillOut(BaseModel):
    """A bill, or the statement that this service has none (US-09)."""

    model_config = ConfigDict(from_attributes=True)

    biller: str
    account: str
    amount: Money | None
    currency: str = CURRENCY
    customer_name: str | None = None
    due_date: str | None = None
    note: str | None = None


class BillerStatusOut(BaseModel):
    """What the biller says about one of our references, asked directly."""

    biller: str
    reference: str
    outcome: BillerOutcome
    amount: Money
    biller_reference: str | None = None
    error_code: str | None = None
    error_message: str | None = None


# --- reconciliation ---------------------------------------------------------


class DuePaymentOut(BaseModel):
    """A payment whose next re-query is due."""

    model_config = ConfigDict(from_attributes=True)

    reference: str
    state: PaymentState
    service_id: UUID
    next_check_at: datetime | None
    check_attempts: int


class PollIn(BaseModel):
    """How many due payments one pass may touch."""

    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=100, ge=1, le=500)


class PollSummaryOut(BaseModel):
    """What one reconciliation pass did."""

    model_config = ConfigDict(from_attributes=True)

    checked: int
    completed: int
    failed: int
    still_waiting: int
    gave_up: int
    report: str


# --- notifications ----------------------------------------------------------


class DeliveryOut(BaseModel):
    """One message and what happened to it."""

    template: Template
    channel: ChannelKind
    to: str
    status: DeliveryStatus
    attempts: int
    last_error: str | None
    reference: str | None
    body: str
    at: datetime


# --- admin: the catalogue, the fees and the limits (FR-6, US-07, US-24) -----
#
# Every write below carries an `actor_id` because FR-25 wants the "who" on every
# admin action. It is the id the caller says it is: there is no authentication
# (docs/api-gaps.md, gap 1), and the audit row it produces records
# `authenticated: false` rather than implying more than the API can prove.


class AdminActionIn(BaseModel):
    """Who asked for this change, and why. Every admin write extends this."""

    model_config = ConfigDict(extra="forbid")

    actor_id: str = Field(
        min_length=1,
        max_length=200,
        description=(
            "Who is making the change, as the caller states it. Recorded on the "
            "audit row; not authenticated (gap 1)."
        ),
    )
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


BILLER_CODE_PATTERN = r"^[A-Z][A-Z0-9_]{1,15}$"
BillerProtocol = Literal["REST_JSON", "SOAP_XML", "REST_ASYNC", "FILE_CSV"]
FeeRuleKind = Literal["FIXED", "PERCENTAGE_MIN", "TIERED"]


class BillerIn(AdminActionIn):
    """A biller an admin is adding (US-07)."""

    code: str = Field(
        pattern=BILLER_CODE_PATTERN,
        description=(
            "The code the adapters and the catalogue know it by: uppercase letters, "
            "digits and underscores, for example ACME_UTILITIES."
        ),
    )
    name: str = Field(min_length=1, max_length=100)
    protocol: BillerProtocol


class BillerPatchIn(AdminActionIn):
    """A change to a biller. ``active`` is not here: disabling is its own action."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    protocol: BillerProtocol | None = None


class DisableIn(AdminActionIn):
    """Switching a biller or a service off. The reason is what an auditor reads."""


class EnableIn(AdminActionIn):
    """Switching a biller or a service back on (US-07).

    Its own body and its own route rather than ``active`` on a PATCH, so the audit
    log says which of the two happened - the same reason disabling is its own.
    """


class BlockIn(AdminActionIn):
    """Support blocking a customer account (FR-21, US-23).

    Blocking is indefinite until somebody unblocks it, which is what support's
    block is for: an account under review stays stopped until a person says
    otherwise. The timed block a customer can wait out is the velocity rule's,
    and it is not something a caller sets here.
    """


class UnblockIn(AdminActionIn):
    """Support letting a blocked account pay again (FR-21, US-23).

    Its own route and its own body rather than ``blocked: false`` on a PATCH, so
    the audit log says which of the two happened - the same reason disabling and
    enabling a biller are separate routes.
    """


class AgentIn(AdminActionIn):
    """A new agent: the name and the phone number its commission is paid against."""

    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(pattern=PHONE_PATTERN)


class AgentOut(BaseModel):
    """One agents row, and the AGENT wallet its commission lands in (US-19)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    phone: str
    active: bool
    wallet_id: UUID


class FeeRuleIn(BaseModel):
    """One fee rule: the kind picks the shape of ``params`` (see 0001's comments)."""

    model_config = ConfigDict(extra="forbid")

    kind: FeeRuleKind
    params: dict
    promo_start: date | None = None
    promo_end: date | None = None
    effective_from: date | None = None


class FeeRuleCreateIn(FeeRuleIn):
    """A fee rule an admin is writing, with who is writing it."""

    actor_id: str = Field(min_length=1, max_length=200)
    reason: str | None = Field(default=None, max_length=MAX_REASON_LENGTH)


class ServiceIn(AdminActionIn):
    """A service an admin is adding, with the fee rule that prices it.

    The rule is not optional. A service with no rule refuses every payment to it
    (0002 refuses to migrate on one, and the core refuses to price one), so a
    service arrives priced or it does not arrive.
    """

    name: str = Field(min_length=1, max_length=100)
    min_amount: PositiveMoney
    max_amount: PositiveMoney
    required_fields: list[dict] = Field(default_factory=list)
    fee_rule: FeeRuleIn


class ServicePatchIn(AdminActionIn):
    """A change to a service's name, range or input fields."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    min_amount: Money | None = None
    max_amount: Money | None = None
    required_fields: list[dict] | None = None


class LimitsIn(AdminActionIn):
    """New limits for one verification level (US-24)."""

    single_payment_limit: PositiveMoney
    daily_limit: PositiveMoney


class BillerAdminOut(BaseModel):
    """A biller as an admin sees it, including the ones switched off."""

    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    protocol: str
    active: bool


class ServiceAdminOut(BaseModel):
    """A service as an admin sees it, including the ones switched off."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    biller_code: str
    name: str
    min_amount: Money
    max_amount: Money
    required_fields: list[dict] = Field(default_factory=list)
    active: bool


class FeeRuleOut(BaseModel):
    """A fee rule as it was written."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    service_id: UUID
    kind: str
    params: dict
    promo_start: date | None
    promo_end: date | None
    effective_from: date


class LimitsOut(BaseModel):
    """One level's two limits."""

    level: str
    single_payment_limit: Money
    daily_limit: Money


class AuditOut(BaseModel):
    """One audit row: what happened, who claimed to do it, and why."""

    model_config = ConfigDict(from_attributes=True)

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
