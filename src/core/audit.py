"""The audit log: one append-only row for every money movement and admin action.

FR-25 and US-25. The table is db/migrations/0004_audit_log.sql, and this module
is the only writer: nothing else in src/ inserts into audit_log, and the table
itself refuses UPDATE and DELETE, so "append-only" is the database's promise and
not a convention someone can forget.

Where the rows come from:

* Money movements. Every ledger entry is written by ``payments._ledger_entry``,
  and that function records an audit row in the same transaction. One choke
  point, so "100% of money movements" (NFR-5) is a property of the code rather
  than of remembering to call this module everywhere.
* Admin actions. The catalogue, the fee engine, the limits and a customer's
  verification level call ``record`` themselves, with the row before and after.

Who, and how much that is worth: the API has no authentication (docs/api-gaps.md,
gap 1), so every actor here is the id a request body claimed. ``Actor`` carries
``authenticated=False`` on everything this codebase writes today, and the column
says so on every row. Recording a claimed identity is useful - it is the only
thing there is - but it is not proof, and the log does not pretend otherwise.

An audit write that fails fails the whole transaction, on purpose: money that
cannot be recorded does not move. tests/test_audit_log.py holds that down by
taking the table away and checking no ledger row survives.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from src.core.types import AuditEntry

# The actor types the table accepts, in the order a reviewer should read them.
ACTOR_TYPES = ("CUSTOMER", "AGENT", "ADMIN", "SYSTEM")

MONEY_QUANTUM = Decimal("0.01")


@dataclass(frozen=True)
class Actor:
    """Who asked for a change, and whether anybody proved it.

    ``authenticated`` is false everywhere in this codebase today. It is a field
    rather than an assumption so the day a token scheme lands, a proven actor
    and a claimed one are different rows instead of a rewrite of the log.
    """

    type: str
    id: str
    authenticated: bool = False

    def __post_init__(self) -> None:
        if self.type not in ACTOR_TYPES:
            raise ValueError(f"unknown actor type {self.type!r}; known: {', '.join(ACTOR_TYPES)}")
        if not self.id:
            raise ValueError("an actor needs an id")

    @classmethod
    def customer(cls, customer_id: UUID | str) -> Actor:
        return cls("CUSTOMER", str(customer_id))

    @classmethod
    def agent(cls, agent_id: UUID | str) -> Actor:
        return cls("AGENT", str(agent_id))

    @classmethod
    def admin(cls, admin_id: UUID | str) -> Actor:
        return cls("ADMIN", str(admin_id))

    @classmethod
    def system(cls, name: str) -> Actor:
        """Our own code acting on its own: a worker, a callback, a re-query pass."""
        return cls("SYSTEM", name)


# The actor for anything nobody claimed: a callback from a biller, a reconciliation
# pass, a worker. Not "unknown": these movements have a known cause, and the cause
# is us.
SYSTEM = Actor.system("paylink")


def money(value: Decimal | None) -> str | None:
    """A decimal as the two-decimal string the log stores, or None."""
    if value is None:
        return None
    return format(Decimal(value).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP), "f")


def record(
    conn: psycopg.Connection,
    *,
    actor: Actor,
    action: str,
    entity_type: str,
    entity_id: UUID | str,
    before: dict | None = None,
    after: dict | None = None,
    reason: str | None = None,
) -> UUID:
    """Write one audit row, inside the caller's transaction.

    Never swallows an error: an audit write that cannot happen is a transaction
    that must not commit, because the movement it describes would then be
    unrecorded. Callers pass the actor they have, which today is the id a request
    body claimed.
    """
    row = conn.execute(
        """
        INSERT INTO audit_log (actor_type, actor_id, authenticated, action,
                               entity_type, entity_id, before_state, after_state, reason)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            actor.type,
            actor.id,
            actor.authenticated,
            action,
            entity_type,
            str(entity_id),
            None if before is None else Jsonb(before),
            None if after is None else Jsonb(after),
            reason,
        ),
    ).fetchone()
    return row[0]


def history(
    conn: psycopg.Connection,
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    action: str | None = None,
    actor_id: str | None = None,
    limit: int = 50,
) -> list[AuditEntry]:
    """Audit rows, newest first, filtered by whatever the caller names.

    The read side of the log. There is no writer of UPDATE or DELETE anywhere in
    the API, and the table refuses them anyway (0004).
    """
    where: list[str] = []
    params: list[object] = []
    for column, value in (
        ("entity_type", entity_type),
        ("entity_id", entity_id),
        ("action", action),
        ("actor_id", actor_id),
    ):
        if value is not None:
            where.append(f"{column} = %s")
            params.append(value)
    query = (
        "SELECT id, at, actor_type, actor_id, authenticated, action, entity_type, "
        "entity_id, before_state, after_state, reason FROM audit_log"
    )
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY at DESC, id LIMIT %s"
    params.append(limit)

    with conn.cursor() as cursor:
        cursor.execute(query, params)
        columns = [column.name for column in cursor.description]
        return [AuditEntry(**dict(zip(columns, row, strict=True))) for row in cursor.fetchall()]
