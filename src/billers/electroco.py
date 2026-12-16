"""ElectroCo: REST JSON, live inquiry, synchronous payment (electricity).

Three modes:
  normal       answers at once with a fixed bill and an ACCEPTED payment
  slow         takes 12 s to answer by default, which is how hard case 2 is
               provoked: the core's 10 s deadline expires first and the payment
               must become Unknown
  slow_refuse  the same 12 s, and the answer the biller has for us when it gets
               there is a refusal: Unknown first, then Failed once the re-query
               collects it, with the hold released

What the biller keeps, and where. The biller takes the payment when the request
reaches it, which is before it answers, so the payment is written down before
the delay starts. A client that gives up at its deadline has not made the
payment disappear: the re-query at one minute finds it here and settles it. The
record lives in the shared state the registry injects (src/billers/state.py) and
not in this object, because the re-query arrives in a different request and
builds a different adapter.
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
from src.billers.state import BillerState, MemoryBillerState, PaymentResults

MODE_ENV = "PAYLINK_ELECTROCO_MODE"
SLOW_SECONDS_ENV = "PAYLINK_ELECTROCO_SLOW_SECONDS"
BILL_BASE = Decimal("250.00")
SLOW_MODES = ("slow", "slow_refuse")
REFUSAL_CODE = "ELECTROCO_METER_BLOCKED"
REFUSAL_MESSAGE = "ElectroCo has blocked this meter; no payment can be taken."


class ElectroCoBiller(BillerInterface):
    code = "ELECTROCO"
    name = "ElectroCo"
    MODES = ("normal", "slow", "slow_refuse")
    #: The version this adapter speaks, so the two versions never share a book.
    API_VERSION = "v1"

    def __init__(
        self,
        mode: str | None = None,
        slow_delay_seconds: float | None = None,
        state: BillerState | None = None,
    ) -> None:
        self.mode = mode_from(mode, MODE_ENV, self.MODES)
        if slow_delay_seconds is None:
            slow_delay_seconds = float(os.environ.get(SLOW_SECONDS_ENV, "12"))
        self.slow_delay_seconds = slow_delay_seconds
        self.state = state if state is not None else MemoryBillerState()
        self._results = PaymentResults(self.state, f"{self.code.lower()}-{self.API_VERSION}-results")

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
        result = self._answer(request)
        # Taken before the answer is given: the payment exists at ElectroCo even
        # if this client never hears the answer.
        self._results.put(result)
        self._wait(deadline_seconds)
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

    def _answer(self, request: PaymentRequest) -> PaymentResult:
        """What this biller decides about one payment, whatever it takes to say it."""
        if self.mode == "slow_refuse":
            return PaymentResult(
                biller=self.code,
                reference=request.reference,
                outcome=BillerOutcome.REJECTED,
                amount=request.amount,
                error_code=REFUSAL_CODE,
                error_message=REFUSAL_MESSAGE,
                raw={"protocol": "rest-json"},
            )
        return PaymentResult(
            biller=self.code,
            reference=request.reference,
            outcome=BillerOutcome.ACCEPTED,
            amount=request.amount,
            biller_reference=deterministic_reference("EL-", request.reference),
            raw={"protocol": "rest-json"},
        )

    def _wait(self, deadline_seconds: float) -> None:
        delay = self.slow_delay_seconds if self.mode in SLOW_MODES else 0.0
        apply_latency(self.name, delay, deadline_seconds)
