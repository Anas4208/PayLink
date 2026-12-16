"""The fee engine: what one biller service costs, and what the agent earns.

The fees are fixed by docs/requirements.md section 3: 2.50 EGP for electricity
and water, 1.5% of the amount with a 1 EGP minimum for mobile top-up, 2 EGP up
to 200 EGP and 4 EGP above for internet, and 0 inside a promotion. US-19 makes
the agent commission 40% of the fee. Ambiguity 10 fixes the money: EGP, two
decimals, round half up.

A rule is one fee_rules row (db/migrations/0001_money_core.sql, plus
effective_from from 0002): kind says which shape params has, promo_start /
promo_end make the fee 0 inside those dates, and effective_from is the day the
row starts applying. Each shape is one FeeStrategy from
docs/design/class-diagram.mmd. When a service has several rows,
select_fee_rule picks the one that prices a payment. Anas's review on 13 Dec,
revised at his second review, settled the order: a promotion must have an end
date, a promotion that covers the day wins first, then the later effective_from,
then the row written most recently, and the lower fee only when two rows were
written at the same instant; the engine logs an anomaly whenever that last
comparison is what decides. fee_rules.service_id is NOT NULL, so a row prices one
service and there is no all-services row to fall back to.

The module is pure. It reads no database, calls no biller, and the date it
judges a promotion against is passed in. Commission is credited only when a
payment completes, which is the payment's business, not this module's:
commission_for() says what the commission would be.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from src.core import audit
from src.core.errors import NotFoundError, ValidationError

__all__ = [
    "AGENT_COMMISSION_RATE",
    "MONEY_QUANTUM",
    "FeeQuote",
    "FeeRule",
    "FeeRuleError",
    "FeeStrategy",
    "FixedFee",
    "PercentageFee",
    "PromotionFee",
    "Tier",
    "TieredFee",
    "commission_for",
    "fee_for_service",
    "quote_fee",
    "round_money",
    "select_fee_rule",
]

MONEY_QUANTUM = Decimal("0.01")  # EGP has two decimals, and no fee is finer
ZERO_FEE = Decimal("0.00")
AGENT_COMMISSION_RATE = Decimal("0.40")  # US-19: 40% of the service fee

logger = logging.getLogger(__name__)


class FeeRuleError(ValueError):
    """A fee_rules row that cannot be priced.

    A configuration fault, not a refusal of a customer's request: nothing a
    customer sends can produce one, so it is a plain ValueError and not a
    CoreError.
    """


def _require_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    return value


def round_money(value: Decimal) -> Decimal:
    """Two decimals, half up. A float here would break the money rule."""
    return _require_decimal(value, "money").quantize(
        MONEY_QUANTUM, rounding=ROUND_HALF_UP
    )


def _money_param(params: Mapping[str, object], name: str) -> Decimal:
    """One money value out of a rule's params.

    The params comments in the migration write money as decimal strings, so a
    JSON number is refused: jsonb would hand it back as a float.
    """
    if name not in params:
        raise FeeRuleError(f"fee rule params need {name!r}, got {dict(params)!r}")
    raw = params[name]
    if isinstance(raw, float):
        raise FeeRuleError(
            f"fee rule params[{name!r}] is a float; money in a rule is a decimal string"
        )
    try:
        return Decimal(str(raw))
    except InvalidOperation:
        raise FeeRuleError(
            f"fee rule params[{name!r}] is not a decimal: {raw!r}"
        ) from None


class FeeStrategy(ABC):
    """One way of pricing a service: an amount in, the fee out."""

    @abstractmethod
    def calculate(self, amount: Decimal) -> Decimal:
        """The fee for one amount, in EGP, two decimals."""


class FixedFee(FeeStrategy):
    """Electricity and water: 2.50 whatever the bill is."""

    def __init__(self, fee: Decimal) -> None:
        self.fee = round_money(fee)

    def calculate(self, amount: Decimal) -> Decimal:
        return self.fee


class PercentageFee(FeeStrategy):
    """Mobile top-up: 1.5% of the amount, never below the minimum."""

    def __init__(self, rate: Decimal, minimum: Decimal) -> None:
        self.rate = _require_decimal(rate, "rate")
        self.minimum = round_money(minimum)

    def calculate(self, amount: Decimal) -> Decimal:
        return max(round_money(amount * self.rate), self.minimum)


@dataclass(frozen=True)
class Tier:
    """One step of a TIERED rule. up_to None is the open top tier."""

    up_to: Decimal | None
    fee: Decimal

    def covers(self, amount: Decimal) -> bool:
        return self.up_to is None or amount <= self.up_to


def _as_tier(entry: Tier | tuple[Decimal | None, Decimal]) -> Tier:
    """Tiers are written as pairs in code and as objects in a rule's params."""
    if isinstance(entry, Tier):
        return entry
    up_to, fee = entry
    return Tier(up_to=up_to, fee=round_money(fee))


class TieredFee(FeeStrategy):
    """Internet: the first tier whose up_to the amount does not exceed."""

    def __init__(self, tiers: Sequence[Tier | tuple[Decimal | None, Decimal]]) -> None:
        self.tiers = tuple(_as_tier(entry) for entry in tiers)

    def calculate(self, amount: Decimal) -> Decimal:
        for tier in self.tiers:
            if tier.covers(amount):
                return round_money(tier.fee)
        raise FeeRuleError(f"no tier covers {amount}")


class PromotionFee(FeeStrategy):
    """Fee 0 between two dates, the wrapped fee outside them.

    The end date is required: a promotion that never ends is refused when the
    rule is built. A missing start means "from the beginning". A rule with no
    promo dates at all is a standing fee, not a promotion, and is never wrapped.
    """

    def __init__(
        self,
        inner: FeeStrategy,
        start: date | None,
        end: date | None,
        today: date | None = None,
    ) -> None:
        self.inner = inner
        self.start = start
        self.end = end
        self.today = today if today is not None else date.today()

    def covers(self, day: date) -> bool:
        if self.start is not None and day < self.start:
            return False
        return self.end is None or day <= self.end

    def calculate(self, amount: Decimal) -> Decimal:
        if self.covers(self.today):
            return ZERO_FEE
        return self.inner.calculate(amount)


@dataclass(frozen=True)
class FeeQuote:
    """What the customer sees before paying: US-09's amount, fee and total."""

    amount: Decimal
    fee: Decimal
    total: Decimal


def _fixed(params: Mapping[str, object]) -> FeeStrategy:
    return FixedFee(_money_param(params, "fee"))


def _percentage_min(params: Mapping[str, object]) -> FeeStrategy:
    return PercentageFee(
        rate=_money_param(params, "rate"), minimum=_money_param(params, "min")
    )


def _tiered(params: Mapping[str, object]) -> FeeStrategy:
    raw = params.get("tiers")
    if not isinstance(raw, (list, tuple)) or not raw:
        raise FeeRuleError(f"tiered fee rule needs a non-empty tiers list: {params!r}")
    tiers = [_parse_tier(entry) for entry in raw]
    if tiers[-1].up_to is not None:
        raise FeeRuleError("the last tier must be open ended (up_to null)")
    return TieredFee(tiers)


def _parse_tier(entry: object) -> Tier:
    if not isinstance(entry, Mapping) or "fee" not in entry:
        raise FeeRuleError(f"a tier needs fee and up_to: {entry!r}")
    up_to = entry.get("up_to")
    return Tier(
        up_to=None if up_to is None else _money_param(entry, "up_to"),
        fee=_money_param(entry, "fee"),
    )


# kind in fee_rules -> the strategy that prices it
_RULE_BUILDERS: dict[str, Callable[[Mapping[str, object]], FeeStrategy]] = {
    "FIXED": _fixed,
    "PERCENTAGE_MIN": _percentage_min,
    "TIERED": _tiered,
}


@dataclass(frozen=True)
class FeeRule:
    """One fee_rules row. kind picks the shape of params.

    service_id names the service the row prices; the column is NOT NULL, so
    every row prices exactly one service. effective_from is the day the row
    starts applying, and it comes from the column of the same name, which 0002
    made NOT NULL: there is no stand-in for it and no fallback to created_at.
    """

    kind: str
    params: Mapping[str, object]
    promo_start: date | None = None
    promo_end: date | None = None
    service_id: str | None = None
    effective_from: date | None = None
    # When the row was written. Two rules can start on the same day - the seeded
    # one and the one an admin writes today - and then the one written later is
    # the later decision, which is what US-24 asks for.
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> FeeRule:
        """A fee_rules row as psycopg returns it. Extra columns are ignored."""
        return cls(
            kind=str(row["kind"]).strip().upper(),
            params=row["params"] or {},
            promo_start=_as_date(row.get("promo_start")),
            promo_end=_as_date(row.get("promo_end")),
            service_id=None if row.get("service_id") is None else str(row["service_id"]),
            effective_from=_as_date(row["effective_from"]),
            created_at=row.get("created_at"),
        )

    @property
    def promotes(self) -> bool:
        return self.promo_start is not None or self.promo_end is not None

    def promo_covers(self, day: date) -> bool:
        """True when this row's promotion covers the day, so its fee is 0.00."""
        if not self.promotes:
            return False
        if self.promo_start is not None and day < self.promo_start:
            return False
        return self.promo_end is None or day <= self.promo_end

    def strategy(self, *, today: date | None = None) -> FeeStrategy:
        """The strategy for this row, with the promotion wrapped around it."""
        if self.promo_start is not None and self.promo_end is None:
            raise FeeRuleError(
                "a promotion must end: set promo_end, or leave both promo dates "
                "empty for a standing fee"
            )
        try:
            build = _RULE_BUILDERS[self.kind]
        except KeyError:
            known = ", ".join(sorted(_RULE_BUILDERS))
            raise FeeRuleError(
                f"unknown fee rule kind {self.kind!r}; known kinds: {known}"
            ) from None
        base = build(self.params)
        if not self.promotes:
            return base
        return PromotionFee(base, self.promo_start, self.promo_end, today=today)


def quote_fee(amount: Decimal, rule: FeeRule, *, today: date | None = None) -> FeeQuote:
    """The amount, the fee and the total for one payment (US-09)."""
    amount = round_money(_require_decimal(amount, "amount"))
    if amount < 0:
        raise ValueError(f"amount cannot be negative: {amount}")
    fee = rule.strategy(today=today).calculate(amount)
    return FeeQuote(amount=amount, fee=fee, total=amount + fee)


def _as_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            pass
    raise FeeRuleError(f"not a date: {value!r}")


def _applicable(
    rules: Sequence[FeeRule], *, service_id: str, day: date
) -> list[FeeRule]:
    """The rows for this service that have started by this day."""
    return [
        rule
        for rule in rules
        if rule.service_id == service_id
        and (rule.effective_from is None or rule.effective_from <= day)
    ]


def _live_promos(rules: Sequence[FeeRule], day: date) -> list[FeeRule]:
    """The rows whose promotion covers the day; empty when no promotion runs."""
    return [rule for rule in rules if rule.promo_covers(day)]


def _newest_start(rules: Sequence[FeeRule]) -> list[FeeRule]:
    """The rows whose effective start is the latest; no date counts as oldest."""
    latest = max(
        (rule.effective_from for rule in rules if rule.effective_from is not None),
        default=None,
    )
    return [rule for rule in rules if rule.effective_from == latest]


def _newest_created(rules: Sequence[FeeRule]) -> list[FeeRule]:
    """The rows written most recently; a row with no created_at never wins."""
    latest = max(
        (rule.created_at for rule in rules if rule.created_at is not None), default=None
    )
    if latest is None:
        return list(rules)
    return [rule for rule in rules if rule.created_at == latest]


def _contents(rule: FeeRule) -> tuple[str, str, str, str, str]:
    """A fixed order over a row's own values, for rows that tie on the fee too."""
    return (
        rule.kind,
        json.dumps(rule.params, sort_keys=True, default=str),
        "" if rule.promo_start is None else rule.promo_start.isoformat(),
        "" if rule.promo_end is None else rule.promo_end.isoformat(),
        "" if rule.service_id is None else rule.service_id,
    )


def _lowest_fee(
    rules: Sequence[FeeRule], *, amount: Decimal, day: date, service_id: str
) -> FeeRule:
    """The cheapest of the rows that tie on the start date, and an anomaly.

    Two rows for one service written at the same instant is a data mistake, so the
    engine charges the lower of the two, which is the one a customer would expect,
    and logs it for whoever owns the fee table. It is the last step of
    select_fee_rule, after the start date and the row's own created_at have had
    their say, so it only decides genuinely simultaneous rows.
    """
    ranked = sorted(
        ((quote_fee(amount, rule, today=day).fee, _contents(rule), rule) for rule in rules),
        key=lambda row: (row[0], row[1]),
    )
    logger.warning(
        "fee rule anomaly: %d rules for service %s start on the same day (%s); "
        "the lower fee decided, the %s rule",
        len(rules),
        service_id,
        ", ".join(rule.kind for _, _, rule in ranked),
        ranked[0][2].kind,
    )
    return ranked[0][2]


def select_fee_rule(
    rules: Sequence[FeeRule],
    *,
    service_id: str,
    amount: Decimal,
    today: date | None = None,
) -> FeeRule:
    """Which of this service's fee_rules rows prices a payment today.

    Four steps, in order: keep the rows for this service that have started,
    prefer a promotion that covers the day, take the latest effective_from among
    what is left, and when several rows still tie, the one written last. Only
    rows written at the same instant are settled by the lower fee, which is the
    data mistake the engine logs an anomaly about: two rules for one service
    starting the same day are normal when an admin changes a fee today (US-24),
    and the newer decision is the one that applies. Rows that tie on the fee as
    well are settled by a fixed order over their contents, so the answer never
    depends on the order they arrive in.

    fee_rules.service_id is NOT NULL, so every candidate is a row for this
    service: there is no all-services row and no specificity fallback.
    """
    day = today if today is not None else date.today()
    candidates = _applicable(rules, service_id=service_id, day=day)
    if not candidates:
        raise FeeRuleError(f"no fee rule covers service {service_id!r} on {day}")
    pool = _live_promos(candidates, day) or candidates
    newest = _newest_start(pool)
    if len(newest) == 1:
        return newest[0]
    written = _newest_created(newest)
    if len(written) == 1:
        return written[0]
    return _lowest_fee(written, amount=amount, day=day, service_id=service_id)


def fee_for_service(
    rules: Sequence[FeeRule],
    *,
    service_id: str,
    amount: Decimal,
    today: date | None = None,
) -> Decimal:
    """The fee for one service, amount and day: select_fee_rule then quote_fee.

    The one lookup the API layer and create_payment need. It prices nothing
    itself, so there is a single place that answers "what does this cost today".
    """
    rule = select_fee_rule(rules, service_id=service_id, amount=amount, today=today)
    return quote_fee(amount, rule, today=today).fee


def commission_for(fee: Decimal) -> Decimal:
    """40% of the service fee, credited to the agent on completion (US-19)."""
    return round_money(_require_decimal(fee, "fee") * AGENT_COMMISSION_RATE)


# --- writing a rule (US-24, FR-24) -------------------------------------------


@dataclass(frozen=True)
class FeeRuleSpec:
    """A rule an admin wants written, before it is a row.

    Deliberately the same shape as the request body and nothing more: the checks
    are the ones FeeRule already makes, so a rule written here is priced by the
    same code that prices a payment and cannot be a rule the engine would refuse
    later at a customer's expense.
    """

    kind: str
    params: Mapping[str, object]
    promo_start: date | None = None
    promo_end: date | None = None
    effective_from: date | None = None


@dataclass(frozen=True)
class FeeRuleRow:
    """One fee_rules row as it was written, with its id."""

    id: UUID
    service_id: UUID
    kind: str
    params: Mapping[str, object]
    promo_start: date | None
    promo_end: date | None
    effective_from: date


def validate_spec(spec: FeeRuleSpec) -> FeeRule:
    """The rule this spec describes, or ValidationError saying why it cannot exist.

    ``FeeRule.strategy`` is the one place that knows what a valid rule is: the
    params of each kind, and that a promotion must end. Running it here means an
    admin hears about a broken rule now, as a 400, instead of a customer hearing
    about it as a failed payment later.
    """
    rule = FeeRule(
        kind=spec.kind.strip().upper(),
        params=spec.params,
        promo_start=spec.promo_start,
        promo_end=spec.promo_end,
        effective_from=spec.effective_from,
    )
    try:
        rule.strategy()
    except FeeRuleError as error:
        raise ValidationError(str(error)) from error
    return rule


def create_rule(
    conn: psycopg.Connection,
    *,
    service_id: UUID,
    spec: FeeRuleSpec,
    actor: audit.Actor,
    reason: str | None = None,
) -> FeeRuleRow:
    """Write one fee_rules row, and the audit row that records who wrote it.

    Raises ValidationError for a rule the engine would refuse, NotFoundError for
    a service that does not exist. Inside the caller's transaction: a rule and the
    service it prices are written together or not at all.
    """
    rule = validate_spec(spec)
    found = conn.execute(
        "SELECT 1 FROM biller_services WHERE id = %s", (service_id,)
    ).fetchone()
    if found is None:
        raise NotFoundError(f"no service {service_id}")
    row = conn.execute(
        """
        INSERT INTO fee_rules (service_id, kind, params, promo_start, promo_end, effective_from)
        VALUES (%s, %s, %s, %s, %s, coalesce(%s, CURRENT_DATE))
        RETURNING id, service_id, kind, params, promo_start, promo_end, effective_from
        """,
        (
            service_id,
            rule.kind,
            Jsonb(dict(rule.params)),
            rule.promo_start,
            rule.promo_end,
            rule.effective_from,
        ),
    ).fetchone()
    written = FeeRuleRow(
        id=row[0],
        service_id=row[1],
        kind=row[2],
        params=row[3],
        promo_start=row[4],
        promo_end=row[5],
        effective_from=row[6],
    )
    audit.record(
        conn,
        actor=actor,
        action="FEE_RULE_CREATED",
        entity_type="FEE_RULE",
        entity_id=written.id,
        after={
            "service_id": str(written.service_id),
            "kind": written.kind,
            "params": dict(written.params),
            "promo_start": None if written.promo_start is None else written.promo_start.isoformat(),
            "promo_end": None if written.promo_end is None else written.promo_end.isoformat(),
            "effective_from": written.effective_from.isoformat(),
        },
        reason=reason,
    )
    return written
