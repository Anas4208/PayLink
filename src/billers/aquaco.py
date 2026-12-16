"""AquaCo: SOAP-style XML, live inquiry (water).

Two modes:
  normal  accepts an amount up to the bill, refuses anything above it
  refuse  refuses every payment with AQUACO_AMOUNT_ABOVE_BILL, which is how
          hard case 3 is provoked: a definite refusal with a mapped reason, so
          the core can release the hold and fail the payment
"""

from __future__ import annotations

from decimal import Decimal

from src.billers.common import deterministic_reference, mode_from, tail_of
from src.billers.interface import DEFAULT_DEADLINE_SECONDS, BillerInterface
from src.billers.models import (
    BillerOutcome,
    BillRequest,
    BillResult,
    PaymentRequest,
    PaymentResult,
)
from src.billers.state import BillerState, MemoryBillerState, PaymentResults

MODE_ENV = "PAYLINK_AQUACO_MODE"
BILL_BASE = Decimal("90.00")
REFUSAL_CODE = "AQUACO_AMOUNT_ABOVE_BILL"
REFUSAL_MESSAGE = "The amount is above the outstanding bill for this meter."


class AquaCoBiller(BillerInterface):
    code = "AQUACO"
    name = "AquaCo"
    MODES = ("normal", "refuse")

    def __init__(self, mode: str | None = None, state: BillerState | None = None) -> None:
        self.mode = mode_from(mode, MODE_ENV, self.MODES)
        # The payment it took outlives this request: a re-query builds a new
        # adapter and has to find the answer here (src/billers/state.py).
        self.state = state if state is not None else MemoryBillerState()
        self._results = PaymentResults(self.state, "aquaco-results")

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        return BillResult(
            biller=self.code,
            account=request.account,
            amount=self.bill_amount(request.account),
            customer_name="AquaCo customer",
            raw={"protocol": "soap-xml", "request": self.soap_request(request.account)},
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
        refused = self.mode == "refuse" or request.amount > self.bill_amount(request.account)
        if refused:
            result = PaymentResult(
                biller=self.code,
                reference=request.reference,
                outcome=BillerOutcome.REJECTED,
                amount=request.amount,
                error_code=REFUSAL_CODE,
                error_message=REFUSAL_MESSAGE,
                raw={"protocol": "soap-xml"},
            )
        else:
            result = PaymentResult(
                biller=self.code,
                reference=request.reference,
                outcome=BillerOutcome.ACCEPTED,
                amount=request.amount,
                biller_reference=deterministic_reference("AQ-", request.reference),
                raw={"protocol": "soap-xml"},
            )
        self._results.put(result)
        return result

    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        cached = self._results.get(reference)
        if cached is not None:
            return cached
        return PaymentResult(
            biller=self.code,
            reference=reference,
            outcome=BillerOutcome.NOT_FOUND,
            amount=Decimal("0.00"),
            error_code="AQUACO_UNKNOWN_REFERENCE",
            error_message="AquaCo has no payment with this reference.",
        )

    @staticmethod
    def bill_amount(account: str) -> Decimal:
        """Fixed per account: 90.00 EGP plus the last two digits of the meter number."""
        return BILL_BASE + Decimal(tail_of(account))

    @staticmethod
    def soap_request(account: str) -> str:
        return (
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            f"<soap:Body><GetBill><MeterNo>{account}</MeterNo></GetBill></soap:Body>"
            "</soap:Envelope>"
        )
