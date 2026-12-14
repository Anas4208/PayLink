"""Apply the SQL files in db/seeds, in order, to the database.

One command, run from the repository root, after the migrations:

    python -m scripts.seed

Compose's one-shot ``migrate`` service runs ``python -m scripts.migrate up``
and then this, so ``docker compose up --build`` on a fresh clone leaves a
database with the billers, their services and a fee rule for each one.

The seed exists because both the schema and the money core refuse to work
without it: ``0002_fee_rule_effective_from.sql`` stops while an active service
has no fee rule, and ``src/core/payments.py`` refuses to price a service with
no rule. A database without the seed is a database where every payment fails.

Conventions for db/seeds
------------------------
* One file per kind of reference data, named ``NNNN_lower_snake_case.sql``, the
  same naming as ``db/migrations``, and applied in ascending version order.
* A seed file is idempotent: every statement is an ``INSERT ... ON CONFLICT DO
  NOTHING`` or guarded by ``NOT EXISTS``, so a second run changes nothing and a
  row an admin edited is left as it is. Unlike a migration there is no applied
  history and no checksum, and editing a seed file is allowed: it is reference
  data that may be re-applied, not a schema change.
* A file must not contain its own BEGIN or COMMIT: the runner wraps each file in
  one transaction, so a file that fails leaves nothing behind.
* Seeds run after migrations, never before: they insert into tables the
  migrations create.

Exit codes: 0 success, 1 failure (bad file, database error), 2 usage.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import psycopg

from scripts.migrate import LOCK_KEY, MigrationError
from src.core import db

SEEDS_DIR = Path(__file__).resolve().parent.parent / "db" / "seeds"

FILENAME_PATTERN = re.compile(r"^(?P<version>\d{4})_(?P<name>[a-z0-9]+(?:_[a-z0-9]+)*)\.sql$")

TRANSACTION_CONTROL_PATTERN = re.compile(
    r"^\s*(BEGIN|COMMIT|ROLLBACK|SAVEPOINT)\b", re.IGNORECASE
)

# The tables a seed writes, in the order the counts read best. Only used for the
# "what changed" line, so a table added later without being listed here is not
# an error: it is simply not counted.
COUNTED_TABLES = ("billers", "biller_services", "fee_rules")


@dataclass(frozen=True)
class Seed:
    """One file in db/seeds."""

    version: str
    filename: str
    sql: str


def read_seed(path: Path) -> Seed:
    match = FILENAME_PATTERN.match(path.name)
    if match is None:
        raise MigrationError(
            f"{path.name}: a seed is named NNNN_lower_snake_case.sql, "
            "for example 0002_promotions.sql"
        )
    try:
        sql = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise MigrationError(f"{path.name}: not UTF-8 ({exc})") from exc
    for number, line in enumerate(sql.splitlines(), start=1):
        if TRANSACTION_CONTROL_PATTERN.match(line):
            raise MigrationError(
                f"{path.name} line {number}: {line.strip()} - the runner wraps each file "
                "in its own transaction, so a seed must not start or end one"
            )
    return Seed(version=match["version"], filename=path.name, sql=sql)


def discover(directory: Path = SEEDS_DIR) -> list[Seed]:
    """Every seed in ``directory``, in the order they must be applied."""
    if not directory.is_dir():
        raise MigrationError(f"no seeds directory at {directory}")
    seeds = [read_seed(path) for path in sorted(directory.glob("*.sql"))]
    seen: dict[str, str] = {}
    for seed in seeds:
        if seed.version in seen:
            raise MigrationError(
                f"{seed.filename} and {seen[seed.version]} both use version "
                f"{seed.version}; renumber the newer file"
            )
        seen[seed.version] = seed.filename
    return sorted(seeds, key=lambda seed: seed.version)


def counts(conn: psycopg.Connection) -> dict[str, int]:
    """How many rows each seeded table holds now."""
    return {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in COUNTED_TABLES
    }


def run(
    conn: psycopg.Connection, seeds: Sequence[Seed] | None = None, out=sys.stdout
) -> dict[str, int]:
    """Apply every seed in order and report what the database gained.

    The connection may be autocommit or not: each file gets a transaction of its
    own, so a file that fails rolls back alone and the ones before it stay.
    """
    todo = list(seeds) if seeds is not None else discover()
    before = counts(conn)
    for seed in todo:
        with conn.transaction():
            conn.execute(seed.sql)
        print(f"seeded {seed.filename}", file=out)
    after = counts(conn)
    gained = {table: after[table] - before[table] for table in after}
    print(
        "seeded {billers} biller(s), {biller_services} service(s), "
        "{fee_rules} fee rule(s)".format(**gained),
        file=out,
    )
    if not any(gained.values()):
        print("nothing to do: the reference data was already there", file=out)
    return after


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.seed",
        description="Apply the SQL files in db/seeds, in order, to the database.",
    )
    parser.parse_args(argv)

    try:
        seeds = discover()
    except MigrationError as exc:
        print(f"seed: {exc}", file=sys.stderr)
        return 1
    if not seeds:
        print(f"seed: no .sql files in {SEEDS_DIR}", file=sys.stderr)
        return 1

    try:
        conn = db.connect(autocommit=True)
    except (psycopg.Error, db.DatabaseNotConfigured) as exc:
        print(f"seed: cannot connect: {exc}", file=sys.stderr)
        return 1

    try:
        # The same session lock as the migration runner: a deploy and a
        # developer seeding at once take turns instead of both inserting.
        conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        run(conn, seeds)
        return 0
    except MigrationError as exc:
        print(f"seed: {exc}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"seed: database error: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        except psycopg.Error:
            pass  # the connection is about to close, which releases it anyway
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
