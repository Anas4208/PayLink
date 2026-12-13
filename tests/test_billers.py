"""Tests for the three fake billers.

Each misbehaviour mode is exercised, and each test fails if the fake stops
misbehaving: the slow ElectroCo stops timing out, AquaCo stops refusing, or
TopUpNet stops delivering the callback twice.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from src.billers import (
    AquaCoBiller,
    BillerOutcome,
    BillerTimeout,
    BillRequest,
    ElectroCoBiller,
    PaymentRequest,
    TopUpNetBiller,
    build_all,
    build_biller,
)


def payment(reference: str = "PAYLINK-0001", amount: str = "100.00") -> PaymentRequest:
    return PaymentRequest(reference=reference, account="EL-100010", amount=Decimal(amount))


# --- ElectroCo: normal and slow (hard case 2) --------------------------------


def test_electroco_normal_is_fixed_and_repeatable():
    biller = ElectroCoBiller()
    bill = biller.inquiry(BillRequest(account="EL-100010"))
    assert bill.amount == Decimal("260.00")
    assert biller.inquiry(BillRequest(account="EL-100010")).amount == bill.amount

    first = biller.pay(payment())
    second = biller.pay(payment())
    assert first.outcome is BillerOutcome.ACCEPTED
    assert first.biller_reference == second.biller_reference


def test_electroco_slow_mode_gives_up_at_the_deadline():
    biller = ElectroCoBiller(mode="slow", slow_delay_seconds=5.0)
    started = time.monotonic()
    with pytest.raises(BillerTimeout):
        biller.pay(payment(), deadline_seconds=0.05)
    assert time.monotonic() - started < 1.0


def test_electroco_slow_mode_answers_when_the_deadline_is_long_enough():
    biller = ElectroCoBiller(mode="slow", slow_delay_seconds=0.05)
    result = biller.pay(payment(), deadline_seconds=5.0)
    assert result.outcome is BillerOutcome.ACCEPTED


def test_electroco_timeout_leaves_no_partial_result():
    biller = ElectroCoBiller(mode="slow", slow_delay_seconds=0.05)
    with pytest.raises(BillerTimeout):
        biller.pay(payment(), deadline_seconds=0.01)
    assert biller.pay(payment(), deadline_seconds=5.0).outcome is BillerOutcome.ACCEPTED


# --- AquaCo: refusal (hard case 3) ------------------------------------------


def test_aquaco_refuse_mode_returns_a_mapped_error_code():
    biller = AquaCoBiller(mode="refuse")
    result = biller.pay(payment(amount="90.00"))
    assert result.outcome is BillerOutcome.REJECTED
    assert result.error_code == "AQUACO_AMOUNT_ABOVE_BILL"
    assert result.error_message
    assert result.biller_reference is None


def test_aquaco_normal_accepts_up_to_the_bill_and_refuses_above_it():
    biller = AquaCoBiller()
    bill = biller.inquiry(BillRequest(account="W-100010"))
    assert bill.amount == Decimal("100.00")
    assert biller.pay(payment(amount="100.00")).outcome is BillerOutcome.ACCEPTED
    refused = biller.pay(payment(reference="PAYLINK-0002", amount="100.01"))
    assert refused.outcome is BillerOutcome.REJECTED
    assert refused.error_code == "AQUACO_AMOUNT_ABOVE_BILL"


# --- TopUpNet: duplicate callback (hard case 6) -----------------------------


def test_topupnet_pay_is_pending_until_the_callback():
    biller = TopUpNetBiller()
    result = biller.pay(payment(amount="50.00"))
    assert result.outcome is BillerOutcome.PENDING
    assert biller.check_status("PAYLINK-0001").outcome is BillerOutcome.PENDING
    biller.deliver_callbacks(lambda event: None)
    assert biller.check_status("PAYLINK-0001").outcome is BillerOutcome.ACCEPTED


def test_topupnet_normal_mode_delivers_one_callback():
    biller = TopUpNetBiller()
    biller.pay(payment(amount="50.00"))
    seen = []
    assert biller.deliver_callbacks(seen.append) == 1
    assert len(seen) == 1


def test_topupnet_duplicate_callback_delivers_the_same_event_twice():
    biller = TopUpNetBiller(mode="duplicate_callback")
    biller.pay(payment(amount="50.00"))
    seen = []
    assert biller.deliver_callbacks(seen.append) == 2
    assert len(seen) == 2
    assert seen[0].event_id == seen[1].event_id
    assert seen[0].outcome is BillerOutcome.ACCEPTED
    assert biller.check_status("PAYLINK-0001").outcome is BillerOutcome.ACCEPTED


def test_topupnet_has_no_bill_to_fetch():
    biller = TopUpNetBiller()
    assert biller.inquiry(BillRequest(account="01000000000")).amount is None


# --- Modes, idempotency and the registry ------------------------------------


def test_mode_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("PAYLINK_TOPUPNET_MODE", "duplicate_callback")
    biller = TopUpNetBiller()
    biller.pay(payment(amount="50.00"))
    assert biller.deliver_callbacks(lambda event: None) == 2


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError):
        AquaCoBiller(mode="sometimes")


def test_one_payment_queues_one_callback_even_if_pay_is_repeated():
    biller = TopUpNetBiller(mode="duplicate_callback")
    biller.pay(payment(amount="50.00"))
    biller.pay(payment(amount="50.00"))
    assert biller.pending_callbacks == 1


def test_registry_builds_every_registered_biller():
    billers = build_all()
    assert set(billers) == {"ELECTROCO", "AQUACO", "TOPUPNET", "NETCO"}
    assert isinstance(build_biller("electroco"), ElectroCoBiller)
    with pytest.raises(KeyError):
        build_biller("NOCO")
