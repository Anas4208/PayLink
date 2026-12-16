"""Biller integration: one interface, one adapter per biller, three fakes for the hard cases."""

from src.billers.aquaco import AquaCoBiller
from src.billers.electroco import ElectroCoBiller
from src.billers.interface import (
    DEFAULT_DEADLINE_SECONDS,
    BillerError,
    BillerInterface,
    BillerTimeout,
    BillerUnavailable,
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
from src.billers.registry import (
    BILLER_CLASSES,
    biller_state,
    build_all,
    build_biller,
    register_biller,
    reset_billers,
)
from src.billers.state import (
    BillerState,
    FileBillerState,
    MemoryBillerState,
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
    "BillerState",
    "BillerUnavailable",
    "CallbackEvent",
    "CallbackSource",
    "ElectroCoBiller",
    "FileBillerState",
    "MemoryBillerState",
    "PaymentRequest",
    "PaymentResult",
    "TopUpNetBiller",
    "biller_state",
    "build_all",
    "build_biller",
    "register_biller",
    "reset_billers",
]
