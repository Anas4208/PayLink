"""Apply the SQL files in db/migrations exactly once, in order.

Two commands, run from the repository root:

    python -m scripts.migrate up       apply every pending migration
    python -m scripts.migrate status   show what is applied and what is pending

Plain SQL files plus this module. No migration framework, no dependency beyond
psycopg 3, and no second place that reads DATABASE_URL: the connection comes
from src/core/db.py, the same one the app uses.

Conventions for db/migrations
-----------------------------
* One file per change, named ``NNNN_lower_snake_case.sql``: four digits, an
  underscore, a name of lowercase letters, digits and single underscores, then
  ``.sql``. ``0001_money_core.sql`` is the first, so the next files are
  ``0002_...``, ``0003_...`` and so on, zero-padded to four digits. The padding
  is what makes the order correct: ``0010`` sorts after ``0009``, ``10`` would
  sort before ``9``.
* The four-digit prefix is the version and files are applied in ascending
  version order.
* A version is applied once, ever. Its version, filename and sha256 go into
  ``schema_migrations`` in the same transaction as its SQL, so a crash leaves
  both or neither and a re-run skips it.
* Never edit, rename or renumber a file that has been applied anywhere. Every
  run compares the stored sha256 with the file on disk; a difference is
  reported as drift and nothing is applied. A fix is a new file
  (``0004_fix_....sql``), never an edit to an applied one.
* A file must not contain its own BEGIN or COMMIT: the runner wraps each file in
  one transaction. Line endings are not part of the checksum, so a Windows
  checkout of the same file is not drift.
* ``up`` only, no ``down``: in this project the way back is a new forward
  migration.

``schema_migrations`` is created by this runner, not by a migration file, because
the first file needs it to exist. It is migration bookkeeping, not part of the
domain schema.

Exit codes: 0 success, 1 failure (bad file, drift, database error), 2 usage.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import psycopg

from src.core import db

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"

FILENAME_PATTERN = re.compile(r"^(?P<version>\d{4})_(?P<name>[a-z0-9]+(?:_[a-z0-9]+)*)\.sql$")

# A line that opens or closes a transaction of its own. Commented-out ones are
# fine; a bare one is a mistake, because the runner owns the transaction.
TRANSACTION_CONTROL_PATTERN = re.compile(r"^\s*(BEGIN|COMMIT|ROLLBACK|SAVEPOINT)\b", re.IGNORECASE)

# Session-level advisory lock: two runners started at once (a deploy script and
# a developer, say) take turns instead of both seeing the same file as pending.
LOCK_KEY = 8_242_001_413

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
  version text PRIMARY KEY,
  filename text NOT NULL,
  checksum text NOT NULL,
  applied_at timestamptz NOT NULL DEFAULT now()
)
"""

APPLIED_SQL = "SELECT version, filename, checksum, applied_at FROM schema_migrations ORDER BY version"

INSERT_SQL = "INSERT INTO schema_migrations (version, filename, checksum) VALUES (%s, %s, %s)"


class MigrationError(RuntimeError):
    """A migration file or the applied history is not usable as it stands."""


@dataclass(frozen=True)
class Migration:
    """One file in db/migrations."""

    version: str
    filename: str
    sql: str
    checksum: str


@dataclass(frozen=True)
class Applied:
    """One row of schema_migrations."""

    filename: str
    checksum: str
    applied_at: datetime | None


def checksum_of(data: bytes) -> str:
    """sha256 of a file, with CRLF folded to LF so a Windows checkout matches."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def read_migration(path: Path) -> Migration:
    match = FILENAME_PATTERN.match(path.name)
    if match is None:
        raise MigrationError(
            f"{path.name}: a migration is named NNNN_lower_snake_case.sql, "
            "for example 0002_wallet_limits.sql"
        )
    data = path.read_bytes()
    try:
        sql = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MigrationError(f"{path.name}: not UTF-8 ({exc})") from exc
    for number, line in enumerate(sql.splitlines(), start=1):
        if TRANSACTION_CONTROL_PATTERN.match(line):
            raise MigrationError(
                f"{path.name} line {number}: {line.strip()} - the runner wraps each file "
                "in its own transaction, so a migration must not start or end one"
            )
    return Migration(
        version=match["version"],
        filename=path.name,
        sql=sql,
        checksum=checksum_of(data),
    )


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Every migration in ``directory``, in the order they must be applied."""
    if not directory.is_dir():
        raise MigrationError(f"no migrations directory at {directory}")
    migrations = [read_migration(path) for path in sorted(directory.glob("*.sql"))]
    seen: dict[str, str] = {}
    for migration in migrations:
        if migration.version in seen:
            raise MigrationError(
                f"{migration.filename} and {seen[migration.version]} both use version "
                f"{migration.version}; renumber the newer file"
            )
        seen[migration.version] = migration.filename
    return sorted(migrations, key=lambda migration: migration.version)


def table_exists(conn: psycopg.Connection) -> bool:
    # Unqualified on purpose: to_regclass follows search_path, so a database
    # whose tables live outside public (the migration tests use a scratch
    # schema) is read where the runner actually writes.
    row = conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()
    return bool(row and row[0])


def applied_rows(conn: psycopg.Connection) -> dict[str, Applied]:
    rows = conn.execute(APPLIED_SQL).fetchall()
    return {
        version: Applied(filename=filename, checksum=checksum, applied_at=applied_at)
        for version, filename, checksum, applied_at in rows
    }


def history(conn: psycopg.Connection) -> dict[str, Applied]:
    """What has been applied here, or nothing when the ledger is not there yet."""
    if not table_exists(conn):
        return {}
    return applied_rows(conn)


def ensure_table(conn: psycopg.Connection) -> None:
    conn.execute(CREATE_TABLE_SQL)


def check_history(applied: dict[str, Applied], migrations: Sequence[Migration]) -> None:
    """Refuse to apply anything when the history and the files disagree."""
    on_disk = {migration.version: migration for migration in migrations}
    problems: list[str] = []
    for version, row in sorted(applied.items()):
        migration = on_disk.get(version)
        if migration is None:
            problems.append(
                f"{version}: applied as {row.filename} but no file with that version is in "
                "db/migrations; restore the file (never renumber an applied migration)"
            )
        elif migration.checksum != row.checksum:
            problems.append(
                f"{version}: {migration.filename} changed after it was applied "
                f"(applied sha256 {row.checksum[:12]}, on disk {migration.checksum[:12]}); "
                "put the file back and make the change in a new migration"
            )
    if problems:
        raise MigrationError(
            "applied history does not match db/migrations:\n  " + "\n  ".join(problems)
        )


def pending(applied: dict[str, Applied], migrations: Sequence[Migration]) -> list[Migration]:
    return [migration for migration in migrations if migration.version not in applied]


def run_up(conn: psycopg.Connection, migrations: Sequence[Migration], out=sys.stdout) -> None:
    """Apply every pending migration. The report goes to ``out``; the exit code says success."""
    ensure_table(conn)
    applied = history(conn)
    check_history(applied, migrations)
    todo = pending(applied, migrations)
    if not todo:
        print(f"up to date: {len(applied)} applied, nothing pending", file=out)
        return

    highest_applied = max(applied, default=None)
    for migration in todo:
        if highest_applied is not None and migration.version < highest_applied:
            print(
                f"warning: {migration.filename} has a lower version than {highest_applied}, "
                "which is already applied; applying it now, out of order",
                file=out,
            )
        # One transaction per file: the SQL and its schema_migrations row commit
        # together, so the file is applied exactly once even if the process dies.
        with conn.transaction():
            conn.execute(migration.sql)
            conn.execute(INSERT_SQL, (migration.version, migration.filename, migration.checksum))
        print(f"applied {migration.filename}", file=out)
    print(f"applied {len(todo)} migration(s); {len(applied) + len(todo)} in total", file=out)


def run_status(conn: psycopg.Connection, migrations: Sequence[Migration], out=sys.stdout) -> None:
    """Print one line per migration: applied or pending."""
    print(f"migrations in {MIGRATIONS_DIR}", file=out)
    applied = history(conn)
    if not applied:
        print("schema_migrations is empty: nothing has been applied yet", file=out)
    print(f"{'VERSION':<8} {'STATE':<8} {'APPLIED AT':<20} FILENAME", file=out)
    for migration in migrations:
        row = applied.get(migration.version)
        if row is None:
            print(f"{migration.version:<8} {'pending':<8} {'-':<20} {migration.filename}", file=out)
        else:
            at = row.applied_at.strftime("%Y-%m-%d %H:%M:%S") if row.applied_at else "-"
            print(f"{migration.version:<8} {'applied':<8} {at:<20} {migration.filename}", file=out)
    orphans = sorted(set(applied) - {migration.version for migration in migrations})
    for version in orphans:
        print(
            f"{version:<8} {'applied':<8} {'-':<20} {applied[version].filename} "
            "(file missing from db/migrations)",
            file=out,
        )
    try:
        check_history(applied, migrations)
    except MigrationError as exc:
        print(f"drift: {exc}", file=out)
    print(f"{len(applied)} applied, {len(pending(applied, migrations))} pending", file=out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.migrate",
        description="Apply the SQL files in db/migrations exactly once, in order.",
    )
    parser.add_argument("command", choices=("up", "status"))
    args = parser.parse_args(argv)

    try:
        migrations = discover()
    except MigrationError as exc:
        print(f"migrate: {exc}", file=sys.stderr)
        return 1
    if not migrations:
        print(f"migrate: no .sql files in {MIGRATIONS_DIR}", file=sys.stderr)
        return 1

    try:
        conn = db.connect(autocommit=True)
    except (psycopg.Error, db.DatabaseNotConfigured) as exc:
        print(f"migrate: cannot connect: {exc}", file=sys.stderr)
        return 1

    try:
        # Session lock, not a transaction lock: the connection is autocommit, so
        # this holds until the unlock below or the connection closes.
        conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        if args.command == "up":
            run_up(conn, migrations)
        else:
            run_status(conn, migrations)
        return 0
    except MigrationError as exc:
        print(f"migrate: {exc}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"migrate: database error: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        except psycopg.Error:
            pass  # the connection is about to close, which releases it anyway
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
