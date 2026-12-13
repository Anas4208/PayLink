"""The fee engine: what one biller service costs, and what the agent earns.

The fees are fixed by docs/requirements.md section 3: 2.50 EGP for electricity
and water, 1.5% of the amount with a 1 EGP minimum for mobile top-up, 2 EGP up
to 200 EGP and 4 EGP above for internet, and 0 inside a promotion. US-19 makes
the agent commission 40% of the fee. Ambiguity 10 fixes the money: EGP, two
decimals, round half up.

The rules are one fee_rules row (db/migrations/0001_money_core.sql): kind says
which shape params has, and promo_start / promo_end make the fee 0 inside those
dates. This module is pure. It reads no database, calls no biller, and the date
it judges a promotion against is passed in.

Commission is only credited when a payment completes. That is the payment's
business, not this module's: commission_for() says what it would be.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MONEY_QUANTUM = Decimal("0.01")
AGENT_COMMISSION_RATE = Decimal("0.40")


class FeeRuleError(ValueError):
    """A fee_rules row that cannot be priced.

    A configuration fault, not a refusal of a customer's request: nothing a
    customer does can produce one, so it is a plain ValueError and not a
    CoreError.
    """


def round_money(value: Decimal) -> Decimal:
    """Two decimals, half up. A float here would break the money rule."""
    if not isinstance(value, Decimal):
        raise TypeError(f"money must be a Decimal, not {type(value).__name__}")
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _param(params: Mapping[str, object], name: str) -> Decimal:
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
    """docs/design/class-diagram.mmd: one fee, calculated from the amount."""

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
        self.rate = rate
        self.minimum = round_money(minimum)

    def calculate(self, amount: Decimal) -> Decimal:
        return max(round_money(amount * self.rate), self.minimum)


class TieredFee(FeeStrategy):
    """Internet: the first tier whose up_to the amount does not exceed."""

    def __init__(self, tiers: Sequence[tuple[Decimal | None, Decimal]]) -> None:
        self.tiers = tuple(tiers)

    def calculate(self, amount: Decimal) -> Decimal:
        for up_to, fee in self.tiers:
            if up_to is None or amount <= up_to:
                return round_money(fee)
        raise FeeRuleError(f"no tier covers {amount}")


class PromotionFee(FeeStrategy):
    """Fee 0 between two dates, the wrapped fee outside them.

    A missing start means "from the beginning", a missing end means "for good";
    a rule with neither is not a promotion and is never wrapped.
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

    def calculate(self, amount: Decimal) -> Decimal:
        if self.start is not None and self.today < self.start:
            return self.inner.calculate(amount)
        if self.end is not None and self.today > self.end:
            return self.inner.calculate(amount)
        return Decimal("0.00")


@dataclass(frozen=True)
class FeeQuote:
    """What the customer sees before paying: US-09's amount, fee and total."""

    amount: Decimal
    fee: Decimal
    total: Decimal


@dataclass(frozen=True)
class FeeRule:
    """One fee_rules row. kind picks the shape of params."""

    kind: str
    params: Mapping[str, object]
    promo_start: date | None = None
    promo_end: date | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> FeeRule:
        """A fee_rules row as psycopg returns it. Extra columns are ignored."""
        return cls(
            kind=str(row["kind"]).strip().upper(),
            params=row["params"] or {},
            promo_start=row.get("promo_start"),
            promo_end=row.get("promo_end"),
        )

    def strategy(self, *, today: date | None = None) -> FeeStrategy:
        """The strategy for this row, with the promotion wrapped around it."""
        if self.kind == "FIXED":
            base: FeeStrategy = FixedFee(_param(self.params, "fee"))
        elif self.kind == "PERCENTAGE_MIN":
            base = PercentageFee(
                rate=_param(self.params, "rate"), minimum=_param(self.params, "min")
            )
        elif self.kind == "TIERED":
            base = TieredFee(_tiers(self.params))
        else:
            raise FeeRuleError(f"unknown fee rule kind {self.kind!r}")
        if self.promo_start is None and self.promo_end is None:
            return base
        return PromotionFee(base, self.promo_start, self.promo_end, today=today)


def _tiers(params: Mapping[str, object]) -> tuple[tuple[Decimal | None, Decimal], ...]:
    raw = params.get("tiers")
    if not isinstance(raw, (list, tuple)) or not raw:
        raise FeeRuleError(f"tiered fee rule needs a non-empty tiers list: {params!r}")
    tiers: list[tuple[Decimal | None, Decimal]] = []
    for entry in raw:
        if not isinstance(entry, Mapping) or "fee" not in entry:
            raise FeeRuleError(f"a tier needs fee and up_to: {entry!r}")
        up_to = entry.get("up_to")
        fee = _param(entry, "fee")
        tiers.append((None if up_to is None else _param(entry, "up_to"), fee))
    if tiers[-1][0] is not None:
        raise FeeRuleError("the last tier must be open ended (up_to null)")
    return tuple(tiers)


def quote_fee(
    amount: Decimal, rule: FeeRule, *, today: date | None = None
) -> FeeQuote:
    """The amount, the fee and the total for one payment (US-09)."""
    if not isinstance(amount, Decimal):
        raise TypeError(f"amount must be a Decimal, not {type(amount).__name__}")
    if amount < 0:
        raise ValueError(f"amount cannot be negative: {amount}")
    amount = round_money(amount)
    fee = rule.strategy(today=today).calculate(amount)
    return FeeQuote(amount=amount, fee=fee, total=amount + fee)


def commission_for(fee: Decimal) -> Decimal:
    """40% of the service fee, credited to the agent on completion (US-19)."""
    return round_money(fee * AGENT_COMMISSION_RATE)
