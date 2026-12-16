"""The reconciliation worker process.

    python -m scripts.reconciliation_worker

Two things in one component, because they are one job:

1. Every ``PAYLINK_POLL_INTERVAL_SECONDS`` (default 60) it publishes a
   ``reconciliation.requested`` event. Before this, nothing in Compose ever ran
   the re-query pass: a payment left UNKNOWN by a biller timeout waited for a
   person to run ``python -m scripts.poll``.
2. It consumes that queue and runs one pass per event: every payment whose
   ``next_check_at`` is due gets asked again, exactly as ``scripts/poll.py``
   does, and each payment the pass settles publishes its customer message through
   the broker.

The clock is still on the payment row, so a worker that is down loses only the
time it was down.

    DATABASE_URL                  the payments to re-query
    PAYLINK_BROKER_URL            where the queue is
    PAYLINK_POLL_INTERVAL_SECONDS how often a pass is asked for (default 60)
    PAYLINK_POLL_LIMIT            most payments per pass (default 100)

Exit codes: 0 stopped on request, 1 cannot start, 2 usage.
"""

from __future__ import annotations

import argparse
import functools
import os
import signal
import sys
import threading
from collections.abc import Sequence

from src.billers import build_all
from src.broker.events import reconciliation_requested
from src.broker.factory import BrokerNotConfigured, broker_url, build_broker
from src.broker.publisher import BrokerPublisher, default_publisher
from src.core import db
from src.reconciliation.worker import ReconciliationWorker

DEFAULT_INTERVAL_SECONDS = 60
INTERVAL_ENV = "PAYLINK_POLL_INTERVAL_SECONDS"
LIMIT_ENV = "PAYLINK_POLL_LIMIT"


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number, not {raw!r}") from None
    if value < 1:
        raise ValueError(f"{name} must be at least 1, not {value}")
    return value


def _tick(broker, stop: threading.Event, interval: int, limit: int) -> None:
    """Ask for a pass now, then every ``interval`` seconds until stopped."""
    while True:
        try:
            broker.publish(reconciliation_requested(limit=limit))
        except Exception as error:  # noqa: BLE001 - the broker may be restarting
            print(f"reconciliation: could not ask for a pass: {error}", file=sys.stderr)
        if stop.wait(interval):
            return


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.reconciliation_worker",
        description="Run the 1/5/15 minute re-query pass when the broker asks for it.",
    )
    parser.parse_args(argv)

    stop = threading.Event()
    for received in (signal.SIGTERM, signal.SIGINT):
        signal.signal(received, lambda *_: stop.set())

    try:
        url = broker_url()
        broker = build_broker(url)
        interval = _positive_int(INTERVAL_ENV, DEFAULT_INTERVAL_SECONDS)
        limit = _positive_int(LIMIT_ENV, 100)
    except (BrokerNotConfigured, ValueError) as error:
        print(f"reconciliation: {error}", file=sys.stderr)
        return 1

    publisher = default_publisher()
    if not isinstance(publisher, BrokerPublisher):
        # The worker consumes from a broker, so it cannot be the one component
        # that quietly falls back to sending in-process.
        print(
            "reconciliation: PAYLINK_BROKER_URL must be set; this worker has no "
            "in-process fallback",
            file=sys.stderr,
        )
        return 1

    worker = ReconciliationWorker(
        functools.partial(db.connect, autocommit=True), build_all(), publisher, limit=limit
    )
    ticker = threading.Thread(
        target=_tick, args=(broker, stop, interval, limit), name="reconciliation-ticker", daemon=True
    )
    ticker.start()
    print(
        f"reconciliation worker: asking for a pass every {interval}s "
        f"and consuming the queue from {url.split('@')[-1]}",
        flush=True,
    )
    try:
        worker.run(broker, stop=stop)
    finally:
        stop.set()
        ticker.join(timeout=5)
    print("reconciliation worker: stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
