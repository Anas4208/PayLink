"""TopUpNet: async REST JSON (mobile top-up).

pay() only reports that the biller took the request (PENDING); the final answer
arrives as a callback. Two modes:
  normal             one success callback per payment
  duplicate_callback the same success callback is delivered twice, with the same
                     event_id, which is how hard case 6 is provoked: the second
                     delivery must be ignored, logged, and must change nothing

Where the callback goes. The queue of undelivered callbacks lives in the shared
biller state (src/billers/state.py), not in this object, so the process that
delivers is not required to be the one that took the payment. This adapter also
knows the biller's own wire format: the JSON body it would post and the HMAC
signature it would put on it. That is all the dispatcher in
src/api/callback_delivery.py needs, and it needs nothing else about TopUpNet.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from src.billers.common import deterministic_reference, mode_from
from src.billers.interface import (
    DEFAULT_DEADLINE_SECONDS,
    BillerInterface,
    CallbackSource,
)
from src.billers.models import (
    BillerOutcome,
    BillRequest,
    BillResult,
    CallbackEvent,
    PaymentRequest,
    PaymentResult,
)
from src.billers.state import (
    BillerState,
    CallbackQueue,
    MemoryBillerState,
    PaymentResults,
)

MODE_ENV = "PAYLINK_TOPUPNET_MODE"
CALLBACK_SECRET_ENV = "PAYLINK_TOPUPNET_CALLBACK_SECRET"
CALLBACK_SIGNATURE_HEADER = "X-TopUpNet-Signature"
CALLBACK_PATH = "/billers/topupnet/callback"
EVENT_TYPE = "payment.result"
CURRENCY = "EGP"

#: The status a callback carries for each outcome. TopUpNet's own vocabulary.
STATUS_OF = {
    BillerOutcome.ACCEPTED: "SUCCESS",
    BillerOutcome.REJECTED: "FAILED",
    BillerOutcome.PENDING: "PENDING",
}


class TopUpNetBiller(BillerInterface, CallbackSource):
    code = "TOPUPNET"
    name = "TopUpNet"
    MODES = ("normal", "duplicate_callback")
    callback_path = CALLBACK_PATH

    def __init__(self, mode: str | None = None, state: BillerState | None = None) -> None:
        self.mode = mode_from(mode, MODE_ENV, self.MODES)
        self.state = state if state is not None else MemoryBillerState()
        self._results = PaymentResults(self.state, "topupnet-results")
        self._queue = CallbackQueue(self.state, "topupnet-callbacks")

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
        self._results.put(result)
        # The biller queues the answer it will send later. Nothing about it is
        # ours to decide: the dispatcher posts it back to us over HTTP.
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

    # --- the callback side --------------------------------------------------

    @property
    def configured(self) -> bool:
        """A callback has to be signed, so without the shared secret there is none."""
        return bool(self.callback_secret())

    @staticmethod
    def callback_secret() -> str:
        return os.environ.get(CALLBACK_SECRET_ENV, "")

    @property
    def pending_callbacks(self) -> int:
        """How many callbacks are still waiting to be delivered."""
        return len(self._queue)

    def take_callbacks(self) -> list[CallbackEvent]:
        """Everything queued, and in duplicate_callback mode each one twice.

        The biller has already decided the answer when it queues the callback,
        so the payment's own record is updated here and not when the delivery
        succeeds: what is left to do is transport, and transport is retried.
        """
        events: list[CallbackEvent] = []
        for event in self._queue.take():
            self._results.put(self._result_of(event))
            events.append(event)
            if self.mode == "duplicate_callback":
                events.append(event)
        return events

    def requeue(self, events: list[CallbackEvent]) -> None:
        """A delivery that failed goes back on the queue, once per event id."""
        seen: set[str] = set()
        for event in events:
            if event.event_id in seen:
                continue
            seen.add(event.event_id)
            self._queue.append(event)

    def callback_request(self, event: CallbackEvent) -> tuple[bytes, dict[str, str]]:
        """The exact body TopUpNet would post, and the signature it would put on it."""
        secret = self.callback_secret()
        if not secret:
            raise RuntimeError(
                f"{CALLBACK_SECRET_ENV} is not set: TopUpNet cannot sign a callback, "
                "so the payment stays SentToBiller"
            )
        body = json.dumps(
            {
                "event_id": event.event_id,
                "event_type": EVENT_TYPE,
                "reference": event.reference,
                "biller_reference": event.biller_reference,
                "status": STATUS_OF[event.outcome],
                "amount": format(Decimal(event.amount), "f"),
                "currency": CURRENCY,
                "occurred_at": event.payload.get("occurred_at")
                or datetime.now(timezone.utc).isoformat(),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return body, {
            "Content-Type": "application/json",
            CALLBACK_SIGNATURE_HEADER: f"sha256={digest}",
        }

    def deliver_callbacks(self, handler: Callable[[CallbackEvent], Any]) -> int:
        """Deliver every queued callback to handler and return how many calls were made.

        In duplicate_callback mode handler receives the same event twice, so a
        test can prove the core ignores the second one. This is the in-process
        path the unit tests use; the running stack goes through the dispatcher,
        which posts the same events to the callback route.
        """
        events = self.take_callbacks()
        for event in events:
            handler(event)
        return len(events)

    def _result_of(self, event: CallbackEvent) -> PaymentResult:
        return PaymentResult(
            biller=self.code,
            reference=event.reference,
            outcome=event.outcome,
            amount=event.amount,
            biller_reference=event.biller_reference,
            raw={"protocol": "rest-json-async", "via": "callback"},
        )
