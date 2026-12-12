"""The one interface every biller adapter implements.

Three calls only: ask for a bill, pay, check status. A new biller is a new
module plus one line in registry.py, and no change anywhere else (hard case 8).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import ClassVar

from src.billers.models import (
    BillRequest,
    BillResult,
    PaymentRequest,
    PaymentResult,
)

DEFAULT_DEADLINE_SECONDS = 10.0  # brief 2.6: a live biller gets 10 s, then Unknown


class BillerError(Exception):
    """Base class for failures where the biller's answer is not known."""


class BillerTimeout(BillerError):
    """No answer before the deadline.

    The core must treat this as Unknown: the money stays held and the biller is
    re-queried after 1, 5 and 15 minutes. It is never a release signal.
    """


class BillerUnavailable(BillerError):
    """Transport failure, for example a refused connection or a 5xx.

    The request may or may not have reached the biller, so the core must treat
    this as Unknown too.
    """


class BillerInterface(ABC):
    """Every biller, real or fake, implements exactly these three calls."""

    code: ClassVar[str]
    name: ClassVar[str]

    @abstractmethod
    def inquiry(
        self, request: BillRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> BillResult:
        """Return the bill. amount=None means this service has no bill: the customer types the amount."""

    @abstractmethod
    def pay(
        self, request: PaymentRequest, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        """Send the payment.

        Raises BillerTimeout or BillerUnavailable when the outcome is unknown,
        and returns REJECTED when the biller definitely refused.
        """

    @abstractmethod
    def check_status(
        self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> PaymentResult:
        """Re-query one of our references. NOT_FOUND means the biller has no record of it."""
