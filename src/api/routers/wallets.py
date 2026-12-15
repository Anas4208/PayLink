"""The wallet: available, held and total, summed from the ledger."""

from __future__ import annotations

from uuid import UUID

import psycopg
from fastapi import APIRouter

from src.api.deps import Connection
from src.api.schemas import WalletOut
from src.core.payments import get_wallet_balance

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
