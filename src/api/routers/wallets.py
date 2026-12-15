"""The wallet: available, held and total, its history, and money coming in.

Three routes and three service functions. A top-up is the only way a wallet gets
an AVAILABLE balance to spend, so it is the first thing a new customer needs
after registering.
"""

from __future__ import annotations

from uuid import UUID

import psycopg
from fastapi import APIRouter, Query

from src.api.deps import Connection
from src.api.schemas import LedgerEntryOut, TopUpIn, WalletOut
from src.core.errors import ValidationError
from src.core.payments import (
    agent_cash_top_up,
    customer_for_wallet,
    get_wallet_balance,
    ledger_history,
    top_up_card,
)

router = APIRouter(prefix="/wallets", tags=["wallets"])


@router.get("/{wallet_id}", response_model=WalletOut)
def read(wallet_id: UUID, conn: psycopg.Connection = Connection) -> WalletOut:
    """One wallet's three numbers (US-03). Nothing here is a stored balance."""
    balance = get_wallet_balance(conn, wallet_id)
    return WalletOut(
        wallet_id=wallet_id,
        available=balance.available,
        held=balance.held,
        total=balance.total,
    )


@router.get("/{wallet_id}/ledger", response_model=list[LedgerEntryOut])
def ledger(
    wallet_id: UUID,
    limit: int = Query(default=50, ge=1, le=500),
    conn: psycopg.Connection = Connection,
) -> list[LedgerEntryOut]:
    """A wallet's ledger rows, newest first (US-03)."""
    return [
        LedgerEntryOut.model_validate(entry)
        for entry in ledger_history(conn, wallet_id, limit=limit)
    ]


@router.post("/{wallet_id}/topups", status_code=201, response_model=WalletOut)
def top_up(
    wallet_id: UUID, payload: TopUpIn, conn: psycopg.Connection = Connection
) -> WalletOut:
    """Put money in: by card, or in cash from an agent's own wallet (US-04, US-05).

    A card top-up writes one row. An agent's cash top-up writes two, the agent's
    out and the customer's in, and needs the agent to have the money: that is why
    ``agent_id`` is required for it and refused for a card.
    """
    if payload.method == "AGENT_CASH":
        if payload.agent_id is None:
            raise ValidationError("an agent cash top-up needs an agent_id")
        balance = agent_cash_top_up(
            conn,
            payload.agent_id,
            customer_for_wallet(conn, wallet_id),
            payload.amount,
            reason=payload.reason,
        )
    else:
        if payload.agent_id is not None:
            raise ValidationError("a card top-up has no agent_id")
        balance = top_up_card(conn, wallet_id, payload.amount, reason=payload.reason)
    return WalletOut(
        wallet_id=wallet_id,
        available=balance.available,
        held=balance.held,
        total=balance.total,
    )
