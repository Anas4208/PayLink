"""Load the deployment seed into the database named by DATABASE_URL.

Idempotent: a biller is matched on its code, a service on its biller and name,
and a fee rule on its service, kind and params, so running it twice changes
nothing. A rule's effective_from is the day the seed runs, which is the day the
service starts being priceable.

    $ DATABASE_URL=... python -m scripts.seed
"""

from __future__ import annotations

import sys
from decimal import Decimal
from io import StringIO

import psycopg
from psycopg.types.json import Jsonb

from db.seed import BILLERS, SERVICES
from src.core import db as core_db


def seed(connection: psycopg.Connection, out: StringIO | None = None) -> None:
    """Insert the billers, their services and one rule per service."""
    stream = out if out is not None else sys.stdout

    for biller in BILLERS:
        connection.execute(
            "INSERT INTO billers (code, name, protocol) VALUES (%s, %s, %s) "
            "ON CONFLICT (code) DO NOTHING",
            (biller.code, biller.name, biller.protocol),
        )

    for service in SERVICES:
        biller_id = connection.execute(
            "SELECT id FROM billers WHERE code = %s", (service.biller_code,)
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO biller_services "
            "(biller_id, name, min_amount, max_amount, required_fields) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (biller_id, name) DO NOTHING",
            (
                biller_id,
                service.name,
                Decimal(service.min_amount),
                Decimal(service.max_amount),
                Jsonb(list(service.required_fields)),
            ),
        )
        service_id = connection.execute(
            "SELECT id FROM biller_services WHERE biller_id = %s AND name = %s",
            (biller_id, service.name),
        ).fetchone()[0]

        for rule in service.rules:
            connection.execute(
                """
                INSERT INTO fee_rules
                       (service_id, kind, params, promo_start, promo_end, effective_from)
                SELECT %s, %s, %s, %s, %s, CURRENT_DATE
                 WHERE NOT EXISTS (
                       SELECT 1 FROM fee_rules
                        WHERE service_id = %s AND kind = %s AND params = %s)
                """,
                (
                    service_id,
                    rule.kind,
                    Jsonb(rule.params),
                    rule.promo_start,
                    rule.promo_end,
                    service_id,
                    rule.kind,
                    Jsonb(rule.params),
                ),
            )

        stream.write(f"seeded {service.biller_code}: {service.name}\n")


def main() -> int:
    connection = core_db.connect(autocommit=True)
    try:
        seed(connection)
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
