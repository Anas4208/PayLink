"""Delivering the asynchronous billers' callbacks, in the running stack.

Hard case 6 says a TopUpNet payment is answered later, by a callback. The mock
billers have always queued that callback; nothing ever delivered it, so the
payment sat in SentToBiller until a person posted a signed body by hand.

This is the delivery. It is deliberately the biller's own job: a real TopUpNet
posts its callback to our route over HTTP, and so does this one. The dispatcher
knows four things about a biller - that it is a CallbackSource, where its
callbacks land, what body and signature to send, and how to put an event back if
the delivery failed - and nothing else. It does not know which biller it is
delivering for, which is the containment rule: a new asynchronous biller needs
its own adapter and no change here.

It runs as a daemon thread inside the app process, started by the app's
lifespan, so it works under uvicorn and not only in a test. The queue itself
lives in the shared biller state (src/billers/state.py), so the thread that
delivers does not have to be in the same process that took the payment.

Configuration:

  PAYLINK_CALLBACK_BASE_URL           where our own API answers (default
                                      http://127.0.0.1:8000, the app's own port)
  PAYLINK_CALLBACK_DELIVERY           "off" turns the dispatcher off
  PAYLINK_CALLBACK_DELIVERY_SECONDS   how often the queue is drained (default 0.5)
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterable
from typing import Protocol

import httpx

from src.billers.interface import BillerInterface, CallbackSource
from src.billers.registry import build_all

logger = logging.getLogger(__name__)

BASE_URL_ENV = "PAYLINK_CALLBACK_BASE_URL"
ENABLED_ENV = "PAYLINK_CALLBACK_DELIVERY"
INTERVAL_ENV = "PAYLINK_CALLBACK_DELIVERY_SECONDS"

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_INTERVAL_SECONDS = 0.5
DEFAULT_TIMEOUT_SECONDS = 5.0


class Poster(Protocol):
    """Post one callback and say what the API answered. Tests pass their own."""

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int: ...


def http_post(url: str, body: bytes, headers: dict[str, str]) -> int:
    """The real delivery: one signed POST to our own callback route."""
    response = httpx.post(url, content=body, headers=headers, timeout=DEFAULT_TIMEOUT_SECONDS)
    return response.status_code


class CallbackDispatcher:
    """Drains every asynchronous biller's queue into its callback route."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        post: Poster | None = None,
        adapters: Callable[[], Iterable[BillerInterface]] | None = None,
        interval: float | None = None,
    ) -> None:
        configured = (base_url or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).strip()
        self.base_url = configured.rstrip("/")
        self._post = post or http_post
        self._adapters = adapters or (lambda: build_all().values())
        if interval is None:
            interval = float(os.environ.get(INTERVAL_ENV, DEFAULT_INTERVAL_SECONDS))
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- one pass -----------------------------------------------------------

    def deliver_once(self) -> int:
        """Deliver what is queued now and return how many callbacks were accepted."""
        delivered = 0
        for adapter in list(self._adapters()):
            if not isinstance(adapter, CallbackSource) or not adapter.configured:
                continue
            events = adapter.take_callbacks()
            if not events:
                continue
            failed = [event for event in events if not self._deliver(adapter, event)]
            delivered += len(events) - len(failed)
            if failed:
                # At least once, never lost: an event that did not land goes back
                # on the queue. A callback delivered twice is ignored by the
                # route's event_id, so a retry after a lost reply is harmless.
                adapter.requeue(failed)
        return delivered

    def _deliver(self, adapter: CallbackSource, event) -> bool:
        url = f"{self.base_url}{adapter.callback_path}"
        try:
            body, headers = adapter.callback_request(event)
            status = self._post(url, body, headers)
        except Exception as error:  # noqa: BLE001 - any transport failure is a retry
            logger.warning(
                "could not deliver %s callback %s to %s: %s",
                getattr(adapter, "code", "?"),
                event.event_id,
                url,
                error,
            )
            return False
        if status < 300:
            logger.info("delivered %s callback %s", getattr(adapter, "code", "?"), event.event_id)
            return True
        if 400 <= status < 500:
            # The API understood the request and refused it: signing or payload is
            # wrong, and posting the same body again will be refused again.
            logger.error(
                "%s refused %s callback %s with %s; it will not be retried",
                url,
                getattr(adapter, "code", "?"),
                event.event_id,
                status,
            )
            return True
        logger.warning(
            "%s answered %s for callback %s; it will be retried",
            url,
            status,
            event.event_id,
        )
        return False

    # --- the thread ---------------------------------------------------------

    def start(self) -> None:
        """Start delivering in the background, unless configuration says not to."""
        if (os.environ.get(ENABLED_ENV) or "on").strip().lower() in ("off", "0", "false", "no"):
            logger.info("%s is off: callbacks are queued and not delivered", ENABLED_ENV)
            return
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="callback-dispatcher", daemon=True
        )
        self._thread.start()
        logger.info("callback dispatcher started, delivering to %s", self.base_url)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2 * self.interval + 1.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.deliver_once()
            except Exception:  # noqa: BLE001 - the loop must outlive one bad pass
                logger.exception("callback delivery pass failed")
