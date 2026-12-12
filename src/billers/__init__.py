"""Biller integration: one interface, one adapter per biller, three fakes for the hard cases."""

from src.billers.aquaco import AquaCoBiller
from src.billers.electroco import ElectroCoBiller
from src.billers.interface import (
    DEFAULT_DEADLINE_SECONDS,
    BillerError,
    BillerInterface,
    BillerTimeout,
    BillerUnavailable,
)
from src.billers.models import (
    BillerOutcome,
    BillRequest,
    BillResult,
    CallbackEvent,
    PaymentRequest,
    PaymentResult,
)
from src.billers.registry import (
    BILLER_CLASSES,
    build_all,
    build_biller,
    register_biller,
)
from src.billers.topupnet import TopUpNetBiller

__all__ = [
    "BILLER_CLASSES",
    "DEFAULT_DEADLINE_SECONDS",
    "AquaCoBiller",
    "BillRequest",
    "BillResult",
    "BillerError",
    "BillerInterface",
    "BillerOutcome",
    "BillerTimeout",
    "BillerUnavailable",
    "CallbackEvent",
    "ElectroCoBiller",
    "PaymentRequest",
    "PaymentResult",
    "TopUpNetBiller",
    "build_all",
    "build_biller",
    "register_biller",
]
