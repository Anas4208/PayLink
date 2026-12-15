"""Top-ups and ledger history: the only ways money gets into a wallet.

US-04 (card) and US-05 (agent cash) were the two Must items with nothing behind
them: the schema defines the entry types and the buckets, and no service function
wrote a row. The rules these tests fix are the ledger's own rules: every movement
is a signed row in a bucket, an agent's cash top-up is two rows that cancel, and a
wallet that cannot cover a top-up gets nothing written at all.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from conftest import Seeded, add_ledger_entry, count, fund_wallet, ledger_balance

from src.core.errors import InsufficientFunds, NotFoundError, ValidationError
from src.core.payments import agent_cash_top_up, ledger_history, top_up_card


def test_a_card_top_up_credits_the_available_bucket(conn, seeded: Seeded):
    balance = top_up_card(conn, seeded.customer_wallet, Decimal("300.00"))

    assert balance.available == Decimal("300.00")
    assert balance.held == Decimal("0.00")
    assert balance.total == Decimal("300.00")
    assert conn.execute(
        "SELECT entry_type, bucket, amount FROM ledger_entries "
        "WHERE wallet_id = %s ORDER BY created_at DESC LIMIT 1",
        (seeded.customer_wallet,),
    ).fetchone() == ("TOPUP_CARD", "AVAILABLE", Decimal("300.00"))


def test_a_top_up_has_no_payment(conn, seeded: Seeded):
    """A top-up is not a payment: payment_id stays null, as the schema allows."""
    top_up_card(conn, seeded.customer_wallet, Decimal("300.00"))

    assert conn.execute(
        "SELECT count(*) FROM ledger_entries WHERE wallet_id = %s AND payment_id IS NULL",
        (seeded.customer_wallet,),
    ).fetchone()[0] == 1


def test_a_top_up_of_zero_or_less_is_refused(conn, seeded: Seeded):
    with pytest.raises(ValidationError):
        top_up_card(conn, seeded.customer_wallet, Decimal("0.00"))
    with pytest.raises(ValidationError):
        top_up_card(conn, seeded.customer_wallet, Decimal("-5.00"))
    assert count(conn, "ledger_entries") == 0


def test_a_top_up_to_an_unknown_wallet_is_not_found(conn, seeded: Seeded):
    with pytest.raises(NotFoundError):
        top_up_card(conn, seeded.customer_id, Decimal("10.00"))


def test_agent_cash_moves_money_from_the_agent_to_the_customer(conn, seeded: Seeded):
    fund_wallet(conn, seeded.agent_wallet, Decimal("500.00"))

    balance = agent_cash_top_up(conn, seeded.agent_id, seeded.customer_id, Decimal("200.00"))

    assert balance.available == Decimal("200.00")
    assert ledger_balance(conn, seeded.agent_wallet, "AVAILABLE") == Decimal("300.00")
    types = {
        row[0]
        for row in conn.execute(
            "SELECT entry_type FROM ledger_entries WHERE wallet_id IN (%s, %s)",
            (seeded.agent_wallet, seeded.customer_wallet),
        ).fetchall()
    }
    assert types == {"TOPUP_CARD", "AGENT_CASH_DEBIT", "AGENT_CASH_CREDIT"}


def test_agent_cash_with_an_agent_that_cannot_cover_it_writes_nothing(conn, seeded: Seeded):
    fund_wallet(conn, seeded.agent_wallet, Decimal("50.00"))
    before = count(conn, "ledger_entries")

    with pytest.raises(InsufficientFunds):
        agent_cash_top_up(conn, seeded.agent_id, seeded.customer_id, Decimal("200.00"))

    assert count(conn, "ledger_entries") == before
    assert ledger_balance(conn, seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")


def test_agent_cash_needs_both_wallets(conn, seeded: Seeded):
    with pytest.raises(NotFoundError):
        agent_cash_top_up(conn, seeded.customer_id, seeded.customer_id, Decimal("10.00"))


def test_history_is_newest_first_and_says_what_each_row_was(conn, seeded: Seeded):
    add_ledger_entry(conn, seeded.customer_wallet, None, "TOPUP_CARD", "AVAILABLE", Decimal("100.00"))
    add_ledger_entry(conn, seeded.customer_wallet, None, "HOLD", "AVAILABLE", Decimal("-50.00"))
    add_ledger_entry(conn, seeded.customer_wallet, None, "HOLD", "HELD", Decimal("50.00"))

    history = ledger_history(conn, seeded.customer_wallet, limit=10)

    assert [entry.entry_type for entry in history] == ["HOLD", "HOLD", "TOPUP_CARD"]
    assert [entry.bucket for entry in history] == ["HELD", "AVAILABLE", "AVAILABLE"]
    assert history[0].amount == Decimal("50.00")
    assert history[1].amount == Decimal("-50.00")
    assert history[2].reason


def test_history_is_capped_by_the_limit(conn, seeded: Seeded):
    for _ in range(5):
        add_ledger_entry(conn, seeded.customer_wallet, None, "TOPUP_CARD", "AVAILABLE", Decimal("1.00"))

    assert len(ledger_history(conn, seeded.customer_wallet, limit=3)) == 3


def test_history_of_an_unknown_wallet_is_not_found(conn, seeded: Seeded):
    with pytest.raises(NotFoundError):
        ledger_history(conn, seeded.customer_id, limit=10)
