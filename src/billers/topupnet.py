"""TopUpNet: async REST JSON (mobile top-up).

pay() only reports that the biller took the request (PENDING); the final answer
arrives as a callback. Two modes:
  normal             one success callback per payment
  duplicate_callback the same success callback is delivered twice, with the same
                     event_id, which is how hard case 6 is provoked: the second
                     delivery must be ignored and must change nothing
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from src.billers.common import deterministic_reference, mode_from
from src.billers.interface import DEFAULT_DEADLINE_SECONDS, BillerInterface
from src.billers.models import (
    BillerOutcome,
    BillRequest,
    BillResult,
    CallbackEvent,
    PaymentRequest,
    PaymentResult,
)

MODE_ENV = "PAYLINK_TOPUPNET_MODE"


class TopUpNetBiller(BillerInterface):
    code = "TOPUPNET"
    name = "TopUpNet"
    MODES = ("normal", "duplicate_callback")

    def __init__(self, mode: str | None = None) -> None:
        self.mode = mode_from(mode, MODE_ENV, self.MODES)
        self._results: dict[str, PaymentResult] = {}
        self._queue: list[CallbackEvent] = []

    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        return BillResult(
            biller=self.code,
            account=request.account,
            amount=None,
            note="Top-up: the customer enters the amount, there is no bill to fetch.",
            raw={"protocol": "rest-json-async"},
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
        biller_reference = deterministic_reference("TU-", request.reference)
        result = PaymentResult(
            biller=self.code,
            reference=request.reference,
            outcome=BillerOutcome.PENDING,
            amount=request.amount,
            biller_reference=biller_reference,
            raw={"protocol": "rest-json-async"},
        )
        self._results[request.reference] = result
        self._queue.append(
            CallbackEvent(
                biller=self.code,
                reference=request.reference,
                biller_reference=biller_reference,
                outcome=BillerOutcome.ACCEPTED,
                amount=request.amount,
                event_id=deterministic_reference("CB-", request.reference),
                payload={"status": "SUCCESS"},
            )
        )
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
            error_code="TOPUPNET_UNKNOWN_REFERENCE",
            error_message="TopUpNet has no payment with this reference.",
        )

    @property
    def pending_callbacks(self) -> int:
        """How many callbacks are still waiting to be delivered."""
        return len(self._queue)

    def deliver_callbacks(self, handler: Callable[[CallbackEvent], Any]) -> int:
        """Deliver every queued callback to handler and return how many calls were made.

        In duplicate_callback mode handler receives the same event twice, so a
        test can prove the core ignores the second one.
        """
        delivered = 0
        while self._queue:
            event = self._queue.pop(0)
            handler(event)
            delivered += 1
            if self.mode == "duplicate_callback":
                handler(event)
                delivered += 1
            self._results[event.reference] = PaymentResult(
                biller=self.code,
                reference=event.reference,
                outcome=event.outcome,
                amount=event.amount,
                biller_reference=event.biller_reference,
                raw={"protocol": "rest-json-async", "via": "callback"},
            )
        return delivered
