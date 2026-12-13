"""Biller lookup by code.

Hard case 8: a new biller is a new adapter module, one entry here (or one
register_biller call at import time) and configuration. Nothing else changes.
"""

from __future__ import annotations

from src.billers.aquaco import AquaCoBiller
from src.billers.electroco import ElectroCoBiller
from src.billers.interface import BillerInterface
from src.billers.netco import NetCoBiller
from src.billers.topupnet import TopUpNetBiller

BILLER_CLASSES: dict[str, type[BillerInterface]] = {
    ElectroCoBiller.code: ElectroCoBiller,
    AquaCoBiller.code: AquaCoBiller,
    TopUpNetBiller.code: TopUpNetBiller,
    NetCoBiller.code: NetCoBiller,
}


def register_biller(cls: type[BillerInterface]) -> type[BillerInterface]:
    """Add one biller to the catalog without touching any other adapter."""
    if not getattr(cls, "code", None):
        raise ValueError(f"{cls.__name__} has no code")
    BILLER_CLASSES[cls.code] = cls
    return cls


def build_biller(code: str, **kwargs: object) -> BillerInterface:
    """Build one adapter by code. Mode arguments are passed straight through."""
    key = code.strip().upper()
    try:
        cls = BILLER_CLASSES[key]
    except KeyError as exc:
        known = ", ".join(sorted(BILLER_CLASSES))
        raise KeyError(f"unknown biller code {code!r}; known codes: {known}") from exc
    return cls(**kwargs)


def build_all(**kwargs: object) -> dict[str, BillerInterface]:
    """Build every registered adapter, each reading its own mode from the environment."""
    return {code: cls(**kwargs) for code, cls in BILLER_CLASSES.items()}
