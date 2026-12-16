"""The admin surface: billers, services, fee rules, limits and account blocks.

FR-6, US-07, US-24 for the catalogue, US-23 for blocking and unblocking a
customer, FR-25 for the audit row every one of those actions leaves behind.

The catalogue was read-only: `GET /billers` and `POST /billers/{code}/inquiry`
were the only biller routes, so adding a biller or changing a fee meant a
migration and a deploy. US-07 asks for the first, US-24 for the second, and FR-25
wants every one of those actions in the audit log.

Every route here is a thin call into a service function that owns the change and
its audit row in one transaction: `catalogue.create_biller` and its neighbours,
`fees.create_rule`, `limits.set_limits`. Nothing in this module writes SQL, and
nothing decides what a valid rule is.

Who is calling: nobody is authenticated (docs/api-gaps.md, gap 1), so every body
carries an `actor_id` and the audit row records it as a claim with
`authenticated: false`. Requiring it is not security - it is the difference
between a log that says who asked and one that does not say anything.

The audit log itself is read-only here. There is no route that updates or deletes
an audit row, and the table refuses both (0004).
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import APIRouter, Query

from src import catalogue
from src.api.deps import Connection
from src.api.routers.customers import customer_out
from src.api.schemas import (
    AuditOut,
    BillerAdminOut,
    BillerIn,
    BillerPatchIn,
    BlockIn,
    CustomerOut,
    DisableIn,
    EnableIn,
    FeeRuleCreateIn,
    FeeRuleIn,
    FeeRuleOut,
    LimitsIn,
    LimitsOut,
    ServiceAdminOut,
    ServiceIn,
    ServicePatchIn,
    UnblockIn,
)
from src.core import audit, limits
from src.core.accounts import block_account, unblock_account
from src.core.fees import FeeRuleSpec, create_rule

router = APIRouter(prefix="/admin", tags=["admin"])


def actor_of(payload: object) -> audit.Actor:
    """The actor an admin request claims to be. A claim, not a proof (gap 1)."""
    return audit.Actor.admin(payload.actor_id)


def spec_of(payload: FeeRuleIn) -> FeeRuleSpec:
    return FeeRuleSpec(
        kind=payload.kind,
        params=payload.params,
        promo_start=payload.promo_start,
        promo_end=payload.promo_end,
        effective_from=payload.effective_from,
    )


# --- billers ----------------------------------------------------------------


@router.post("/billers", status_code=201, response_model=BillerAdminOut)
def create_biller(payload: BillerIn, conn: psycopg.Connection = Connection) -> BillerAdminOut:
    """Add a biller (US-07). 409 when the code is already taken."""
    return BillerAdminOut.model_validate(
        catalogue.create_biller(
            conn,
            code=payload.code,
            name=payload.name,
            protocol=payload.protocol,
            actor=actor_of(payload),
            reason=payload.reason,
        )
    )


@router.patch("/billers/{code}", response_model=BillerAdminOut)
def update_biller(
    code: str, payload: BillerPatchIn, conn: psycopg.Connection = Connection
) -> BillerAdminOut:
    """Change a biller's name or protocol (US-07)."""
    return BillerAdminOut.model_validate(
        catalogue.update_biller(
            conn,
            code,
            name=payload.name,
            protocol=payload.protocol,
            actor=actor_of(payload),
            reason=payload.reason,
        )
    )


@router.post("/billers/{code}/disable", response_model=BillerAdminOut)
def disable_biller(
    code: str, payload: DisableIn, conn: psycopg.Connection = Connection
) -> BillerAdminOut:
    """Switch a biller off: the catalogue stops offering it and it cannot be paid."""
    return BillerAdminOut.model_validate(
        catalogue.disable_biller(
            conn, code, actor=actor_of(payload), reason=payload.reason
        )
    )


@router.post("/billers/{code}/enable", response_model=BillerAdminOut)
def enable_biller(
    code: str, payload: EnableIn, conn: psycopg.Connection = Connection
) -> BillerAdminOut:
    """Switch a biller back on (US-07).

    A mistaken disable used to leave a biller off with no way back but psql; this
    is the way back, and the audit row says it was a person who asked.
    """
    return BillerAdminOut.model_validate(
        catalogue.enable_biller(conn, code, actor=actor_of(payload), reason=payload.reason)
    )


# --- services ---------------------------------------------------------------


@router.post("/billers/{code}/services", status_code=201, response_model=ServiceAdminOut)
def create_service(
    code: str, payload: ServiceIn, conn: psycopg.Connection = Connection
) -> ServiceAdminOut:
    """Add a service to a biller, with the fee rule that prices it (US-07, US-24)."""
    return ServiceAdminOut.model_validate(
        catalogue.create_service(
            conn,
            code,
            name=payload.name,
            min_amount=payload.min_amount,
            max_amount=payload.max_amount,
            required_fields=payload.required_fields,
            fee_rule=spec_of(payload.fee_rule),
            actor=actor_of(payload),
            reason=payload.reason,
        )
    )


@router.patch("/billers/{code}/services/{service_id}", response_model=ServiceAdminOut)
def update_service(
    code: str,
    service_id: UUID,
    payload: ServicePatchIn,
    conn: psycopg.Connection = Connection,
) -> ServiceAdminOut:
    """Change a service's name, range or input fields (US-07)."""
    return ServiceAdminOut.model_validate(
        catalogue.update_service(
            conn,
            code,
            service_id,
            name=payload.name,
            min_amount=payload.min_amount,
            max_amount=payload.max_amount,
            required_fields=payload.required_fields,
            actor=actor_of(payload),
            reason=payload.reason,
        )
    )


@router.post("/billers/{code}/services/{service_id}/disable", response_model=ServiceAdminOut)
def disable_service(
    code: str,
    service_id: UUID,
    payload: DisableIn,
    conn: psycopg.Connection = Connection,
) -> ServiceAdminOut:
    """Switch a service off. Its fee rules stay: nothing prices a switched-off service."""
    return ServiceAdminOut.model_validate(
        catalogue.disable_service(
            conn, code, service_id, actor=actor_of(payload), reason=payload.reason
        )
    )


@router.post("/billers/{code}/services/{service_id}/enable", response_model=ServiceAdminOut)
def enable_service(
    code: str,
    service_id: UUID,
    payload: EnableIn,
    conn: psycopg.Connection = Connection,
) -> ServiceAdminOut:
    """Switch a service back on, with the fee rules it already had (US-07)."""
    return ServiceAdminOut.model_validate(
        catalogue.enable_service(
            conn, code, service_id, actor=actor_of(payload), reason=payload.reason
        )
    )


@router.post(
    "/billers/{code}/services/{service_id}/fee-rules",
    status_code=201,
    response_model=FeeRuleOut,
)
def create_fee_rule(
    code: str,
    service_id: UUID,
    payload: FeeRuleCreateIn,
    conn: psycopg.Connection = Connection,
) -> FeeRuleOut:
    """Write a fee rule for one service (US-24).

    A new rule applies from ``effective_from`` (today when the caller leaves it
    out), so a payment already made keeps the fee it was charged and the next one
    is priced by this rule. A rule the engine would refuse - an unknown kind, a
    promotion with no end - is a 400 here rather than a failed payment later.
    """
    catalogue.require_service_of_biller(conn, code, service_id)
    return FeeRuleOut.model_validate(
        create_rule(
            conn,
            service_id=service_id,
            spec=spec_of(payload),
            actor=actor_of(payload),
            reason=payload.reason,
        )
    )


# --- limits -----------------------------------------------------------------


@router.put("/limits/{level}", response_model=LimitsOut)
def set_limits(
    level: str, payload: LimitsIn, conn: psycopg.Connection = Connection
) -> LimitsOut:
    """Change one verification level's limits (US-24).

    The level is upper-cased so "basic" is the level "BASIC", and a level that
    does not exist is a 404 rather than a new row: the set of levels is the
    schema's, not a caller's.
    """
    changed = limits.set_limits(
        conn,
        level.upper(),
        single_payment=payload.single_payment_limit,
        daily=payload.daily_limit,
        actor=actor_of(payload),
        reason=payload.reason,
    )
    return LimitsOut(
        level=changed.level,
        single_payment_limit=changed.single_payment,
        daily_limit=changed.daily,
    )


# --- customers --------------------------------------------------------------


@router.post("/customers/{customer_id}/block", response_model=CustomerOut)
def block_customer(
    customer_id: UUID, payload: BlockIn, conn: psycopg.Connection = Connection
) -> CustomerOut:
    """Stop an account paying (FR-21, US-23).

    The block is real: the payment path refuses the account (the first rule of
    the fraud chain, src/core/fraud.py) until support unblocks it. The audit row
    names who asked and why, and carries the block state before and after.

    An account the velocity rule blocked can be unblocked here too, which is what
    support needs when a customer rings up: the rule's ten minutes is a default,
    not a sentence.
    """
    return customer_out(
        conn,
        block_account(
            conn,
            customer_id,
            reason=payload.reason,
            actor=actor_of(payload),
        ),
    )


@router.post("/customers/{customer_id}/unblock", response_model=CustomerOut)
def unblock_customer(
    customer_id: UUID, payload: UnblockIn, conn: psycopg.Connection = Connection
) -> CustomerOut:
    """Let a blocked account pay again (FR-21, US-23).

    Clears support's block and any timed block still running, so "unblocked"
    means the next payment goes through. Audited with the reason, like every
    other admin write here.
    """
    return customer_out(
        conn,
        unblock_account(
            conn,
            customer_id,
            reason=payload.reason,
            actor=actor_of(payload),
        ),
    )


# --- the log ----------------------------------------------------------------


@router.get("/audit", response_model=list[AuditOut])
def read_audit(
    entity_type: Annotated[str | None, Query(max_length=40)] = None,
    entity_id: Annotated[str | None, Query(max_length=64)] = None,
    action: Annotated[str | None, Query(max_length=64)] = None,
    actor_id: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    conn: psycopg.Connection = Connection,
) -> list[AuditOut]:
    """The audit log, newest first (US-25).

    Read-only: there is no route that changes or deletes a row, and the table
    refuses both. "Who" on a row is the id a request claimed, and
    ``authenticated`` says it was not proved.
    """
    return [
        AuditOut.model_validate(entry)
        for entry in audit.history(
            conn,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            actor_id=actor_id,
            limit=limit,
        )
    ]
