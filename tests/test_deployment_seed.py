"""The deployment seed: the billers that ship, and a fee for every service.

The pure tests read db/seed.py, so they run anywhere. The database tests apply
the migrations to a schema of their own, run the seeder, and then ask the
database on an ordinary day whether every active service can be priced.
"""

from __future__ import annotations

from decimal import Decimal
from io import StringIO
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from db.seed import BILLERS, SERVICES, ServiceSeed
from scripts.migrate import discover, run_up
from scripts.seed import seed as run_seed
from src.billers.registry import BILLER_CLASSES
from src.core import db

ROOT = Path(__file__).resolve().parents[1]


def service(biller_code: str) -> ServiceSeed:
    for candidate in SERVICES:
        if candidate.biller_code == biller_code:
            return candidate
    raise AssertionError(f"no seeded service for {biller_code!r}")


def test_every_biller_that_ships_is_in_the_deployment_seed():
    shipped = set(BILLER_CLASSES)
    seeded = {biller.code for biller in BILLERS}
    assert shipped <= seeded, f"shipped but not seeded: {sorted(shipped - seeded)}"


def test_every_seeded_service_has_a_fee_rule():
    for seeded in SERVICES:
        assert seeded.rules, f"{seeded.name} has no fee rule"


def test_no_seeded_rule_starts_a_promo_without_an_end():
    for seeded in SERVICES:
        for rule in seeded.rules:
            if rule.promo_start is not None:
                assert rule.promo_end is not None, f"{seeded.name}: open promotion"


def test_a_zero_fee_is_only_seeded_where_the_service_is_free():
    for seeded in SERVICES:
        for rule in seeded.rules:
            charged = rule.kind == "FIXED" and Decimal(rule.params["fee"]) == Decimal("0")
            if charged:
                assert rule.free, f"{seeded.name} is seeded free without saying so"
                assert rule.source, f"{seeded.name} is free with no source"


def test_every_seeded_fee_names_where_the_value_is_documented():
    for seeded in SERVICES:
        for rule in seeded.rules:
            assert rule.source, f"{seeded.name}: {rule.kind} has no source"
            cited = ROOT / rule.source.split()[0].rstrip(":")
            assert cited.is_file(), f"{seeded.name}: {rule.source}"


def test_the_seeded_limits_are_the_documented_five_to_ten_thousand():
    # docs/requirements.md section 3, and the brief: 5 EGP to 10,000 EGP.
    for seeded in SERVICES:
        assert Decimal(seeded.min_amount) == Decimal("5.00"), seeded.name
        assert Decimal(seeded.max_amount) == Decimal("10000.00"), seeded.name


@pytest.fixture()
def scratch(db_url, monkeypatch):
    """A schema of its own, with the migrations applied, for the seed to fill."""
    schema = f"seed_test_{uuid4().hex[:8]}"
    with psycopg.connect(db_url, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
        separator = "&" if "?" in db_url else "?"
        monkeypatch.setenv(
            db.DATABASE_URL_ENV, f"{db_url}{separator}options=-csearch_path%3D{schema}"
        )
        try:
            connection = db.connect(autocommit=True)
            try:
                run_up(connection, discover(), out=StringIO())
            finally:
                connection.close()
            yield schema
        finally:
            admin.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_every_active_service_can_be_priced_on_an_ordinary_day(scratch):
    connection = db.connect(autocommit=True)
    try:
        run_seed(connection, out=StringIO())

        unpriceable = connection.execute(
            """
            SELECT s.name
              FROM biller_services s
             WHERE s.active
               AND NOT EXISTS (
                   SELECT 1 FROM fee_rules r
                    WHERE r.service_id = s.id
                      AND r.effective_from <= CURRENT_DATE
               )
            """
        ).fetchall()
        assert unpriceable == []

        open_promos = connection.execute(
            "SELECT count(*) FROM fee_rules "
            "WHERE promo_start IS NOT NULL AND promo_end IS NULL"
        ).fetchone()[0]
        assert open_promos == 0

        services = connection.execute(
            "SELECT count(*) FROM biller_services WHERE active"
        ).fetchone()[0]
    finally:
        connection.close()

    assert services == len(SERVICES)


def test_the_deployment_seed_can_be_run_twice(scratch):
    connection = db.connect(autocommit=True)
    try:
        run_seed(connection, out=StringIO())
        first = counts(connection)
        run_seed(connection, out=StringIO())
        assert counts(connection) == first
    finally:
        connection.close()


def counts(connection) -> tuple[int, int, int]:
    def one(table: str) -> int:
        return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    return (one("billers"), one("biller_services"), one("fee_rules"))
