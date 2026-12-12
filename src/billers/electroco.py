"""ElectroCo: REST JSON, live inquiry, synchronous payment (electricity).

Two modes:
  normal  answers at once with a fixed bill and an ACCEPTED payment
  slow    takes 12 s to answer by default, which is how hard case 2 is provoked:
          the core's 10 s deadline expires first and the payment must become Unknown
"""

from __future__ import annotations

import os
from decimal import Decimal

from src.billers.common import (
    apply_latency,
    deterministic_reference,
    mode_from,
    tail_of,
)
from src.billers.interface import DEFAULT_DEADLINE_SECONDS, BillerInterface
from src.billers.models import (
    BillerOutcome,
    BillRequest,
    BillResult,
    PaymentRequest,
    PaymentResult,
)

MODE_ENV = "PAYLINK_ELECTROCO_MODE"
SLOW_SECONDS_ENV = "PAYLINK_ELECTROCO_SLOW_SECONDS"
BILL_BASE = Decimal("250.00")


class ElectroCoBiller(BillerInterface):
    code = "ELECTROCO"
    name = "ElectroCo"
    MODES = ("normal", "slow")

    def __init__(
        self, mode: str | None = None, slow_delay_seconds: float | None = None
    ) -> None:
        self.mode = mode_from(mode, MODE_ENV, self.MODES)
        if slow_delay_seconds is None:
            slow_delay_seconds = float(os.environ.get(SLOW_SECONDS_ENV, "12"))
        self.slow_delay_seconds = slow_delay_seconds
        self._results: dict[str, PaymentResult] = {}

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        self._wait(deadline_seconds)
        return BillResult(
            biller=self.code,
            account=request.account,
            amount=self.bill_amount(request.account),
            customer_name="ElectroCo customer",
            raw={"protocol": "rest-json"},
        )

    def pay(
        self,
        request: PaymentRequest,
        *,
        deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    ) -> PaymentResult:
        cached = self._results.get(request.reference)
        if cached is not None:
            return cached
        self._wait(deadline_seconds)
        result = PaymentResult(
            biller=self.code,
            reference=request.reference,
            outcome=BillerOutcome.ACCEPTED,
            amount=request.amount,
            biller_reference=deterministic_reference("EL-", request.reference),
            raw={"protocol": "rest-json"},
        )
        self._results[request.reference] = result
        return result

    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        cached = self._results.get(reference)
        if cached is not None:
            return cached
        self._wait(deadline_seconds)
        return PaymentResult(
            biller=self.code,
            reference=reference,
            outcome=BillerOutcome.NOT_FOUND,
            amount=Decimal("0.00"),
            error_code="ELECTROCO_UNKNOWN_REFERENCE",
            error_message="ElectroCo has no payment with this reference.",
        )

    @staticmethod
    def bill_amount(account: str) -> Decimal:
        """Fixed per account: 250.00 EGP plus the last two digits of the meter number."""
        return BILL_BASE + Decimal(tail_of(account))

    def _wait(self, deadline_seconds: float) -> None:
        delay = self.slow_delay_seconds if self.mode == "slow" else 0.0
        apply_latency(self.name, delay, deadline_seconds)
