"""The nightly settlement file, read and compared with what we have.

Brief section 2.7 case 7 and US-29. The settlement file is the biller's own
record of what it was paid. This module reads it, compares it with the payments
table, and lists the three differences US-29 names: in the file but not
completed, completed but not in the file, and an amount mismatch.

Nothing here changes a payment. A payment the file settles and PayLink holds as
Failed is the case the brief writes down: it is flagged for support to review,
and a reconciliation pass that quietly completed it would be inventing money
movements from a file nobody has reconciled yet. Support acts on the report; the
report only says what to look at.

The file format is an assumption, because the brief does not fix one. It is CSV
with a header row and one row per payment, which is the shape the file-CSV biller's own
result files already use in this repository (src/billers/netco.py):

    reference,amount,currency,biller_reference
    PL7F3A9C2E4B18,90.00,EGP,AQ-0001

``reference`` is our own payment reference and the key on both sides. ``amount``
is the bill amount the biller was asked to pay and is compared with
``payments.amount``: the fee is PayLink's and never reaches the biller, so
totals are not comparable. A row that cannot be read is reported as a problem
rather than stopping the nightly run, because a file with one bad line still
settles the other nine hundred.

One pass covers one biller and one day, because that is what a nightly file is.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from src.core import payments
from src.core.types import Payment, PaymentState

IN_FILE_NOT_COMPLETED = "IN_FILE_NOT_COMPLETED"
COMPLETED_NOT_IN_FILE = "COMPLETED_NOT_IN_FILE"
AMOUNT_MISMATCH = "AMOUNT_MISMATCH"

# The review_status a difference starts in, from the reconciliation item the
# design draws (docs/design/er-diagram.mmd): support works it down from here.
PENDING_REVIEW = "PENDING"

SETTLEMENT_FIELDS = ("reference", "amount", "currency", "biller_reference")


@dataclass(frozen=True)
class SettlementRow:
    """One payment the biller says it settled."""

    reference: str
    amount: Decimal
    currency: str
    biller_reference: str | None
    row: int


@dataclass(frozen=True)
class Problem:
    """One row of the file that could not be read, and why."""

    row: int
    reason: str


@dataclass(frozen=True)
class SettlementFile:
    """What one settlement file said, and what could not be read from it."""

    rows: tuple[SettlementRow, ...]
    problems: tuple[Problem, ...]


@dataclass(frozen=True)
class Difference:
    """One thing the file and PayLink disagree about, and what support does next."""

    difference_type: str
    reference: str
    payment_id: UUID | None
    payment_state: str | None
    file_amount: Decimal | None
    paid_amount: Decimal | None
    biller_reference: str | None
    action: str
    review_status: str = PENDING_REVIEW

    def describe(self) -> str:
        state = self.payment_state or "no such payment"
        parts = [self.reference, f"PayLink has {state}"]
        if self.file_amount is not None:
            parts.append(f"file {self.file_amount}")
        if self.paid_amount is not None:
            parts.append(f"ours {self.paid_amount}")
        if self.biller_reference:
            parts.append(f"biller reference {self.biller_reference}")
        return f"{'  '.join(parts)} -> {self.action}"


@dataclass(frozen=True)
class ReconciliationReport:
    """One pass: the three difference lists, the unreadable rows, and the counts."""

    biller_code: str
    settled_on: date
    in_file_not_completed: list[Difference] = field(default_factory=list)
    completed_not_in_file: list[Difference] = field(default_factory=list)
    amount_mismatch: list[Difference] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    checked_rows: int = 0
    checked_payments: int = 0

    @property
    def differences(self) -> list[Difference]:
        return [
            *self.in_file_not_completed,
            *self.completed_not_in_file,
            *self.amount_mismatch,
        ]

    @property
    def has_differences(self) -> bool:
        return bool(self.differences)

    def render(self) -> str:
        """The report as the support person reads it."""
        total = len(self.differences)
        header = (
            f"Settlement file for {self.biller_code} on {self.settled_on.isoformat()}: "
            f"{total} difference{'' if total == 1 else 's'} in "
            f"{self.checked_rows} file rows and {self.checked_payments} payments"
        )
        lines = [header]
        for title, group in (
            ("in the file but not completed", self.in_file_not_completed),
            ("completed but not in the file", self.completed_not_in_file),
            ("amount mismatch", self.amount_mismatch),
        ):
            if not group:
                continue
            lines.append(f"{title} ({len(group)}):")
            lines.extend(f"  {difference.describe()}" for difference in group)
        lines.extend(
            f"unreadable row {problem.row}: {problem.reason}" for problem in self.problems
        )
        if total == 0:
            lines.append("nothing to review")
        return "\n".join(lines)


def read_settlement_file(path: str | Path) -> SettlementFile:
    """Read one settlement file into rows, keeping the rows that do not parse.

    Raises FileNotFoundError when there is no file: a missing settlement file is
    a nightly run that cannot happen, not an empty report.
    """
    source = Path(path)
    rows: list[SettlementRow] = []
    problems: list[Problem] = []
    seen: set[str] = set()
    with source.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row, record in enumerate(reader, start=2):  # line 1 is the header
            reference = (record.get("reference") or "").strip()
            if not reference:
                problems.append(Problem(row, "no reference, so nothing to match it to"))
                continue
            if reference in seen:
                problems.append(
                    Problem(row, f"{reference} is listed twice; the first row is the one used")
                )
                continue
            try:
                amount = Decimal((record.get("amount") or "").strip())
            except (InvalidOperation, ValueError):
                problems.append(Problem(row, f"amount {record.get('amount')!r} is not money"))
                continue
            seen.add(reference)
            rows.append(
                SettlementRow(
                    reference=reference,
                    amount=amount,
                    currency=(record.get("currency") or "EGP").strip(),
                    biller_reference=(record.get("biller_reference") or "").strip() or None,
                    row=row,
                )
            )
    return SettlementFile(rows=tuple(rows), problems=tuple(problems))


def reconcile(
    conn: psycopg.Connection,
    settlement: SettlementFile,
    *,
    biller_code: str,
    settled_on: date,
) -> ReconciliationReport:
    """Compare one biller's file for one day with the payments table.

    Read-only: it runs no UPDATE, no INSERT and no state transition, so a pass
    can be run again as often as support likes.
    """
    day_payments = _payments_for(conn, biller_code=biller_code, settled_on=settled_on)
    by_reference = _payments_by_reference(
        conn, [row.reference for row in settlement.rows]
    )

    in_file: list[Difference] = []
    mismatched: list[Difference] = []
    for row in settlement.rows:
        payment = by_reference.get(row.reference)
        if payment is None:
            in_file.append(
                _difference(
                    IN_FILE_NOT_COMPLETED,
                    row,
                    payment=None,
                    action=(
                        "no payment in PayLink has this reference: find out where it "
                        "came from before crediting anything"
                    ),
                )
            )
        elif payment.state is not PaymentState.COMPLETED:
            in_file.append(
                _difference(
                    IN_FILE_NOT_COMPLETED,
                    row,
                    payment=payment,
                    action=(
                        f"the biller says it settled this and PayLink has it {payment.state.value}: "
                        "review it against the biller's reference before anything is changed"
                    ),
                )
            )
        elif row.amount != payment.amount:
            mismatched.append(
                _difference(
                    AMOUNT_MISMATCH,
                    row,
                    payment=payment,
                    action=(
                        "the biller settled a different amount from the one we asked for: "
                        "check the bill before the customer is told anything"
                    ),
                )
            )

    listed = {row.reference for row in settlement.rows}
    missing = [
        _difference(
            COMPLETED_NOT_IN_FILE,
            None,
            payment=payment,
            action=(
                "PayLink completed this and the file does not list it: "
                "ask the biller for its record of this reference"
            ),
        )
        for payment in day_payments
        if payment.state is PaymentState.COMPLETED and payment.reference not in listed
    ]

    return ReconciliationReport(
        biller_code=biller_code,
        settled_on=settled_on,
        in_file_not_completed=in_file,
        completed_not_in_file=missing,
        amount_mismatch=mismatched,
        problems=list(settlement.problems),
        checked_rows=len(settlement.rows),
        checked_payments=len(day_payments),
    )


def _difference(
    difference_type: str,
    row: SettlementRow | None,
    *,
    payment: Payment | None,
    action: str,
) -> Difference:
    """One difference, filled from whichever side has the value.

    A row comes from the file, a payment from the database, and the three
    difference kinds differ only in which of the two is missing, so this is the
    one place that decides what an absent side reads as.
    """
    return Difference(
        difference_type=difference_type,
        reference=row.reference if row is not None else payment.reference,
        payment_id=payment.id if payment is not None else None,
        payment_state=payment.state.value if payment is not None else None,
        file_amount=row.amount if row is not None else None,
        paid_amount=payment.amount if payment is not None else None,
        biller_reference=(
            row.biller_reference
            if row is not None and row.biller_reference is not None
            else (payment.biller_reference if payment is not None else None)
        ),
        action=action,
    )


def _payments_for(
    conn: psycopg.Connection, *, biller_code: str, settled_on: date
) -> list[Payment]:
    """The payments that went to one biller on one day."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT p.*
              FROM payments p
              JOIN biller_services s ON s.id = p.service_id
              JOIN billers b ON b.id = s.biller_id
             WHERE b.code = %s
               AND p.created_at::date = %s
             ORDER BY p.created_at
            """,
            (biller_code, settled_on),
        )
        return [payments.payment_from_row(row) for row in cursor.fetchall()]


def _payments_by_reference(
    conn: psycopg.Connection, references: list[str]
) -> dict[str, Payment]:
    """The payments a file mentions, whatever day they were created on."""
    if not references:
        return {}
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            f"SELECT {payments.PAYMENT_COLUMNS} FROM payments WHERE reference = ANY(%s)",
            (references,),
        )
        return {
            payment.reference: payment
            for payment in (payments.payment_from_row(row) for row in cursor.fetchall())
        }


__all__ = [
    "AMOUNT_MISMATCH",
    "COMPLETED_NOT_IN_FILE",
    "IN_FILE_NOT_COMPLETED",
    "PENDING_REVIEW",
    "Difference",
    "Problem",
    "ReconciliationReport",
    "SettlementFile",
    "SettlementRow",
    "read_settlement_file",
    "reconcile",
]
