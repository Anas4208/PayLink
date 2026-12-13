"""The runner against a real Postgres, not just its file rules.

Skipped unless PAYLINK_TEST_DATABASE_URL names a database, like the money-core
tests. Each test runs in a scratch schema of its own, so nothing here reads or
writes the tables in public.
"""

from __future__ import annotations

from io import StringIO
from uuid import uuid4

import psycopg
import pytest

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
