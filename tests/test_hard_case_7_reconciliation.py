"""Hard case 7: the settlement file lists a payment PayLink has as Failed.

Brief section 2.7, case 7, verbatim: "The nightly settlement file lists a payment
PayLink has as Failed | The difference is flagged in the reconciliation report for
support to review." US-29 is the same story as a requirement, and it fixes the
three differences a nightly pass must list: in the file but not Completed,
Completed but not in the file, and an amount mismatch. Its second line is the
rule this file is mostly about: a payment the file lists and PayLink has as
Failed is flagged for support, not changed automatically.

The settlement file is CSV with a header row, the shape NetCo's own result files
already use in this repository (src/billers/netco.py): one row per payment,
keyed by our reference. It carries an amount as well, because US-29 asks for an
amount mismatch and NetCo's result file has no amount to compare.
"""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal

import pytest
from conftest import (
    count,
    event_states,
    payment_row,
    payment_state,
)

from src.core import settlement

TODAY = date.today()
SETTLED_REFERENCE = "PL7F3A9C2E4B18"
OTHER_REFERENCE = "PL0B1C2D3E4F5A"
FIELDS = ("reference", "amount", "currency", "biller_reference")


def a_settlement_file(tmp_path, rows, *, fields=FIELDS):
    """A settlement file on disk, in the format the module documents."""
    path = tmp_path / "results-2026-12-16.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        for row in rows:
            writer.writerow(row)
    return path


def reconcile_file(conn, path, *, biller_code="TOPUPNET", settled_on=TODAY):
    return settlement.reconcile(
        conn, settlement.read_settlement_file(path), biller_code=biller_code, settled_on=settled_on
    )


# --- the case as the brief writes it ---------------------------------------


def test_a_payment_the_file_lists_and_paylink_has_failed_is_flagged(
    conn, seeded, make_payment, tmp_path
):
    payment_id = make_payment(reference=SETTLED_REFERENCE, state="FAILED", amount=Decimal("90.00"))
    path = a_settlement_file(tmp_path, [(SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001")])

    report = reconcile_file(conn, path)

    assert report.has_differences
    assert len(report.in_file_not_completed) == 1
    difference = report.in_file_not_completed[0]
    assert difference.difference_type == settlement.IN_FILE_NOT_COMPLETED
    assert difference.reference == SETTLED_REFERENCE
    assert difference.payment_id == payment_id
    assert difference.payment_state == "FAILED"
    assert difference.biller_reference == "AQ-0001"
    assert difference.review_status == settlement.PENDING_REVIEW
    assert "review" in difference.action.lower()
    assert report.completed_not_in_file == []
    assert report.amount_mismatch == []


def test_the_flagged_payment_is_not_changed_automatically(
    conn, seeded, make_payment, tmp_path
):
    """US-29: flagged for support review, and nothing else happens to it."""
    payment_id = make_payment(reference=SETTLED_REFERENCE, state="FAILED", amount=Decimal("90.00"))
    before = payment_row(conn, payment_id)
    events_before = event_states(conn, payment_id)
    ledger_before = count(conn, "ledger_entries")
    path = a_settlement_file(tmp_path, [(SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001")])

    reconcile_file(conn, path)

    assert payment_state(conn, payment_id) == "FAILED"
    assert payment_row(conn, payment_id) == before
    assert event_states(conn, payment_id) == events_before
    assert count(conn, "ledger_entries") == ledger_before


def test_a_reference_the_file_lists_that_paylink_never_saw_is_flagged_too(
    conn, seeded, tmp_path
):
    path = a_settlement_file(tmp_path, [("PLFFFFFFFFFFFF", "12.00", "EGP", "AQ-9999")])

    report = reconcile_file(conn, path)

    assert len(report.in_file_not_completed) == 1
    difference = report.in_file_not_completed[0]
    assert difference.payment_id is None
    assert difference.payment_state is None
    assert "no payment" in difference.action.lower()


def test_a_payment_the_file_lists_that_paylink_holds_as_unknown_is_flagged(
    conn, seeded, make_payment, tmp_path
):
    """Only Completed is settled; Unknown in the file is still a difference."""
    make_payment(reference=SETTLED_REFERENCE, state="UNKNOWN", amount=Decimal("90.00"))
    path = a_settlement_file(tmp_path, [(SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001")])

    report = reconcile_file(conn, path)

    assert [difference.payment_state for difference in report.in_file_not_completed] == ["UNKNOWN"]


# --- the other two differences US-29 names ---------------------------------


def test_a_completed_payment_the_file_omits_is_listed(conn, seeded, make_payment, tmp_path):
    payment_id = make_payment(
        reference=SETTLED_REFERENCE, state="COMPLETED", amount=Decimal("90.00")
    )
    # A completed payment from another day is not this file's business.
    yesterday = make_payment(
        reference=OTHER_REFERENCE, state="COMPLETED", amount=Decimal("90.00")
    )
    conn.execute(
        "UPDATE payments SET created_at = created_at - interval '1 day' WHERE id = %s",
        (yesterday,),
    )
    path = a_settlement_file(tmp_path, [])

    report = reconcile_file(conn, path, biller_code="TOPUPNET")

    assert [difference.payment_id for difference in report.completed_not_in_file] == [payment_id]
    assert report.completed_not_in_file[0].difference_type == settlement.COMPLETED_NOT_IN_FILE
    assert report.completed_not_in_file[0].payment_state == "COMPLETED"


def test_an_amount_that_disagrees_is_an_amount_mismatch(conn, seeded, make_payment, tmp_path):
    make_payment(reference=SETTLED_REFERENCE, state="COMPLETED", amount=Decimal("90.00"))
    path = a_settlement_file(tmp_path, [(SETTLED_REFERENCE, "89.50", "EGP", "AQ-0001")])

    report = reconcile_file(conn, path)

    assert report.in_file_not_completed == []
    assert report.completed_not_in_file == []
    assert len(report.amount_mismatch) == 1
    difference = report.amount_mismatch[0]
    assert difference.difference_type == settlement.AMOUNT_MISMATCH
    assert difference.file_amount == Decimal("89.50")
    assert difference.paid_amount == Decimal("90.00")


def test_a_completed_payment_the_file_lists_for_the_same_amount_is_no_difference(
    conn, seeded, make_payment, tmp_path
):
    make_payment(reference=SETTLED_REFERENCE, state="COMPLETED", amount=Decimal("90.00"))
    path = a_settlement_file(tmp_path, [(SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001")])

    report = reconcile_file(conn, path)

    assert not report.has_differences
    assert report.checked_rows == 1
    assert report.checked_payments == 1


# --- the file itself -------------------------------------------------------


def test_a_row_with_an_amount_that_is_not_money_is_reported_and_the_rest_compared(
    conn, seeded, make_payment, tmp_path
):
    make_payment(reference=SETTLED_REFERENCE, state="FAILED", amount=Decimal("90.00"))
    path = a_settlement_file(
        tmp_path,
        [
            (SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001"),
            (OTHER_REFERENCE, "ninety", "EGP", "AQ-0002"),
        ],
    )

    report = reconcile_file(conn, path)

    assert [problem.row for problem in report.problems] == [3]
    assert "amount" in report.problems[0].reason.lower()
    assert len(report.in_file_not_completed) == 1


def test_a_reference_the_file_lists_twice_is_reported_as_a_problem(
    conn, seeded, make_payment, tmp_path
):
    make_payment(reference=SETTLED_REFERENCE, state="COMPLETED", amount=Decimal("90.00"))
    path = a_settlement_file(
        tmp_path,
        [
            (SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001"),
            (SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001"),
        ],
    )

    report = reconcile_file(conn, path)

    assert len(report.problems) == 1
    assert SETTLED_REFERENCE in report.problems[0].reason
    assert not report.has_differences


def test_the_report_can_be_read_by_a_support_person(conn, seeded, make_payment, tmp_path):
    make_payment(reference=SETTLED_REFERENCE, state="FAILED", amount=Decimal("90.00"))
    path = a_settlement_file(tmp_path, [(SETTLED_REFERENCE, "90.00", "EGP", "AQ-0001")])

    rendered = reconcile_file(conn, path).render()

    assert "1 difference" in rendered
    assert SETTLED_REFERENCE in rendered
    assert "FAILED" in rendered
    assert "in the file but not completed" in rendered.lower()


def test_a_file_with_no_rows_is_a_difference_for_every_completed_payment(
    conn, seeded, make_payment, tmp_path
):
    make_payment(reference=SETTLED_REFERENCE, state="COMPLETED", amount=Decimal("90.00"))
    path = a_settlement_file(tmp_path, [])

    report = reconcile_file(conn, path)

    assert len(report.completed_not_in_file) == 1
    assert report.checked_rows == 0


def test_a_missing_file_is_an_error_the_nightly_run_can_report(tmp_path):
    with pytest.raises(FileNotFoundError):
        settlement.read_settlement_file(tmp_path / "not-there.csv")
