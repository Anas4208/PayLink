"""What a customer can pay, read from the database.

Three tables answer the question and none of them is a money rule: billers says
which systems exist and what protocol each speaks, biller_services says what each
one sells and over which range, and required_fields says what the customer has to
type before a payment can be attempted.

US-07 and US-08 also decide what is not offered: a disabled biller, and a disabled
service. A biller whose services are all switched off is still a biller, so it
stays in the list with an empty one.

Whether an adapter exists for a code is not a database fact, so it is not decided
here; the route asks the registry (src/billers/registry.py) and marks the row.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.core import audit
from src.core.errors import AlreadyExists, NotFoundError, ValidationError
from src.core.fees import FeeRuleSpec, create_rule

CATALOGUE_QUERY = """
    SELECT b.code, b.name, b.protocol,
           s.id AS service_id, s.name AS service_name,
           s.min_amount, s.max_amount, s.required_fields
      FROM billers b
      LEFT JOIN biller_services s ON s.biller_id = b.id AND s.active
     WHERE b.active
     ORDER BY b.code, s.name
"""


@dataclass(frozen=True)
class CatalogueService:
    """One service a biller sells, with the input it needs and its range."""

    id: UUID
    name: str
    min_amount: Decimal
    max_amount: Decimal
    required_fields: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class CatalogueBiller:
    """One biller and everything it sells."""

    code: str
    name: str
    protocol: str
    services: list[CatalogueService] = field(default_factory=list)


def _fields(value: object) -> list[dict]:
    """required_fields as the schema stores it, without trusting its shape.

    A row written by hand can hold anything; a catalogue that raises on one bad
    row would take the whole list down, so anything that is not a list of objects
    with a name is dropped.
    """
    if not isinstance(value, list):
        return []
    return [
        entry
        for entry in value
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    ]


def billers_with_services(conn: psycopg.Connection) -> list[CatalogueBiller]:
    """Every active biller with its active services, ordered by code then name.

    One query, grouped here rather than in SQL: the number of billers is small and
    a nested aggregate would only make the row shape harder to read.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(CATALOGUE_QUERY)
        rows = cursor.fetchall()

    catalogue: list[CatalogueBiller] = []
    for row in rows:
        if not catalogue or catalogue[-1].code != row["code"]:
            catalogue.append(
                CatalogueBiller(
                    code=row["code"], name=row["name"], protocol=row["protocol"]
                )
            )
        if row["service_id"] is not None:
            catalogue[-1].services.append(
                CatalogueService(
                    id=row["service_id"],
                    name=row["service_name"],
                    min_amount=row["min_amount"],
                    max_amount=row["max_amount"],
                    required_fields=_fields(row["required_fields"]),
                )
            )
    return catalogue


# --- what an admin writes (US-07, FR-6) --------------------------------------
#
# Reading the catalogue is the customer's question and it lives above. Writing it
# is the admin's, and it is here rather than in the router because a biller and
# its services are one thing: a service is only useful if it is priced, and a
# price is only meaningful on a service. Every function takes the actor and
# writes the audit row itself, in the same transaction as the change, so a change
# that cannot be recorded does not happen (FR-25).

BILLER_ADMIN_COLUMNS = "code, name, protocol, active"
SERVICE_ADMIN_COLUMNS = "id, name, min_amount, max_amount, required_fields, active"


@dataclass(frozen=True)
class AdminBiller:
    """One billers row as an admin sees it, including the ones switched off."""

    code: str
    name: str
    protocol: str
    active: bool


@dataclass(frozen=True)
class AdminService:
    """One biller_services row as an admin sees it, including the ones switched off."""

    id: UUID
    biller_code: str
    name: str
    min_amount: Decimal
    max_amount: Decimal
    required_fields: list[dict]
    active: bool


def _biller_state(row: Mapping[str, object]) -> dict:
    """The part of a billers row worth keeping in the audit log."""
    return {
        "name": row["name"],
        "protocol": row["protocol"],
        "active": row["active"],
    }


def _service_state(row: Mapping[str, object]) -> dict:
    """The part of a biller_services row worth keeping in the audit log."""
    return {
        "name": row["name"],
        "min_amount": audit.money(row["min_amount"]),
        "max_amount": audit.money(row["max_amount"]),
        "required_fields": row["required_fields"],
        "active": row["active"],
    }


def _admin_biller(row: Mapping[str, object]) -> AdminBiller:
    return AdminBiller(
        code=row["code"],
        name=row["name"],
        protocol=row["protocol"],
        active=row["active"],
    )


def _admin_service(row: Mapping[str, object], biller_code: str) -> AdminService:
    return AdminService(
        id=row["id"],
        biller_code=biller_code,
        name=row["name"],
        min_amount=row["min_amount"],
        max_amount=row["max_amount"],
        required_fields=_fields(row["required_fields"]),
        active=row["active"],
    )


def _fetch_biller(conn: psycopg.Connection, code: str, *, lock: bool = False) -> dict:
    """One billers row by code, or NotFoundError. Locks it when asked to write."""
    query = f"SELECT id, {BILLER_ADMIN_COLUMNS} FROM billers WHERE code = %s"
    if lock:
        query += " FOR UPDATE"
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, (code,))
        row = cursor.fetchone()
    if row is None:
        raise NotFoundError(f"no biller {code!r}")
    return row


def _fetch_service(
    conn: psycopg.Connection, biller_code: str, service_id: UUID, *, lock: bool = False
) -> dict:
    """One biller_services row, refusing a service that belongs to another biller."""
    biller = _fetch_biller(conn, biller_code)
    query = (
        f"SELECT {SERVICE_ADMIN_COLUMNS} FROM biller_services "
        "WHERE id = %s AND biller_id = %s"
    )
    if lock:
        query += " FOR UPDATE"
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, (service_id, biller["id"]))
        row = cursor.fetchone()
    if row is None:
        raise NotFoundError(f"biller {biller_code!r} has no service {service_id}")
    return row


def require_service_of_biller(
    conn: psycopg.Connection, biller_code: str, service_id: UUID
) -> None:
    """The service exists and belongs to this biller, or NotFoundError.

    Public so a route that writes something about a service (a fee rule) can
    refuse a service id that belongs to a different biller, instead of trusting
    the path to agree with the body.
    """
    _fetch_service(conn, biller_code, service_id)


def _require_range(min_amount: Decimal, max_amount: Decimal) -> None:
    """The same rule the schema's CHECK enforces, said as a 400 instead of a 500."""
    if min_amount <= 0:
        raise ValidationError("a minimum amount must be positive")
    if max_amount < min_amount:
        raise ValidationError(
            f"the maximum amount {max_amount} is below the minimum {min_amount}"
        )


def create_biller(
    conn: psycopg.Connection,
    *,
    code: str,
    name: str,
    protocol: str,
    actor: audit.Actor,
    reason: str | None = None,
) -> AdminBiller:
    """Add one biller. Raises AlreadyExists for a code that is taken (US-07)."""
    with conn.transaction():
        try:
            # A savepoint: a duplicate must not poison the caller's transaction.
            with conn.transaction():
                row = conn.execute(
                    f"INSERT INTO billers (code, name, protocol) VALUES (%s, %s, %s) "
                    f"RETURNING {BILLER_ADMIN_COLUMNS}",
                    (code, name, protocol),
                ).fetchone()
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name != "billers_code_key":
                raise
            raise AlreadyExists(f"a biller with code {code!r} already exists") from error
        columns = BILLER_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        audit.record(
            conn,
            actor=actor,
            action="BILLER_CREATED",
            entity_type="BILLER",
            entity_id=code,
            after=_biller_state(row),
            reason=reason,
        )
    return _admin_biller(row)


def update_biller(
    conn: psycopg.Connection,
    code: str,
    *,
    name: str | None = None,
    protocol: str | None = None,
    actor: audit.Actor,
    reason: str | None = None,
) -> AdminBiller:
    """Change a biller's name or protocol. Nothing else about it is editable.

    ``active`` is not one of them: switching a biller off is its own action
    (``disable_biller``), so the audit log says which of the two happened.
    """
    with conn.transaction():
        before = _fetch_biller(conn, code, lock=True)
        row = conn.execute(
            f"UPDATE billers SET name = %s, protocol = %s WHERE id = %s "
            f"RETURNING {BILLER_ADMIN_COLUMNS}",
            (
                before["name"] if name is None else name,
                before["protocol"] if protocol is None else protocol,
                before["id"],
            ),
        ).fetchone()
        columns = BILLER_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        audit.record(
            conn,
            actor=actor,
            action="BILLER_UPDATED",
            entity_type="BILLER",
            entity_id=code,
            before=_biller_state(before),
            after=_biller_state(row),
            reason=reason,
        )
    return _admin_biller(row)


def disable_biller(
    conn: psycopg.Connection, code: str, *, actor: audit.Actor, reason: str | None = None
) -> AdminBiller:
    """Switch a biller off, so the catalogue stops offering it and it cannot be paid.

    Idempotent: switching off a biller that is already off changes nothing and
    still writes the audit row, because "who asked for this and when" is what the
    log is for, and the before and after say it was already off.
    """
    with conn.transaction():
        before = _fetch_biller(conn, code, lock=True)
        row = conn.execute(
            f"UPDATE billers SET active = false WHERE id = %s "
            f"RETURNING {BILLER_ADMIN_COLUMNS}",
            (before["id"],),
        ).fetchone()
        columns = BILLER_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        audit.record(
            conn,
            actor=actor,
            action="BILLER_DISABLED",
            entity_type="BILLER",
            entity_id=code,
            before=_biller_state(before),
            after=_biller_state(row),
            reason=reason,
        )
    return _admin_biller(row)


def enable_biller(
    conn: psycopg.Connection, code: str, *, actor: audit.Actor, reason: str | None = None
) -> AdminBiller:
    """Switch a biller back on, the way disable_biller switches it off.

    Its own route and its own audit action rather than ``active`` on a PATCH, so
    the log says which of the two happened. Idempotent: switching on a biller that
    is already on changes nothing and still writes the row.

    Raises NotFoundError.
    """
    with conn.transaction():
        before = _fetch_biller(conn, code, lock=True)
        row = conn.execute(
            f"UPDATE billers SET active = true WHERE id = %s "
            f"RETURNING {BILLER_ADMIN_COLUMNS}",
            (before["id"],),
        ).fetchone()
        columns = BILLER_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        audit.record(
            conn,
            actor=actor,
            action="BILLER_ENABLED",
            entity_type="BILLER",
            entity_id=code,
            before=_biller_state(before),
            after=_biller_state(row),
            reason=reason,
        )
    return _admin_biller(row)


def create_service(
    conn: psycopg.Connection,
    biller_code: str,
    *,
    name: str,
    min_amount: Decimal,
    max_amount: Decimal,
    required_fields: list[dict],
    fee_rule: FeeRuleSpec,
    actor: audit.Actor,
    reason: str | None = None,
) -> AdminService:
    """Add one service to a biller, with the fee rule that prices it.

    One transaction for both rows. A service with no rule is a service every
    payment to which fails (0002's own note), so the API does not create one:
    the price is part of what a service is, not a second step somebody can skip.
    """
    _require_range(min_amount, max_amount)
    with conn.transaction():
        biller = _fetch_biller(conn, biller_code)
        try:
            with conn.transaction():
                row = conn.execute(
                    "INSERT INTO biller_services "
                    "(biller_id, name, min_amount, max_amount, required_fields) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    f"RETURNING {SERVICE_ADMIN_COLUMNS}",
                    (biller["id"], name, min_amount, max_amount, Jsonb(required_fields)),
                ).fetchone()
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name != "biller_services_name_uk":
                raise
            raise AlreadyExists(
                f"biller {biller_code!r} already sells a service called {name!r}"
            ) from error
        columns = SERVICE_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        create_rule(
            conn,
            service_id=row["id"],
            spec=fee_rule,
            actor=actor,
            reason=reason or f"the fee that prices {biller_code} {name}",
        )
        audit.record(
            conn,
            actor=actor,
            action="SERVICE_CREATED",
            entity_type="SERVICE",
            entity_id=row["id"],
            after=_service_state(row),
            reason=reason,
        )
    return _admin_service(row, biller_code)


def update_service(
    conn: psycopg.Connection,
    biller_code: str,
    service_id: UUID,
    *,
    name: str | None = None,
    min_amount: Decimal | None = None,
    max_amount: Decimal | None = None,
    required_fields: list[dict] | None = None,
    actor: audit.Actor,
    reason: str | None = None,
) -> AdminService:
    """Change a service's name, range or input fields.

    The range is checked against the row as it will be, not against the request:
    raising the minimum above the stored maximum is refused like any other
    inverted range.
    """
    with conn.transaction():
        before = _fetch_service(conn, biller_code, service_id, lock=True)
        wanted = {
            "name": before["name"] if name is None else name,
            "min_amount": before["min_amount"] if min_amount is None else min_amount,
            "max_amount": before["max_amount"] if max_amount is None else max_amount,
        }
        _require_range(wanted["min_amount"], wanted["max_amount"])
        row = conn.execute(
            "UPDATE biller_services SET name = %s, min_amount = %s, max_amount = %s, "
            "required_fields = %s WHERE id = %s "
            f"RETURNING {SERVICE_ADMIN_COLUMNS}",
            (
                wanted["name"],
                wanted["min_amount"],
                wanted["max_amount"],
                Jsonb(before["required_fields"] if required_fields is None else required_fields),
                before["id"],
            ),
        ).fetchone()
        columns = SERVICE_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        audit.record(
            conn,
            actor=actor,
            action="SERVICE_UPDATED",
            entity_type="SERVICE",
            entity_id=row["id"],
            before=_service_state(before),
            after=_service_state(row),
            reason=reason,
        )
    return _admin_service(row, biller_code)


def disable_service(
    conn: psycopg.Connection,
    biller_code: str,
    service_id: UUID,
    *,
    actor: audit.Actor,
    reason: str | None = None,
) -> AdminService:
    """Switch a service off. The catalogue stops offering it; its fee rules stay."""
    with conn.transaction():
        before = _fetch_service(conn, biller_code, service_id, lock=True)
        row = conn.execute(
            f"UPDATE biller_services SET active = false WHERE id = %s "
            f"RETURNING {SERVICE_ADMIN_COLUMNS}",
            (before["id"],),
        ).fetchone()
        columns = SERVICE_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        audit.record(
            conn,
            actor=actor,
            action="SERVICE_DISABLED",
            entity_type="SERVICE",
            entity_id=row["id"],
            before=_service_state(before),
            after=_service_state(row),
            reason=reason,
        )
    return _admin_service(row, biller_code)


def enable_service(
    conn: psycopg.Connection,
    biller_code: str,
    service_id: UUID,
    *,
    actor: audit.Actor,
    reason: str | None = None,
) -> AdminService:
    """Switch a service back on, so the catalogue offers it and it can be paid again.

    Idempotent, and audited as its own action (US-07).

    Raises NotFoundError.
    """
    with conn.transaction():
        before = _fetch_service(conn, biller_code, service_id, lock=True)
        row = conn.execute(
            f"UPDATE biller_services SET active = true WHERE id = %s "
            f"RETURNING {SERVICE_ADMIN_COLUMNS}",
            (before["id"],),
        ).fetchone()
        columns = SERVICE_ADMIN_COLUMNS.split(", ")
        row = dict(zip(columns, row, strict=True))
        audit.record(
            conn,
            actor=actor,
            action="SERVICE_ENABLED",
            entity_type="SERVICE",
            entity_id=row["id"],
            before=_service_state(before),
            after=_service_state(row),
            reason=reason,
        )
    return _admin_service(row, biller_code)
