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

from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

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
