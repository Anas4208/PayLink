"""Where a mock biller keeps what it knows after the request that created it.

Two hard cases need a biller that remembers:

  case 2  a payment that timed out is re-queried at 1, 5 and 15 minutes, and the
          answer has to come from the same biller that took the payment;
  case 6  an asynchronous biller answers through a callback, which arrives in a
          later request.

Both answers arrive in a request that builds its own adapter (src/api/routing.py
composes one per call). If that memory lived in the adapter object, the re-query
would ask a biller that had never seen the payment, answer NOT_FOUND, and the
retry rule would be inert in the running stack while the unit tests - which
share one object - stayed green.

So the memory lives here instead, and the registry injects it:

  MemoryBillerState  the default. One process, one dictionary, isolated per
                     instance, which is what a test wants and what a laptop run
                     gets.
  FileBillerState    one JSON file per book in a directory, read and written
                     under an exclusive lock. Set PAYLINK_BILLER_STATE_DIR and
                     every process that can see the directory shares one biller
                     state: in Compose that is the API and the reconciliation
                     worker, which is the process that runs the retry pass.

Adapters never deal in JSON: they are handed a Book, or a PaymentResults /
CallbackQueue on top of one. Nothing above this module knows how it is stored.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.billers.models import BillerOutcome, CallbackEvent, PaymentResult

STATE_DIR_ENV = "PAYLINK_BILLER_STATE_DIR"

#: What ``read_entry`` answers when the entry is not there. A stored value may be
#: anything, including an empty dict, so absence needs a value of its own.
MISSING: Any = object()


class BillerState(ABC):
    """One biller's memory, addressable from any request in any process.

    ``read`` and ``write`` are one value each, and ``update`` is the atomic
    read-modify-write: two processes appending a callback at the same moment
    must not lose one, so an append is an ``update`` and never a read then a
    write.

    ``read_entry`` and ``write_entry`` are the same two operations for one entry
    of a value that is itself a dictionary of entries, which is what a book is.
    The payment path uses them instead of ``read`` and ``write``: it wants one
    payment's record, not the whole book, and it does this twice per payment.
    """

    #: Where this state lives. A store built for one directory is never reused
    #: for another; the registry compares this against the configuration.
    source: str = ""

    @abstractmethod
    def read(self, key: str) -> dict[str, Any]:
        """Everything under one key, or an empty dict."""

    @abstractmethod
    def write(self, key: str, value: dict[str, Any]) -> None:
        """Replace everything under one key."""

    @abstractmethod
    def clear(self) -> None:
        """Forget everything. Tests call this between cases; nothing else does."""

    @abstractmethod
    def read_entry(self, key: str, entry: str) -> Any:
        """One entry under one key, or ``MISSING``.

        An implementation must answer this without copying the whole value: the
        book this is used on grows by one entry per payment, and a whole-book
        copy per payment is what capped the mock billers at about 17 payments a
        second once a run had a few thousand of them.
        """

    @abstractmethod
    def write_entry(self, key: str, entry: str, value: Any) -> None:
        """Set one entry under one key, and leave the other entries alone."""

    def update(self, key: str, mutate: Callable[[dict[str, Any]], dict[str, Any] | None]) -> dict[str, Any]:
        """Read, change and write one key without another writer getting between."""
        value = self.read(key)
        result = mutate(value)
        current = value if result is None else result
        self.write(key, current)
        return current


class MemoryBillerState(BillerState):
    """The default: one process, one dictionary."""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def read(self, key: str) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data.get(key, {}))

    def write(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._data[key] = copy.deepcopy(value)

    def read_entry(self, key: str, entry: str) -> Any:
        with self._lock:
            stored = self._data.get(key)
            if stored is None or entry not in stored:
                return MISSING
            return copy.deepcopy(stored[entry])

    def write_entry(self, key: str, entry: str, value: Any) -> None:
        with self._lock:
            stored = self._data.get(key)
            if stored is None:
                stored = self._data[key] = {}
            stored[entry] = copy.deepcopy(value)

    def update(self, key: str, mutate: Callable[[dict[str, Any]], dict[str, Any] | None]) -> dict[str, Any]:
        with self._lock:
            value = copy.deepcopy(self._data.get(key, {}))
            result = mutate(value)
            current = value if result is None else result
            self._data[key] = copy.deepcopy(current)
            return copy.deepcopy(current)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class FileBillerState(BillerState):
    """One JSON file per key in a directory, shared by every process that can see it.

    A write goes to a temporary file and is renamed into place, so a reader
    never sees half a document. A read-modify-write takes an exclusive lock on
    the directory's lock file, so two processes cannot lose each other's
    callback.
    """

    def __init__(self, directory: str | Path) -> None:
        self.source = str(directory)
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def read(self, key: str) -> dict[str, Any]:
        try:
            return json.loads(self._path(key).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def write(self, key: str, value: dict[str, Any]) -> None:
        path = self._path(key)
        temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_text(json.dumps(value, default=str), encoding="utf-8")
        os.replace(temporary, path)

    def read_entry(self, key: str, entry: str) -> Any:
        stored = self.read(key)
        return stored[entry] if entry in stored else MISSING

    def write_entry(self, key: str, entry: str, value: Any) -> None:
        # One file per key, so one entry means rewriting that file: an update,
        # which holds the directory lock and cannot lose another process's entry.
        self.update(key, lambda data: {**data, entry: value})

    def update(self, key: str, mutate: Callable[[dict[str, Any]], dict[str, Any] | None]) -> dict[str, Any]:
        with self._exclusive():
            value = self.read(key)
            result = mutate(value)
            current = value if result is None else result
            self.write(key, current)
            return current

    def clear(self) -> None:
        with self._exclusive():
            for path in self.directory.glob("*.json"):
                path.unlink(missing_ok=True)

    def _path(self, key: str) -> Path:
        return self.directory / f"{_safe_name(key)}.json"

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """This process's threads first, then this machine's other processes."""
        with self._lock:
            with open(self.directory / ".lock", "a+", encoding="utf-8") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _safe_name(key: str) -> str:
    """A key as a file name: the adapters' keys are already plain, this is a guard."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", key)


class Book:
    """A dictionary of JSON values kept in one biller state under one key.

    A book is a name for a group of entries, not one growing document: reading
    or writing one entry costs the same whether the book holds one payment or
    ten thousand. One payment reads its own record and writes it back, and it
    used to copy every other payment's record to do either.
    """

    def __init__(self, state: BillerState, name: str) -> None:
        self.state = state
        self.key = name

    def get(self, key: str, default: Any = None) -> Any:
        stored = self.state.read_entry(self.key, key)
        return default if stored is MISSING else stored

    def __getitem__(self, key: str) -> Any:
        stored = self.state.read_entry(self.key, key)
        if stored is MISSING:
            raise KeyError(key)
        return stored

    def __setitem__(self, key: str, value: Any) -> None:
        self.state.write_entry(self.key, key, value)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.state.read_entry(self.key, key) is not MISSING

    def __len__(self) -> int:
        return len(self.state.read(self.key))

    def keys(self) -> Any:
        return self.state.read(self.key).keys()

    def items(self) -> Any:
        return self.state.read(self.key).items()

    def mutate(self, mutate: Callable[[dict[str, Any]], dict[str, Any] | None]) -> dict[str, Any]:
        """Change the whole book atomically: the one way to append without losing a row."""
        return self.state.update(self.key, mutate)


class PaymentResults:
    """What the biller knows about one of our references, by reference."""

    def __init__(self, state: BillerState, name: str = "results") -> None:
        self._book = Book(state, name)

    def get(self, reference: str) -> PaymentResult | None:
        stored = self._book.get(reference)
        return None if stored is None else decode_result(stored)

    def put(self, result: PaymentResult) -> None:
        self._book[result.reference] = encode_result(result)

    def __contains__(self, reference: object) -> bool:
        return reference in self._book

    def __len__(self) -> int:
        return len(self._book)


class CallbackQueue:
    """The callbacks a biller has produced and not yet delivered, oldest first."""

    PENDING = "pending"

    def __init__(self, state: BillerState, name: str = "callbacks") -> None:
        self._book = Book(state, name)

    def append(self, event: CallbackEvent) -> None:
        self._book.mutate(
            lambda data: {**data, self.PENDING: [*data.get(self.PENDING, []), encode_event(event)]}
        )

    def take(self) -> list[CallbackEvent]:
        """Everything queued, and the queue is empty afterwards."""
        taken: dict[str, list[dict[str, Any]]] = {}

        def mutate(data: dict[str, Any]) -> dict[str, Any]:
            taken["events"] = list(data.get(self.PENDING, []))
            return {**data, self.PENDING: []}

        self._book.mutate(mutate)
        return [decode_event(stored) for stored in taken.get("events", [])]

    def __len__(self) -> int:
        return len(self._book.get(self.PENDING, []))


# --- how a record is written down -------------------------------------------


def encode_result(result: PaymentResult) -> dict[str, Any]:
    return {
        "biller": result.biller,
        "reference": result.reference,
        "outcome": result.outcome.value,
        "amount": format(Decimal(result.amount), "f"),
        "biller_reference": result.biller_reference,
        "error_code": result.error_code,
        "error_message": result.error_message,
        "raw": result.raw,
    }


def decode_result(stored: dict[str, Any]) -> PaymentResult:
    return PaymentResult(
        biller=stored["biller"],
        reference=stored["reference"],
        outcome=BillerOutcome(stored["outcome"]),
        amount=Decimal(stored["amount"]),
        biller_reference=stored.get("biller_reference"),
        error_code=stored.get("error_code"),
        error_message=stored.get("error_message"),
        raw=stored.get("raw") or {},
    )


def encode_event(event: CallbackEvent) -> dict[str, Any]:
    return {
        "biller": event.biller,
        "reference": event.reference,
        "biller_reference": event.biller_reference,
        "outcome": event.outcome.value,
        "amount": format(Decimal(event.amount), "f"),
        "event_id": event.event_id,
        "payload": event.payload,
    }


def decode_event(stored: dict[str, Any]) -> CallbackEvent:
    return CallbackEvent(
        biller=stored["biller"],
        reference=stored["reference"],
        biller_reference=stored["biller_reference"],
        outcome=BillerOutcome(stored["outcome"]),
        amount=Decimal(stored["amount"]),
        event_id=stored["event_id"],
        payload=stored.get("payload") or {},
    )


__all__ = [
    "STATE_DIR_ENV",
    "BillerState",
    "Book",
    "CallbackQueue",
    "FileBillerState",
    "MemoryBillerState",
    "PaymentResults",
    "decode_event",
    "decode_result",
    "encode_event",
    "encode_result",
]
