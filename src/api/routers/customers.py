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
from src.core.accounts import authenticate, register_or_sign_in, set_level
from src.core.payments import wallet_id_for_customer
from src.core.types import Customer, VerificationLevel

router = APIRouter(tags=["accounts"])


def customer_out(conn: psycopg.Connection, customer: Customer) -> CustomerOut:
    """One customer, with the wallet id the next step of a demo needs.

    Public because the admin block and unblock routes answer with the same shape
    (src/api/routers/admin.py): an account is one resource, and whether it is
    blocked is read from the same place whichever route changed it.

    Nothing returned a wallet id before this, so register then top up then read
    the balance - the first three steps of any demo - needed a psql query in the
    middle. It is answered here rather than on a new customer resource: the
    customer is what a caller already holds after registering or signing in.
    """
    return CustomerOut(
        id=customer.id,
        phone=customer.phone,
        level=customer.level,
        blocked=customer.blocked,
        blocked_until=customer.blocked_until,
        created_at=customer.created_at,
        wallet_id=wallet_id_for_customer(conn, customer.id),
    )


@router.post("/customers", status_code=201, response_model=CustomerOut)
def create_customer(
    payload: RegisterIn, conn: psycopg.Connection = Connection
) -> CustomerOut:
    """Register a customer at the basic level, with an empty wallet (US-01).

    A registration that arrives a second time with the same password is the same
    person asking for the account the first copy already created, so it answers
    201 with that account instead of a 409 that reads as "somebody else has your
    number". A different password for the same phone is still 409 phone_taken.

    The answer carries the wallet id, so the next step of a demo - a top-up - does
    not need a query against the database to find it.
    """
    return customer_out(
        conn, register_or_sign_in(conn, phone=payload.phone, password=payload.password)
    )


@router.post("/sessions", response_model=SessionOut)
def sign_in(payload: SignInIn, conn: psycopg.Connection = Connection) -> SessionOut:
    """Check a password and say who it belongs to.

    A wrong password and an unknown number answer the same 401, so this route
    cannot be used to find out which phone numbers have accounts.
    """
    customer = authenticate(conn, phone=payload.phone, password=payload.password)
    return SessionOut(
        customer_id=customer.id,
        level=customer.level,
        wallet_id=wallet_id_for_customer(conn, customer.id),
    )


@router.post("/customers/{customer_id}/level", response_model=CustomerOut)
def change_level(
    customer_id: UUID, payload: LevelIn, conn: psycopg.Connection = Connection
) -> CustomerOut:
    """Upgrade or downgrade a customer's verification level (US-02).

    An admin action, so it is audited (FR-25). The actor is whoever the body
    names; without one the row says the change came from the API itself.
    """
    return customer_out(
        conn,
        set_level(
            conn,
            customer_id,
            VerificationLevel(payload.level),
            reason=payload.reason,
            actor=audit.Actor.admin(payload.actor_id) if payload.actor_id else None,
        ),
    )