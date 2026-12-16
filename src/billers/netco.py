"""NetCo: internet bills, daily batch CSV.

There is no live inquiry and no immediate answer. ``pay()`` adds the payment to
the day's batch file, which PayLink uploads once a day, and ``check_status()``
reads the result file that arrives the next morning. Nothing outside this module
knows any of that: the core sees PENDING, keeps the hold and re-queries on its
own schedule, exactly as it does for TopUpNet.

Files, in ``PAYLINK_NETCO_BATCH_DIR`` (default ``var/netco``):

  payments-YYYY-MM-DD.csv  what we sent:   reference, account, amount, currency
  results-YYYY-MM-DD.csv   what came back: reference, status, biller_reference, error_code

The status column is NetCo's own vocabulary: SUCCESS or FAILED. A payment that
no result file mentions yet is still in the batch, so it answers PENDING rather
than guessing.
"""

from __future__ import annotations

import csv
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

from src.billers.interface import DEFAULT_DEADLINE_SECONDS, BillerInterface
from src.billers.models import (
    BillerOutcome,
    BillRequest,
    BillResult,
    PaymentRequest,
    PaymentResult,
)

BATCH_DIR_ENV = "PAYLINK_NETCO_BATCH_DIR"
DEFAULT_BATCH_DIR = "var/netco"

OUTBOUND_FIELDS = ("reference", "account", "amount", "currency")
RESULT_FIELDS = ("reference", "status", "biller_reference", "error_code")

ACCEPTED_STATUSES = frozenset({"SUCCESS"})
REFUSED_STATUSES = frozenset({"FAILED"})


class NetCoBiller(BillerInterface):
    code = "NETCO"
    name = "NetCo"

    def __init__(
        self,
        batch_dir: str | Path | None = None,
        state: object | None = None,
    ) -> None:
        # NetCo's memory is its batch files, which already outlive a request and
        # are already shared by every process that can see the directory, so the
        # shared biller state is accepted and not used. The registry hands every
        # adapter the same keyword.
        self.batch_dir = Path(batch_dir or os.environ.get(BATCH_DIR_ENV, DEFAULT_BATCH_DIR))

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        return BillResult(
            biller=self.code,
            account=request.account,
            amount=None,
            note="Batch biller: there is no live inquiry, the customer enters the amount.",
            raw={"protocol": "file-csv"},
        )

    def pay(
        self, request: PaymentRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        """Queue the payment for today's batch. There is no answer to give yet."""
        path = self._outbound_path()
        self._append_once(
            path,
            {
                "reference": request.reference,
                "account": request.account,
                "amount": f"{request.amount:.2f}",
                "currency": request.currency,
            },
        )
        return PaymentResult(
            biller=self.code,
            reference=request.reference,
            outcome=BillerOutcome.PENDING,
            amount=request.amount,
            # NetCo's own reference comes with the result file, not with the
            # upload, so there is none to report yet.
            raw={"protocol": "file-csv", "batch_file": path.name},
        )

    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        row = self._result_for(reference)
        if row is None:
            return self._still_waiting(
                reference, "still in the batch: no result file lists this reference yet"
            )

        status = (row.get("status") or "").strip().upper()
        biller_reference = (row.get("biller_reference") or "").strip() or None
        error_code = (row.get("error_code") or "").strip() or None
        if status in ACCEPTED_STATUSES:
            return self._accepted(reference, biller_reference)
        if status in REFUSED_STATUSES:
            return self._refused(reference, biller_reference, error_code)
        # A status we do not know is not an answer: keep waiting for a better one.
        return self._still_waiting(reference, f"unrecognised status {status!r} in the batch result")

    def _still_waiting(self, reference: str, note: str) -> PaymentResult:
        return self._answer(reference, BillerOutcome.PENDING, note=note)

    def _accepted(self, reference: str, biller_reference: str | None) -> PaymentResult:
        return self._answer(
            reference, BillerOutcome.ACCEPTED, biller_reference=biller_reference
        )

    def _refused(
        self, reference: str, biller_reference: str | None, error_code: str | None
    ) -> PaymentResult:
        return self._answer(
            reference,
            BillerOutcome.REJECTED,
            biller_reference=biller_reference,
            error_code=error_code or "NETCO_REFUSED",
            error_message=f"NetCo refused payment {reference} in its batch result.",
        )

    def _answer(
        self,
        reference: str,
        outcome: BillerOutcome,
        *,
        biller_reference: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        note: str | None = None,
    ) -> PaymentResult:
        raw = {"protocol": "file-csv"}
        if note is not None:
            raw["note"] = note
        return PaymentResult(
            biller=self.code,
            reference=reference,
            outcome=outcome,
            # A result file carries no amount: the payment's own amount is the
            # one the ledger uses.
            amount=Decimal("0.00"),
            biller_reference=biller_reference,
            error_code=error_code,
            error_message=error_message,
            raw=raw,
        )

    def _outbound_path(self) -> Path:
        return self.batch_dir / f"payments-{date.today().isoformat()}.csv"

    def _append_once(self, path: Path, row: dict) -> None:
        """One row per reference: a retried pay must not queue the payment twice."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if any(existing["reference"] == row["reference"] for existing in self._read(path)):
            return
        write_header = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=OUTBOUND_FIELDS)
            if write_header:
                writer.writeheader()
            writer.writerow(row)

    def _result_for(self, reference: str) -> dict | None:
        """The newest result row for a reference, or None while the batch is open."""
        for path in sorted(self.batch_dir.glob("results-*.csv"), reverse=True):
            for row in self._read(path):
                if row.get("reference") == reference:
                    return row
        return None

    @staticmethod
    def _read(path: Path) -> list[dict]:
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))
