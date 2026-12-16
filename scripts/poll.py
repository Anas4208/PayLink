"""One pass over the payments that are due a re-query.

    python -m scripts.poll                 every due payment, up to --limit
    python -m scripts.poll --limit 50
    python -m scripts.poll --enqueue       ask the reconciliation worker to do it

Run it from cron, a worker, or by hand. It is deliberately one pass and one
process: nothing here schedules itself, so whoever runs it decides the cadence,
and the 1/5/15 minute schedule stays on the payment row where a restart cannot
lose it. In Compose the cadence belongs to the ``reconciliation`` service, which
is the same pass behind a broker queue (``scripts/reconciliation_worker.py``).

A pass that settles a payment also tells the customer, through the broker when
``PAYLINK_BROKER_URL`` is set and in-process when it is not. Before the broker
this runner settled payments silently: the one case a customer most needs to hear
about, because the biller was slow and their payment has now gone through.

``--enqueue`` publishes one ``reconciliation.requested`` event and exits, so a
cron job can ask the worker for a pass instead of running one.

Exit codes: 0 success (including "nothing was due"), 1 failure (no database, no
broker, or a database error), 2 usage.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import psycopg

from src.billers import build_all
from src.broker.events import reconciliation_requested
from src.broker.factory import BrokerNotConfigured, build_broker
from src.broker.publisher import default_publisher
from src.core import db
from src.core.polling import poll_due
from src.notifications.notices import customer_notices

DEFAULT_LIMIT = 100


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.poll",
        description="Re-query every payment whose next check is due.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"how many payments to check in one pass (default {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--enqueue",
        action="store_true",
        help="publish one reconciliation request for the worker instead of running the pass",
    )
    args = parser.parse_args(argv)
    if args.limit < 1:
        print("poll: --limit must be at least 1", file=sys.stderr)
        return 2

    if args.enqueue:
        return enqueue(args.limit)

    try:
        # Autocommit: poll_due opens one transaction per payment and the biller is
        # called between two of them, so the pass must not sit in one transaction.
        conn = db.connect(autocommit=True)
    except (psycopg.Error, db.DatabaseNotConfigured) as exc:
        print(f"poll: cannot connect: {exc}", file=sys.stderr)
        return 1

    publisher = default_publisher()

    def settled(connection, payment) -> None:
        # A completion owes the receipt over both channels (FR-22).
        for notice in customer_notices(connection, payment):
            publisher.notify(notice)

    try:
        summary = poll_due(conn, build_all(), limit=args.limit, on_settled=settled)
        print(summary.report())
        if hasattr(publisher, "wait_until_idle"):
            publisher.wait_until_idle(5.0)
        return 0
    except psycopg.Error as exc:
        print(f"poll: database error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


def enqueue(limit: int) -> int:
    """Ask the reconciliation worker for one pass, through the broker."""
    try:
        broker = build_broker()
    except BrokerNotConfigured as error:
        print(f"poll: --enqueue needs a broker: {error}", file=sys.stderr)
        return 1
    try:
        broker.publish(reconciliation_requested(limit=limit))
    except Exception as error:  # noqa: BLE001 - any broker failure is this exit code
        print(f"poll: could not ask for a pass: {error}", file=sys.stderr)
        return 1
    print(f"asked for one pass over up to {limit} payment(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
