"""The re-query path: check_status at 1, 5 and 15 minutes.

A payment that reached SENT_TO_BILLER or UNKNOWN is not settled: the answer may
still be coming. The poller asks the biller again on the schedule the schema
promises and applies whatever comes back through the same apply_biller_outcome
the callback uses.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import psycopg
import pytest
from conftest import (
    AMOUNT,
    FEE,
    REFERENCE,
    TOTAL,
    payment_row,
    payment_state,
    set_next_check,
)

from scripts import poll as poll_script
from src.billers import DEFAULT_DEADLINE_SECONDS, BillerInterface, BillerTimeout
from src.billers.models import BillerOutcome, PaymentResult
from src.core import polling
from src.core.types import PaymentState


class ScriptedBiller(BillerInterface):
    """A biller whose check_status answer the test decides, per reference."""

    code = "TOPUPNET"
    name = "Scripted"

    def __init__(self, results: dict[str, PaymentResult], error: Exception | None = None):
        self.results = results
        self.error = error
        self.calls: list[str] = []

    def inquiry(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise NotImplementedError

    def pay(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise NotImplementedError

    def check_status(self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        self.calls.append(reference)
        if self.error is not None:
            raise self.error
        return self.results[reference]


def answer(
    outcome: BillerOutcome,
    *,
    reference: str = REFERENCE,
    amount: Decimal = AMOUNT,
    message: str | None = None,
) -> PaymentResult:
    return PaymentResult(
        biller="TOPUPNET",
        reference=reference,
        outcome=outcome,
        amount=amount,
        biller_reference="TU-F093C93015",
        error_message=message,
    )


def seconds_until(moment: datetime | None) -> float | None:
    if moment is None:
        return None
    return (moment - datetime.now(timezone.utc)).total_seconds()


# --- which payments are due -------------------------------------------------


def test_due_payments_lists_only_open_payments_whose_time_has_come(conn, make_payment):
    due = make_payment(reference="PL000000000D01")
    set_next_check(conn, due, minutes=-1)
    later = make_payment(reference="PL000000000D02")
    set_next_check(conn, later, minutes=5)
    finished = make_payment(reference="PL000000000D03")
    set_next_check(conn, finished, minutes=-1)
    conn.execute("UPDATE payments SET state = 'COMPLETED' WHERE id = %s", (finished,))
    unscheduled = make_payment(reference="PL000000000D04")

    assert [payment.id for payment in polling.due_payments(conn)] == [due]
    assert unscheduled is not None


def test_due_payments_respects_the_limit(conn, make_payment):
    for index in range(3):
        payment_id = make_payment(reference=f"PL000000000L0{index}")
        set_next_check(conn, payment_id, minutes=-5 + index)

    assert len(polling.due_payments(conn, limit=2)) == 2


# --- one re-query -----------------------------------------------------------


def test_poll_payment_completes_a_sent_payment(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=0)
    biller = ScriptedBiller({REFERENCE: answer(BillerOutcome.ACCEPTED)})

    payment = polling.poll_payment(conn, payment_id, biller)

    assert biller.calls == [REFERENCE]
    assert payment.state is PaymentState.COMPLETED
    row = payment_row(conn, payment_id)
    assert row["next_check_at"] is None
    assert row["check_attempts"] == 1
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == FEE


def test_poll_payment_keeps_a_pending_payment_waiting(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=0)
    biller = ScriptedBiller({REFERENCE: answer(BillerOutcome.PENDING)})

    payment = polling.poll_payment(conn, payment_id, biller)

    assert payment.state is PaymentState.SENT_TO_BILLER
    row = payment_row(conn, payment_id)
    assert row["check_attempts"] == 1
    assert 240 < seconds_until(row["next_check_at"]) <= 301
    assert ledger(seeded.customer_wallet, "HELD") == TOTAL


def test_poll_payment_moves_a_silent_biller_to_unknown(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=0)
    biller = ScriptedBiller({}, error=BillerTimeout("no answer in 10s"))

    payment = polling.poll_payment(conn, payment_id, biller)

    assert payment.state is PaymentState.UNKNOWN
    row = payment_row(conn, payment_id)
    assert row["check_attempts"] == 1
    assert row["next_check_at"] is not None
    assert ledger(seeded.customer_wallet, "HELD") == TOTAL  # the hold stays


def test_poll_payment_refunds_a_rejected_payment(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=0)
    biller = ScriptedBiller(
        {REFERENCE: answer(BillerOutcome.REJECTED, message="the biller refused it")}
    )

    payment = polling.poll_payment(conn, payment_id, biller)

    assert payment.state is PaymentState.REFUNDED
    assert payment_row(conn, payment_id)["next_check_at"] is None
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")


def test_poll_payment_gives_up_after_the_last_rung(conn, seeded, make_payment, ledger):
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=0, attempts=2)  # the third and last rung
    biller = ScriptedBiller({REFERENCE: answer(BillerOutcome.PENDING)})

    payment = polling.poll_payment(conn, payment_id, biller)

    assert payment.state is PaymentState.SENT_TO_BILLER
    row = payment_row(conn, payment_id)
    assert row["check_attempts"] == 3
    assert row["next_check_at"] is None
    assert ledger(seeded.customer_wallet, "HELD") == TOTAL


def test_poll_payment_leaves_a_finished_payment_alone(conn, make_payment):
    payment_id = make_payment()
    conn.execute("UPDATE payments SET state = 'COMPLETED' WHERE id = %s", (payment_id,))
    biller = ScriptedBiller({REFERENCE: answer(BillerOutcome.ACCEPTED)})

    payment = polling.poll_payment(conn, payment_id, biller)

    assert biller.calls == []
    assert payment.state is PaymentState.COMPLETED


def test_poll_payment_survives_a_worker_that_got_there_first(conn, make_payment):
    """A callback can settle the payment between the read and the answer."""
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=0)

    class RacingBiller(ScriptedBiller):
        def check_status(self, reference, *, deadline_seconds=DEFAULT_DEADLINE_SECONDS):
            conn.execute(
                "UPDATE payments SET state = 'REFUNDED' WHERE id = %s", (payment_id,)
            )
            return super().check_status(reference, deadline_seconds=deadline_seconds)

    biller = RacingBiller({REFERENCE: answer(BillerOutcome.ACCEPTED)})

    payment = polling.poll_payment(conn, payment_id, biller)

    assert payment.state is PaymentState.REFUNDED
    assert payment_row(conn, payment_id)["next_check_at"] is None


# --- one pass over everything due -------------------------------------------


def test_poll_due_checks_every_due_payment_and_tallies(conn, seeded, make_payment):
    accepted = make_payment(reference="PL000000000A01")
    set_next_check(conn, accepted, minutes=-1)
    pending = make_payment(reference="PL000000000B02")
    set_next_check(conn, pending, minutes=-1)
    biller = ScriptedBiller(
        {
            "PL000000000A01": answer(BillerOutcome.ACCEPTED, reference="PL000000000A01"),
            "PL000000000B02": answer(BillerOutcome.PENDING, reference="PL000000000B02"),
        }
    )

    summary = polling.poll_due(conn, {"TOPUPNET": biller})

    assert summary.checked == 2
    assert summary.completed == 1
    assert summary.failed == 0
    assert summary.still_waiting == 1
    assert summary.gave_up == 0
    assert sorted(biller.calls) == ["PL000000000A01", "PL000000000B02"]
    assert "checked 2" in summary.report()
    assert payment_state(conn, accepted) == PaymentState.COMPLETED.value
    assert payment_state(conn, pending) == PaymentState.SENT_TO_BILLER.value


def test_poll_due_counts_a_payment_it_gave_up_on(conn, seeded, make_payment):
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=-1, attempts=2)
    biller = ScriptedBiller({REFERENCE: answer(BillerOutcome.PENDING)})

    summary = polling.poll_due(conn, {"TOPUPNET": biller})

    assert summary.gave_up == 1
    assert summary.still_waiting == 0


# --- the entry point --------------------------------------------------------


def test_poll_due_refuses_a_connection_that_would_never_commit(db_url, seeded, make_payment):
    make_payment()
    with psycopg.connect(db_url) as plain:
        with pytest.raises(ValueError, match="autocommit"):
            polling.poll_due(plain, {"TOPUPNET": ScriptedBiller({})})


def test_poll_main_runs_one_pass(monkeypatch, capsys, conn, seeded, make_payment, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    payment_id = make_payment()
    set_next_check(conn, payment_id, minutes=-1)

    assert poll_script.main([]) == 0

    output = capsys.readouterr().out
    assert "checked 1" in output
    # TopUpNet's fake has no record of this reference, so the answer is UNKNOWN
    # and the payment keeps its hold and its next check.
    assert payment_state(conn, payment_id) == PaymentState.UNKNOWN.value
    assert payment_row(conn, payment_id)["next_check_at"] is not None


def test_poll_main_honours_the_limit(monkeypatch, capsys, conn, seeded, make_payment, db_url):
    monkeypatch.setenv("DATABASE_URL", db_url)
    for index in range(2):
        payment_id = make_payment(reference=f"PL000000000M0{index}")
        set_next_check(conn, payment_id, minutes=-1)

    assert poll_script.main(["--limit", "1"]) == 0

    assert "checked 1" in capsys.readouterr().out


def test_poll_main_refuses_to_run_without_a_database(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert poll_script.main([]) == 1

    assert "cannot connect" in capsys.readouterr().err
