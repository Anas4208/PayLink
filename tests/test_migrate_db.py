"""The runner against a real Postgres, not just its file rules.

Skipped unless PAYLINK_TEST_DATABASE_URL names a database, like the money-core
tests. Each test runs in a scratch schema of its own, so nothing here reads or
writes the tables in public.
"""

from __future__ import annotations

from datetime import date
from io import StringIO
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from scripts.migrate import MigrationError, discover, run_up
from src.core import db


@pytest.fixture()
def scratch(db_url, monkeypatch):
    """A schema of its own, and DATABASE_URL pointing at it."""
    schema = f"migrate_test_{uuid4().hex[:8]}"
    with psycopg.connect(db_url, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
        separator = "&" if "?" in db_url else "?"
        monkeypatch.setenv(db.DATABASE_URL_ENV, f"{db_url}{separator}options=-csearch_path%3D{schema}")
        try:
            yield schema
        finally:
            admin.execute(f'DROP SCHEMA "{schema}" CASCADE')


def write(directory, name: str, body: str) -> None:
    (directory / name).write_text(f"-- test migration\n{body}\n", encoding="utf-8")


def apply(migrations, out: StringIO) -> None:
    connection = db.connect(autocommit=True)
    try:
        run_up(connection, migrations, out=out)
    finally:
        connection.close()


def tables(conn, schema: str) -> set[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (schema,)
    ).fetchall()
    return {name for (name,) in rows}


def test_up_applies_each_file_once_and_records_it(scratch, tmp_path):
    write(tmp_path, "0002_scratch_one.sql", "CREATE TABLE scratch_one (id int);")
    write(tmp_path, "0003_scratch_two.sql", "CREATE TABLE scratch_two (id int);")
    migrations = discover(tmp_path)

    out = StringIO()
    apply(migrations, out)
    assert "applied 0002_scratch_one.sql" in out.getvalue()

    again = StringIO()
    apply(migrations, again)
    assert "up to date: 2 applied, nothing pending" in again.getvalue()

    with psycopg.connect(db.database_url()) as conn:
        assert {"schema_migrations", "scratch_one", "scratch_two"} <= tables(conn, scratch)
        rows = conn.execute(
            "SELECT version, filename, applied_at IS NOT NULL FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert [row[0] for row in rows] == ["0002", "0003"]
    assert rows[0][2] is True


def test_up_refuses_to_apply_when_an_applied_file_changed(scratch, tmp_path):
    write(tmp_path, "0002_scratch_one.sql", "CREATE TABLE scratch_one (id int);")
    apply(discover(tmp_path), StringIO())

    write(tmp_path, "0002_scratch_one.sql", "CREATE TABLE scratch_one (id bigint);")
    with pytest.raises(MigrationError, match="changed after it was applied"):
        apply(discover(tmp_path), StringIO())

    with psycopg.connect(db.database_url()) as conn:
        row = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()
    assert row[0] == 1


def test_a_failing_file_leaves_neither_its_table_nor_its_row(scratch, tmp_path):
    write(tmp_path, "0002_broken.sql", "CREATE TABLE scratch_broken (id int) NOT NULL;")

    with pytest.raises(psycopg.Error):
        apply(discover(tmp_path), StringIO())

    with psycopg.connect(db.database_url()) as conn:
        assert "scratch_broken" not in tables(conn, scratch)
        row = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()
    assert row[0] == 0


def a_service(conn) -> str:
    """One biller and one service, so a fee_rules row has its foreign keys."""
    biller = conn.execute(
        "INSERT INTO billers (code, name, protocol) VALUES ('MIGTEST', 'Mig', 'REST_ASYNC') "
        "RETURNING id"
    ).fetchone()[0]
    return conn.execute(
        "INSERT INTO biller_services (biller_id, name) VALUES (%s, 'S') RETURNING id",
        (biller,),
    ).fetchone()[0]


def test_effective_from_is_filled_in_for_rows_that_do_not_name_one(scratch):
    apply(discover(), StringIO())

    with psycopg.connect(db.database_url(), autocommit=True) as conn:
        service = a_service(conn)
        # Asked of PostgreSQL, not of Python: the default is the database's
        # CURRENT_DATE, and the two clocks need not agree.
        today = conn.execute(
            "INSERT INTO fee_rules (service_id, kind, params) VALUES (%s, 'FIXED', %s) "
            "RETURNING effective_from = CURRENT_DATE",
            (service, Jsonb({"fee": "2.50"})),
        ).fetchone()[0]

    assert today is True


def test_an_existing_rule_keeps_the_day_it_was_written(scratch, tmp_path):
    # The runner checks the applied history against the files it is given, so the
    # two steps get a directory of their own: 0001, then a row that predates
    # effective_from, then 0002 on top.
    source = Path(__file__).resolve().parents[1] / "db" / "migrations"
    for name in ("0001_money_core.sql", "0002_fee_rule_effective_from.sql"):
        (tmp_path / name).write_bytes((source / name).read_bytes())

    first = [m for m in discover(tmp_path) if m.version == "0001"]
    apply(first, StringIO())

    with psycopg.connect(db.database_url(), autocommit=True) as conn:
        service = a_service(conn)
        conn.execute(
            "INSERT INTO fee_rules (service_id, kind, params, created_at) "
            "VALUES (%s, 'FIXED', %s, '2026-01-05T10:00:00+00:00')",
            (service, Jsonb({"fee": "2.50"})),
        )

    apply(discover(tmp_path), StringIO())

    with psycopg.connect(db.database_url(), autocommit=True) as conn:
        backfilled = conn.execute(
            "SELECT effective_from FROM fee_rules WHERE service_id = %s", (service,)
        ).fetchone()[0]

    assert backfilled == date(2026, 1, 5)


def test_a_promotion_without_an_end_is_refused_by_the_database(scratch):
    apply(discover(), StringIO())

    with psycopg.connect(db.database_url(), autocommit=True) as conn:
        service = a_service(conn)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO fee_rules (service_id, kind, params, promo_start) "
                "VALUES (%s, 'FIXED', %s, CURRENT_DATE)",
                (service, Jsonb({"fee": "2.50"})),
            )
