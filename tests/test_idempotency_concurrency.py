"""Two requests with one Idempotency-Key, at the same time (US-11, NFR-1).

The sequential replay was covered: same key, same body, the stored payment comes
back. The concurrent one was not, and the live run on 16 Dec found it: three
parallel POST /payments/pay with one key answered one 200 and two
``500 database_unavailable``, because ``_insert_payment`` only caught the unique
violation on the reference and let the one on ``payments_idem_uk`` fall through
to the generic database handler.

A retry on a slow network is exactly the case US-11 exists for, so it must answer
with the stored payment. These tests use two real connections and a real race,
not a patched one: the winner inserts and holds its transaction open while the
loser inserts the same key.
"""

from __future__ import annotations

import threading
from decimal import Decimal

import psycopg
import pytest
from conftest import AMOUNT, count, fund_wallet

from src.core.errors import IdempotencyConflict
from src.core.payments import create_payment
from src.core.types import CreateResult, NewPayment


@pytest.fixture()
def wired(monkeypatch, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    return db_url


def command(seeded, *, key: str = "race-1", request_hash: str = "hash-race-1") -> NewPayment:
    return NewPayment(
        customer_id=seeded.customer_id,
        service_id=seeded.service_id,
        amount=AMOUNT,
        account="01001234567",
        idempotency_key=key,
        request_hash=request_hash,
    )


def test_a_request_that_loses_the_race_gets_the_stored_payment(wired, conn, seeded):
    """One insert wins, the other is the replay it would have been a moment later."""
    fund_wallet(conn, seeded.customer_wallet, Decimal("1000.00"))

    winner = psycopg.connect(wired, autocommit=False)
    loser = psycopg.connect(wired, autocommit=False)
    inserted = threading.Event()
    loser_ready = threading.Event()
    results: dict[str, object] = {}

    def first() -> None:
        try:
            results["first"] = create_payment(winner, command(seeded))
        except Exception as error:  # pragma: no cover - the failure this test is for
            results["first"] = error
        finally:
            inserted.set()
            # Hold the row uncommitted until the other request has started, so its
            # insert really does meet the unique index.
            loser_ready.wait(timeout=20)
            winner.commit()
            winner.close()

    def second() -> None:
        loser_ready.set()
        try:
            results["second"] = create_payment(loser, command(seeded))
        except Exception as error:  # pragma: no cover - the failure this test is for
            results["second"] = error
        finally:
            loser.rollback()
            loser.close()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    threads[0].start()
    assert inserted.wait(timeout=20), "the first request never inserted its payment"
    threads[1].start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "a request hung on the unique index"

    assert isinstance(results["first"], CreateResult), results["first"]
    assert results["first"].replayed is False
    assert isinstance(results["second"], CreateResult), results["second"]
    assert results["second"].replayed is True
    assert results["second"].payment.id == results["first"].payment.id
    assert count(conn, "payments") == 1


def test_the_losing_request_still_conflicts_when_the_body_differs(wired, conn, seeded):
    """One key, two different bodies: 409, whichever request got there first."""
    fund_wallet(conn, seeded.customer_wallet, Decimal("1000.00"))

    winner = psycopg.connect(wired, autocommit=False)
    loser = psycopg.connect(wired, autocommit=False)
    inserted = threading.Event()
    loser_ready = threading.Event()
    results: dict[str, object] = {}

    def first() -> None:
        try:
            results["first"] = create_payment(winner, command(seeded))
        finally:
            inserted.set()
            loser_ready.wait(timeout=20)
            winner.commit()
            winner.close()

    def second() -> None:
        loser_ready.set()
        try:
            results["second"] = create_payment(
                loser, command(seeded, request_hash="a-different-body")
            )
        except Exception as error:
            results["second"] = error
        finally:
            loser.rollback()
            loser.close()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    threads[0].start()
    assert inserted.wait(timeout=20), "the first request never inserted its payment"
    threads[1].start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "a request hung on the unique index"

    assert isinstance(results["first"], CreateResult), results["first"]
    assert isinstance(results["second"], IdempotencyConflict), results["second"]
    assert count(conn, "payments") == 1
