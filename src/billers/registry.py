"""Biller lookup by code, and the state every adapter shares.

Hard case 8: a new biller is a new adapter module, one entry here (or one
register_biller call at import time) and configuration. Nothing else changes.

The other kind of change is a biller's API version. ElectroCo v2 is the same
biller over a different API, so it is a choice of adapter and not a second code:
PAYLINK_ELECTROCO_API_VERSION decides, here, and nothing outside this package
knows which one answered.

The other choice this module makes is the transport. PAYLINK_BILLER_TRANSPORT
picks how the app reaches a biller: ``in_process``, the fakes in this package,
which is the default and what the test suite runs; or ``http``, the adapters in
src/billers/remote.py, which talk to the four services in mock_billers/ that
docker-compose.yml starts. Both transports answer alike, so nothing above this
module knows which one is in use, and a stack can move a biller out of the app
process without a line changing anywhere else.

The third thing this module owns is the one the adapters must not own
themselves: the state a mock biller keeps between requests. An adapter built
here is handed the process's shared BillerState (src/billers/state.py), so a
payment made by one request is still known to the request that re-queries it at
one minute, and a callback queued by one request is delivered by whichever
process runs the dispatcher. PAYLINK_BILLER_STATE_DIR moves that state into a
directory two processes can share, which is what the Compose stack needs: the
API takes the payment and the reconciliation worker runs the retry.
"""

from __future__ import annotations

import os

from src.billers import remote
from src.billers import state as biller_state_module
from src.billers.aquaco import AquaCoBiller
from src.billers.electroco import ElectroCoBiller
from src.billers.electroco_v2 import ElectroCoV2Biller, api_version
from src.billers.interface import BillerInterface
from src.billers.netco import NetCoBiller
from src.billers.state import BillerState, FileBillerState, MemoryBillerState
from src.billers.topupnet import TopUpNetBiller

BILLER_CLASSES: dict[str, type[BillerInterface]] = {
    ElectroCoBiller.code: ElectroCoBiller,
    AquaCoBiller.code: AquaCoBiller,
    TopUpNetBiller.code: TopUpNetBiller,
    NetCoBiller.code: NetCoBiller,
}

#: What each biller is over HTTP, when the transport is PAYLINK_BILLER_TRANSPORT
#: =http: the adapter that speaks its protocol, the variable that overrides its
#: address, and the address it listens on when it runs on this machine. One line
#: per biller, beside the entry above it, because that line is all a new biller
#: adds here: its module, its line above, and its line below. Two billers can
#: share an adapter, because a protocol is what an adapter knows and a biller is
#: what the service behind it answers.
HTTP_BILLERS: dict[str, tuple[type[remote.RemoteBiller], str, str]] = {
    ElectroCoBiller.code: (
        remote.RestJsonBiller,
        "PAYLINK_ELECTROCO_URL",
        "http://127.0.0.1:8101",
    ),
    AquaCoBiller.code: (remote.SoapXmlBiller, "PAYLINK_AQUACO_URL", "http://127.0.0.1:8102"),
    TopUpNetBiller.code: (
        remote.RestJsonBiller,
        "PAYLINK_TOPUPNET_URL",
        "http://127.0.0.1:8103",
    ),
    NetCoBiller.code: (remote.FileCsvBiller, "PAYLINK_NETCO_URL", "http://127.0.0.1:8104"),
}

_STATE: BillerState | None = None


def register_biller(cls: type[BillerInterface]) -> type[BillerInterface]:
    """Add one biller to the catalog without touching any other adapter."""
    if not getattr(cls, "code", None):
        raise ValueError(f"{cls.__name__} has no code")
    BILLER_CLASSES[cls.code] = cls
    return cls


def _adapter_for(key: str) -> type[BillerInterface]:
    """The in-process class that answers for one code, with ElectroCo's version."""
    if key == ElectroCoBiller.code and api_version() == "v2":
        return ElectroCoV2Biller
    return BILLER_CLASSES[key]


def _http_biller(key: str) -> BillerInterface:
    """One biller reached over HTTP, at the address configuration gives it.

    The code and the name come from the catalogue above, so the adapter does not
    have to know which biller it is: it knows the protocol it speaks and where
    the service answers.
    """
    adapter, url_env, default_url = HTTP_BILLERS[key]
    return adapter(
        code=key,
        name=BILLER_CLASSES[key].name,
        base_url=remote.resolve_url(url_env, default_url),
    )


def biller_state() -> BillerState:
    """The state every adapter built here shares, built once per configuration.

    A directory from PAYLINK_BILLER_STATE_DIR is shared with every other process
    that can see it. Without one, the state is this process's memory, which is
    right for a test and for a single-process run. Switching the configuration
    builds a new store rather than silently keeping the old one.
    """
    global _STATE
    directory = (os.environ.get(biller_state_module.STATE_DIR_ENV) or "").strip()
    if _STATE is None or _STATE.source != directory:
        _STATE = FileBillerState(directory) if directory else MemoryBillerState()
    return _STATE


def reset_billers() -> None:
    """Forget everything the mock billers know, and drop the store.

    The tests call this between cases so one test's payments cannot be found by
    the next one. Nothing in the running stack calls it: a deployment that
    emptied its biller state would be a deployment that lost its payments.
    """
    global _STATE
    if _STATE is not None:
        _STATE.clear()
    _STATE = None


def build_biller(code: str, **kwargs: object) -> BillerInterface:
    """Build one adapter by code, on the shared state. Mode arguments pass straight through."""
    key = code.strip().upper()
    if key not in BILLER_CLASSES:
        known = ", ".join(sorted(BILLER_CLASSES))
        raise KeyError(f"unknown biller code {code!r}; known codes: {known}")
    if remote.transport() == remote.HTTP:
        if key == ElectroCoBiller.code and api_version() == "v2":
            # Two settings that cannot both hold: the ElectroCo service speaks v1
            # (REST JSON), and v2 is the in-process API-version change. Say so
            # rather than quietly picking one of them.
            raise ValueError(
                f"{remote.TRANSPORT_ENV}=http and PAYLINK_ELECTROCO_API_VERSION=v2 "
                "cannot both be set: the ElectroCo HTTP service speaks v1"
            )
        return _http_biller(key)
    kwargs.setdefault("state", biller_state())
    return _adapter_for(key)(**kwargs)


def build_all(**kwargs: object) -> dict[str, BillerInterface]:
    """Build every registered adapter, each reading its own mode from the environment."""
    return {code: build_biller(code, **kwargs) for code in BILLER_CLASSES}
