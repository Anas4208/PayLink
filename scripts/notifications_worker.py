"""The notification worker process.

    python -m scripts.notifications_worker

It consumes ``notification.requested`` events from the broker and turns each one
into exactly one delivery: SENT, or UNDELIVERED after four attempts. It is its
own runnable component with its own image and its own service in Compose
(``Dockerfile.notifications``, the ``notifications`` service), because that is
what the brief asks for and because the retry now has to outlive the API process.

What it needs, and nothing else:

    DATABASE_URL        the delivery table lives here (db/migrations/0003)
    PAYLINK_BROKER_URL  where the queue is; Compose sets both

Stop it with SIGTERM or Ctrl-C. The event in hand is finished before the process
leaves, so a stop never leaves a message half-sent.

Exit codes: 0 stopped on request, 1 cannot start (no database, no table, no
broker), 2 usage.
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from collections.abc import Sequence
from urllib.parse import urlsplit, urlunsplit

import psycopg

from src.broker.events import NOTIFICATION_QUEUE
from src.broker.factory import BrokerNotConfigured, broker_url, build_broker
from src.notifications.store import PostgresDeliveryStore
from src.notifications.worker import NotificationWorker


def safe_url(url: str) -> str:
    """The broker URL with its password taken out, for a log line."""
    parts = urlsplit(url)
    if parts.password is None:
        return url
    netloc = f"{parts.username}:***@{parts.hostname}"
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.notifications_worker",
        description="Deliver the notifications the broker publishes.",
    )
    parser.parse_args(argv)

    stop = threading.Event()
    for received in (signal.SIGTERM, signal.SIGINT):
        signal.signal(received, lambda *_: stop.set())

    try:
        url = broker_url()
        broker = build_broker(url)
    except BrokerNotConfigured as error:
        print(f"notifications: {error}", file=sys.stderr)
        return 1

    store = PostgresDeliveryStore()
    try:
        # Fail at start, not on the first message: a worker that cannot read the
        # delivery table would ack events it never recorded.
        store.recent(limit=1)
    except psycopg.Error as error:
        print(
            "notifications: cannot read notification_deliveries: "
            f"{error}. Apply db/migrations (the migrate service does this).",
            file=sys.stderr,
        )
        return 1

    worker = NotificationWorker(store)
    print(
        f"notification worker: consuming {NOTIFICATION_QUEUE} from {safe_url(url)}",
        flush=True,
    )
    worker.run(broker, stop=stop)
    print("notification worker: stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
