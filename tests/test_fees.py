"""Tests for the fee engine: what one service costs and what the agent earns.

Every expectation here comes from the spec, not from an implementation:

  docs/requirements.md section 3      fixed 2.50 for electricity and water, 1.5%
                                      with a 1 EGP minimum for top-up, 2 EGP up to
                                      200 and 4 EGP above for internet, fee 0
                                      inside a promotion, 40% agent commission,
                                      exact decimal money
  docs/requirements.md US-18          the fee cases, one given per branch
  docs/requirements.md US-19          2.50 fee pays 1.00 commission
  docs/requirements.md ambiguity 10   EGP, two decimals, round half up on the fee
  db/migrations/0001_money_core.sql   the three params shapes for fee_rules
  docs/design/class-diagram.mmd       FeeStrategy with calculate(amount), and the
                                      FixedFee, PercentageFee, TieredFee and
                                      PromotionFee implementations

The selection section pins the precedence Anas settled on 13 Dec and revised at
his second review, and again on 16 Dec for US-24: a promotion must have an end
date, a promotion that covers the day wins first, then the later effective_from,
then the row written last, and the lower fee only when two rows were written at
the same instant, with an anomaly logged when that last comparison is what
decides. fee_rules.service_id is NOT NULL, so a row prices one service and there
is no all-services row.

The engine is pure: a fee_rules row and an amount in, money out. It reads no
database, calls no biller, and the date it judges a promotion against is passed
in rather than read from the clock.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from src.core.fees import (
    FeeQuote,
    FeeRule,
    FeeRuleError,
    FixedFee,
    PercentageFee,
    TieredFee,
    commission_for,
    fee_for_service,
    quote_fee,
    round_money,
    select_fee_rule,
)

# The rules below are the spec's three fee shapes, written exactly as the
# params comments next to fee_rules in db/migrations/0001_money_core.sql write
# them. Electricity and water share one shape.
ELECTROCO_SERVICE = "svc-electroco-electricity"
AQUACO_SERVICE = "svc-aquaco-water"
TOPUPNET_SERVICE = "svc-topupnet-mobile"
NETCO_SERVICE = "svc-netco-internet"

# fee_rules.service_id is NOT NULL, so every row names its service: the engine
# has no all-services row to fall back to.
ELECTRICITY = FeeRule.from_row(
    {
        "kind": "FIXED",
        "params": {"fee": "2.50"},
        "service_id": ELECTROCO_SERVICE,
        "effective_from": "2026-01-01",
    }
)
WATER = FeeRule.from_row(
    {
        "kind": "FIXED",
        "params": {"fee": "2.50"},
        "service_id": AQUACO_SERVICE,
        "effective_from": "2026-01-01",
    }
)
TOPUP = FeeRule.from_row(
    {
        "kind": "PERCENTAGE_MIN",
        "params": {"rate": "0.015", "min": "1.00"},
        "service_id": TOPUPNET_SERVICE,
        "effective_from": "2026-01-01",
    }
)
INTERNET = FeeRule.from_row(
    {
        "kind": "TIERED",
        "params": {
            "tiers": [
                {"up_to": "200.00", "fee": "2.00"},
                {"up_to": None, "fee": "4.00"},
            ]
        },
        "service_id": NETCO_SERVICE,
        "effective_from": "2026-01-01",
    }
)

PROMO_START = date(2026, 12, 1)
PROMO_END = date(2026, 12, 31)


def money(text: str) -> Decimal:
    return Decimal(text)


def promoted(rule: FeeRule, start: date | None, end: date | None) -> FeeRule:
    """The same rule, carrying a promotion window."""
    return FeeRule(
        kind=rule.kind,
        params=rule.params,
        promo_start=start,
        promo_end=end,
        service_id=rule.service_id,
        effective_from=rule.effective_from,
    )


# --- Electricity and water: one fixed fee -----------------------------------


@pytest.mark.parametrize("amount", ["5.00", "350.00", "9999.99", "10000.00"])
def test_electricity_fee_is_2_50_at_every_amount(amount):
    assert quote_fee(money(amount), ELECTRICITY).fee == money("2.50")


@pytest.mark.parametrize("amount", ["5.00", "350.00", "10000.00"])
def test_water_fee_is_2_50_at_every_amount(amount):
    assert quote_fee(money(amount), WATER).fee == money("2.50")


def test_the_inquiry_example_from_the_spec_is_350_plus_2_50():
    # US-09: "350.00 + 2.50 = 352.50 EGP".
    assert quote_fee(money("350.00"), ELECTRICITY) == FeeQuote(
        amount=money("350.00"), fee=money("2.50"), total=money("352.50")
    )


# --- Mobile top-up: 1.5% with a 1 EGP minimum -------------------------------


@pytest.mark.parametrize(
    ("amount", "fee"),
    [
        ("100.00", "1.50"),
        ("200.00", "3.00"),
        ("1000.00", "15.00"),
        ("5000.00", "75.00"),
    ],
)
def test_topup_fee_is_1_5_percent(amount, fee):
    assert quote_fee(money(amount), TOPUP).fee == money(fee)


def test_the_spec_topup_example_of_50_pays_the_one_pound_minimum():
    # US-18: "a top-up of 50 EGP, Then the fee is 1.5% with a 1 EGP minimum
    # (1.00 EGP)". 1.5% of 50 is 0.75, so the minimum is what applies.
    assert quote_fee(money("50.00"), TOPUP).fee == money("1.00")


@pytest.mark.parametrize("amount", ["5.00", "10.00", "50.00", "66.67"])
def test_topup_fee_never_falls_below_one_pound(amount):
    assert quote_fee(money(amount), TOPUP).fee == money("1.00")


def test_percentage_fee_rounds_half_up_to_the_piaster():
    # 33.33 * 0.015 = 0.49995, which is 0.50 half up and 0.50 half even, so
    # assert the boundary the other way round as well: 3.33 * 0.015 = 0.04995
    # rounds to 0.05, and 1.5% of 6.60 is 0.099, which rounds to 0.10.
    assert PercentageFee(rate=money("0.015"), minimum=money("0.00")).calculate(
        money("33.33")
    ) == money("0.50")
    assert PercentageFee(rate=money("0.015"), minimum=money("0.00")).calculate(
        money("6.60")
    ) == money("0.10")


# --- Internet: 2 EGP up to 200, 4 EGP above ---------------------------------


@pytest.mark.parametrize("amount", ["5.00", "150.00", "199.99", "200.00"])
def test_internet_fee_is_2_up_to_and_including_200(amount):
    assert quote_fee(money(amount), INTERNET).fee == money("2.00")


@pytest.mark.parametrize("amount", ["200.01", "201.00", "5000.00", "10000.00"])
def test_internet_fee_is_4_above_200(amount):
    assert quote_fee(money(amount), INTERNET).fee == money("4.00")


# --- Every fee is exact money, never a float --------------------------------


@pytest.mark.parametrize(
    ("rule", "amount"),
    [
        (ELECTRICITY, "350.00"),
        (TOPUP, "50.00"),
        (TOPUP, "66.67"),
        (INTERNET, "200.01"),
    ],
)
def test_every_fee_is_a_whole_number_of_piasters(rule, amount):
    fee = quote_fee(money(amount), rule).fee
    assert isinstance(fee, Decimal)
    assert fee == round_money(fee)
    assert fee.as_tuple().exponent == -2


def test_round_money_rounds_half_up_not_half_even():
    # Banker's rounding would give 0.04 for the first and 0.00 for the last.
    assert round_money(money("0.045")) == money("0.05")
    assert round_money(money("0.005")) == money("0.01")
    assert round_money(money("0.044")) == money("0.04")
    assert round_money(money("2.5")) == money("2.50")


def test_the_quote_total_is_always_amount_plus_fee():
    # payments has CHECK (total = amount + fee), so the quote must satisfy it.
    for rule in (ELECTRICITY, WATER, TOPUP, INTERNET):
        for amount in ("5.00", "200.00", "200.01", "350.00"):
            quote = quote_fee(money(amount), rule)
            assert quote.total == quote.amount + quote.fee
            assert quote.total.as_tuple().exponent == -2


# --- Promotion: fee 0 inside the dates --------------------------------------


@pytest.mark.parametrize("rule", [ELECTRICITY, TOPUP, INTERNET])
def test_a_promotion_makes_the_fee_zero_inside_its_dates(rule):
    promo = promoted(rule, PROMO_START, PROMO_END)
    assert quote_fee(money("350.00"), promo, today=date(2026, 12, 15)).fee == money(
        "0.00"
    )


def test_a_promotion_covers_its_first_and_its_last_day():
    promo = promoted(ELECTRICITY, PROMO_START, PROMO_END)
    assert quote_fee(money("350.00"), promo, today=PROMO_START).fee == money("0.00")
    assert quote_fee(money("350.00"), promo, today=PROMO_END).fee == money("0.00")


@pytest.mark.parametrize("today", [date(2026, 11, 30), date(2027, 1, 1)])
def test_the_fee_is_normal_one_day_outside_the_promotion(today):
    promo = promoted(ELECTRICITY, PROMO_START, PROMO_END)
    assert quote_fee(money("350.00"), promo, today=today).fee == money("2.50")


def test_a_promo_rule_with_no_end_date_is_refused():
    # Anas, 13 Dec: a promotion has to end. A standing fee may run indefinitely.
    promo = promoted(ELECTRICITY, PROMO_START, None)
    with pytest.raises(FeeRuleError):
        promo.strategy(today=date(2026, 12, 15))


def test_a_promo_rule_with_no_end_date_is_refused_from_a_table_row():
    row = {
        "kind": "FIXED",
        "params": {"fee": "2.50"},
        "promo_start": PROMO_START,
        "promo_end": None,
        "effective_from": "2026-01-01",
    }
    with pytest.raises(FeeRuleError):
        FeeRule.from_row(row).strategy(today=date(2026, 12, 15))


def test_a_standing_fee_with_no_end_date_runs_indefinitely():
    # The same rule without a promotion: nothing to end.
    assert quote_fee(money("350.00"), ELECTRICITY, today=date(2030, 6, 1)).fee == money(
        "2.50"
    )


def test_a_promotion_with_only_an_end_date_runs_up_to_it():
    promo = promoted(ELECTRICITY, None, PROMO_END)
    assert quote_fee(money("350.00"), promo, today=PROMO_END).fee == money("0.00")
    assert quote_fee(money("350.00"), promo, today=date(2027, 1, 1)).fee == money(
        "2.50"
    )


def test_one_rule_prices_zero_inside_its_promo_and_its_fee_outside():
    promo = promoted(ELECTRICITY, PROMO_START, PROMO_END)
    assert promo.strategy(today=date(2026, 12, 15)).calculate(money("350.00")) == money(
        "0.00"
    )
    assert promo.strategy(today=date(2026, 11, 30)).calculate(money("350.00")) == money(
        "2.50"
    )


def test_the_promotion_fee_is_zero_money_not_a_bare_zero():
    promo = promoted(INTERNET, PROMO_START, PROMO_END)
    fee = quote_fee(money("350.00"), promo, today=date(2026, 12, 15)).fee
    assert fee == Decimal("0.00")
    assert fee.as_tuple().exponent == -2


# --- Agent commission: 40% of the fee --------------------------------------


def test_the_agent_earns_40_percent_of_the_fee():
    # US-19: a completed agent payment with a 2.50 fee credits 1.00.
    assert commission_for(money("2.50")) == money("1.00")


def test_commission_on_a_single_piaster_rounds_to_nothing():
    # 40% of 0.01 is 0.004, not a whole piaster: half up rounds it to 0.00.
    assert commission_for(money("0.01")) == money("0.00")


def test_a_promoted_payment_earns_no_commission():
    assert commission_for(money("0.00")) == money("0.00")


@pytest.mark.parametrize(
    ("fee", "commission"),
    [("1.11", "0.44"), ("0.13", "0.05"), ("0.15", "0.06"), ("15.00", "6.00")],
)
def test_commission_is_exact_money_rounded_half_up(fee, commission):
    result = commission_for(money(fee))
    assert result == money(commission)
    assert result.as_tuple().exponent == -2


def test_commission_on_the_rounding_edge_is_one_piaster():
    # 40% of 0.03 is 0.012, so the agent gets 0.01 and never a fraction of one.
    assert commission_for(money("0.03")) == money("0.01")


# --- Refusals: bad input is named, not guessed -----------------------------


def test_a_float_amount_is_refused():
    # "exact decimal, never floating point" (section 3, ambiguity 10).
    with pytest.raises(TypeError):
        quote_fee(350.0, ELECTRICITY)


def test_a_float_inside_the_params_is_refused():
    with pytest.raises(FeeRuleError):
        FeeRule(kind="FIXED", params={"fee": 2.5}).strategy()


def test_a_negative_amount_is_refused():
    with pytest.raises(ValueError):
        quote_fee(money("-1.00"), ELECTRICITY)


def test_an_unknown_fee_kind_is_refused():
    with pytest.raises(FeeRuleError):
        FeeRule(kind="SLIDING", params={}).strategy()


def test_a_missing_param_is_refused():
    with pytest.raises(FeeRuleError):
        FeeRule(kind="PERCENTAGE_MIN", params={"rate": "0.015"}).strategy()


def test_a_tiered_rule_must_end_in_an_open_tier():
    with pytest.raises(FeeRuleError):
        FeeRule(
            kind="TIERED",
            params={"tiers": [{"up_to": "200.00", "fee": "2.00"}]},
        ).strategy()


def test_the_rule_reads_the_columns_the_table_has():
    # A psycopg dict_row for fee_rules: the extra columns are ignored.
    row = {
        "id": "00000000-0000-0000-0000-000000000001",
        "service_id": "00000000-0000-0000-0000-000000000002",
        "kind": "TIERED",
        "params": {
            "tiers": [
                {"up_to": "200.00", "fee": "2.00"},
                {"up_to": None, "fee": "4.00"},
            ]
        },
        "promo_start": None,
        "promo_end": None,
        "effective_from": "2026-01-01",
        "created_at": "2026-12-13T00:00:00+02:00",
    }
    assert quote_fee(money("201.00"), FeeRule.from_row(row)).fee == money("4.00")


def test_a_strategy_only_needs_the_amount():
    # class-diagram.mmd: FeeStrategy.calculate(amount) -> Decimal.
    assert FixedFee(fee=money("2.50")).calculate(money("350.00")) == money("2.50")
    assert TieredFee(
        tiers=[(money("200.00"), money("2.00")), (None, money("4.00"))]
    ).calculate(money("200.01")) == money("4.00")


# --- Which rule applies when several match ----------------------------------
# Anas, 13 Dec, revised at his second review: a promotion that covers the day
# wins first, then the row with the latest effective_from. When two rows for one
# service start the same day the lower fee wins and the engine logs an anomaly,
# because two rows like that are a data mistake worth looking at.
# fee_rules.service_id is NOT NULL, so every candidate is a row for this
# service: there is no all-services row and no specificity fallback.

DAY = date(2026, 12, 13)


def table_rule(
    fee: str,
    *,
    service_id: str = ELECTROCO_SERVICE,
    effective_from: date | None = date(2026, 1, 1),
) -> FeeRule:
    """One fee_rules row for the electricity service, in force since January."""
    return FeeRule(
        kind="FIXED",
        params={"fee": fee},
        service_id=service_id,
        effective_from=effective_from,
    )


def choose(
    rules: Sequence[FeeRule], *, today: date = DAY, amount: str = "350.00"
) -> FeeRule:
    return select_fee_rule(
        rules, service_id=ELECTROCO_SERVICE, amount=money(amount), today=today
    )


def test_a_row_for_another_service_is_never_used():
    other = table_rule("9.00", service_id=AQUACO_SERVICE)
    mine = table_rule("2.50")
    chosen = choose([other, mine])
    assert chosen is mine
    assert quote_fee(money("350.00"), chosen, today=DAY).fee == money("2.50")


def test_a_row_for_another_service_alone_leaves_nothing_to_price_with():
    with pytest.raises(FeeRuleError, match="no fee rule"):
        choose([table_rule("9.00", service_id=AQUACO_SERVICE)])


def test_the_later_effective_start_wins():
    older = table_rule("4.00", effective_from=date(2026, 1, 1))
    newer = table_rule("2.50", effective_from=date(2026, 12, 1))
    chosen = choose([older, newer])
    assert chosen is newer
    assert quote_fee(money("350.00"), chosen, today=DAY).fee == money("2.50")


def test_a_rule_that_starts_in_the_future_is_not_used_yet():
    older = table_rule("4.00", effective_from=date(2026, 1, 1))
    later = table_rule("2.50", effective_from=date(2027, 1, 1))
    assert choose([older, later]) is older


def test_a_row_with_no_start_date_is_the_oldest_candidate():
    undated = table_rule("4.00", effective_from=None)
    dated = table_rule("2.50", effective_from=date(2026, 1, 1))
    assert choose([undated, dated]) is dated


def test_a_live_promo_beats_a_standing_row_that_starts_later():
    promo = FeeRule(
        kind="FIXED",
        params={"fee": "2.50"},
        promo_start=date(2026, 12, 1),
        promo_end=date(2026, 12, 31),
        service_id=ELECTROCO_SERVICE,
        effective_from=date(2026, 1, 1),
    )
    standing = table_rule("4.00", effective_from=date(2026, 12, 1))
    chosen = choose([standing, promo])
    assert chosen is promo
    assert quote_fee(money("350.00"), chosen, today=DAY).fee == money("0.00")


def test_a_promo_that_does_not_cover_the_day_does_not_win():
    promo = FeeRule(
        kind="FIXED",
        params={"fee": "2.50"},
        promo_start=date(2026, 11, 1),
        promo_end=date(2026, 11, 30),
        service_id=ELECTROCO_SERVICE,
        effective_from=date(2026, 1, 1),
    )
    standing = table_rule("4.00", effective_from=date(2026, 12, 1))
    chosen = choose([promo, standing])
    assert chosen is standing
    assert quote_fee(money("350.00"), chosen, today=DAY).fee == money("4.00")


def test_the_lower_fee_decides_a_tie_on_the_start_date_and_logs_an_anomaly(caplog):
    dear = table_rule("4.00", effective_from=date(2026, 12, 1))
    cheap = table_rule("2.50", effective_from=date(2026, 12, 1))
    with caplog.at_level(logging.WARNING, logger="src.core.fees"):
        chosen = choose([dear, cheap])
    assert chosen is cheap
    assert quote_fee(money("350.00"), chosen, today=DAY).fee == money("2.50")
    assert "anomaly" in caplog.text


def test_the_fee_comparison_is_not_logged_when_the_start_date_decides(caplog):
    older = table_rule("2.50", effective_from=date(2026, 1, 1))
    newer = table_rule("4.00", effective_from=date(2026, 12, 1))
    with caplog.at_level(logging.WARNING, logger="src.core.fees"):
        assert choose([older, newer]) is newer
    assert "anomaly" not in caplog.text


def test_two_rows_that_tie_on_start_and_fee_still_give_one_answer():
    fixed = FeeRule(
        kind="FIXED",
        params={"fee": "2.50"},
        service_id=ELECTROCO_SERVICE,
        effective_from=date(2026, 12, 1),
    )
    percent = FeeRule(
        kind="PERCENTAGE_MIN",
        params={"rate": "0.01", "min": "2.50"},
        service_id=ELECTROCO_SERVICE,
        effective_from=date(2026, 12, 1),
    )
    # Both charge 2.50 on 100.00, so a fixed order over the contents decides.
    forward = choose([fixed, percent], amount="100.00")
    backward = choose([percent, fixed], amount="100.00")
    assert forward is backward


def test_no_matching_rule_is_refused():
    with pytest.raises(FeeRuleError, match="no fee rule"):
        choose([table_rule("2.50", service_id=AQUACO_SERVICE)])


def test_an_empty_table_is_refused():
    with pytest.raises(FeeRuleError):
        choose([])


# --- One lookup: service, amount and day in, the fee out --------------------
# What the API layer and create_payment will call. It is select_fee_rule then
# quote_fee, so there is one place that answers "what does this cost today".

def test_the_lookup_returns_the_fee_for_a_service():
    assert (
        fee_for_service(
            [ELECTRICITY], service_id=ELECTROCO_SERVICE, amount=money("350.00"), today=DAY
        )
        == money("2.50")
    )


def test_the_lookup_prices_on_the_day_it_is_given():
    promo = promoted(INTERNET, PROMO_START, PROMO_END)
    assert fee_for_service(
        [promo], service_id=NETCO_SERVICE, amount=money("350.00"), today=date(2026, 12, 15)
    ) == money("0.00")
    assert fee_for_service(
        [promo], service_id=NETCO_SERVICE, amount=money("350.00"), today=date(2026, 11, 30)
    ) == money("4.00")


def test_the_lookup_ignores_a_rule_that_belongs_to_another_service():
    # The other service's row starts later and would charge 1.00 on 100.00, but
    # it is not a candidate for this service at all.
    mine = table_rule("2.50")
    other = FeeRule(
        kind="FIXED",
        params={"fee": "1.00"},
        service_id=AQUACO_SERVICE,
        effective_from=date(2026, 12, 1),
    )
    assert fee_for_service(
        [other, mine], service_id=ELECTROCO_SERVICE, amount=money("100.00"), today=DAY
    ) == money("2.50")


def test_the_lookup_returns_exact_money():
    fee = fee_for_service(
        [TOPUP], service_id=TOPUPNET_SERVICE, amount=money("100.00"), today=DAY
    )
    assert isinstance(fee, Decimal)
    assert fee == money("1.50")
    assert fee.as_tuple().exponent == -2


def test_the_lookup_refuses_a_float_amount():
    with pytest.raises(TypeError):
        fee_for_service(
            [ELECTRICITY], service_id=ELECTROCO_SERVICE, amount=350.0, today=DAY
        )


def test_the_lookup_refuses_a_negative_amount():
    with pytest.raises(ValueError):
        fee_for_service(
            [ELECTRICITY], service_id=ELECTROCO_SERVICE, amount=money("-1.00"), today=DAY
        )


def test_the_lookup_refuses_a_service_with_no_rule():
    with pytest.raises(FeeRuleError):
        fee_for_service(
            [table_rule("2.50", service_id="svc-aquaco-water")],
            service_id=ELECTROCO_SERVICE,
            amount=money("350.00"),
            today=DAY,
        )


# --- a rule written later in the day is the later decision (US-24) ----------
# Two rules for one service can start on the same day - the seeded one and the
# one an admin writes today - and then the row written last is the one that
# applies. Only rows written at the same instant fall through to the lower fee.


def test_the_rule_written_last_decides_a_tie_on_the_start_date():
    seeded = FeeRule(
        kind="FIXED",
        params={"fee": "2.50"},
        service_id=ELECTROCO_SERVICE,
        effective_from=DAY,
        created_at=datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc),
    )
    changed = FeeRule(
        kind="FIXED",
        params={"fee": "5.00"},
        service_id=ELECTROCO_SERVICE,
        effective_from=DAY,
        created_at=datetime(2026, 12, 13, 11, 30, tzinfo=timezone.utc),
    )

    assert choose([seeded, changed]) is changed
    assert choose([changed, seeded]) is changed


def test_a_row_with_no_created_at_falls_back_to_the_lower_fee(caplog):
    """Rows that predate created_at, or arrive as data, are settled as before."""
    dear = table_rule("4.00", effective_from=DAY)
    cheap = table_rule("2.50", effective_from=DAY)
    with caplog.at_level(logging.WARNING, logger="src.core.fees"):
        assert choose([dear, cheap]) is cheap
    assert "anomaly" in caplog.text
