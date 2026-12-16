"""Accounts over HTTP: register, sign in, raise the verification level.

US-01 and US-02. The routes are thin, as everywhere else: the password rules, the
hashing and the wallet creation are all in src/core/accounts.py.

There is no token. `POST /sessions` checks the password and answers with the
customer's id and a null token, and the answer says in words that this API has no
authentication scheme yet. Handing back a made-up token would look like security
without being any.
"""

from __future__ import annotations

from uuid import UUID

import psycopg
from fastapi import APIRouter

from src.api.deps import Connection
from src.api.schemas import CustomerOut, LevelIn, RegisterIn, SessionOut, SignInIn
from src.core import audit
from src.core.accounts import authenticate, register, set_level
from src.core.types import VerificationLevel

router = APIRouter(tags=["accounts"])


@router.post("/customers", status_code=201, response_model=CustomerOut)
def create_customer(
    payload: RegisterIn, conn: psycopg.Connection = Connection
) -> CustomerOut:
    """Register a customer at the basic level, with an empty wallet (US-01)."""
    return CustomerOut.model_validate(
        register(conn, phone=payload.phone, password=payload.password)
    )


@router.post("/sessions", response_model=SessionOut)
def sign_in(payload: SignInIn, conn: psycopg.Connection = Connection) -> SessionOut:
    """Check a password and say who it belongs to.

    A wrong password and an unknown number answer the same 401, so this route
    cannot be used to find out which phone numbers have accounts.
    """
    customer = authenticate(conn, phone=payload.phone, password=payload.password)
    return SessionOut(customer_id=customer.id, level=customer.level)


@router.post("/customers/{customer_id}/level", response_model=CustomerOut)
def change_level(
    customer_id: UUID, payload: LevelIn, conn: psycopg.Connection = Connection
) -> CustomerOut:
    """Upgrade or downgrade a customer's verification level (US-02).

    An admin action, so it is audited (FR-25). The actor is whoever the body
    names; without one the row says the change came from the API itself.
    """
    return CustomerOut.model_validate(
        set_level(
            conn,
            customer_id,
            VerificationLevel(payload.level),
            reason=payload.reason,
            actor=audit.Actor.admin(payload.actor_id) if payload.actor_id else None,
        )
    )