"""The reconciliation worker: the re-query pass, run because the broker asked.

Before this, ``python -m scripts.poll`` was the whole story: one pass, and
whoever ran it decided when. Nothing in Compose ever ran it, so a payment that
was left UNKNOWN by a biller timeout waited for a person.

Now the pass is triggered by a ``reconciliation.requested`` event, and the same
event can be published by the worker's own ticker, by ``scripts/poll.py
--enqueue`` from cron, or by anything else that can reach the exchange. The clock
is still ``next_check_at`` on the payment row, so a worker that is down for an
hour loses nothing but the hour: the next pass finds every payment that is due.

The second half is what the pass says. A payment settled by a re-query used to
settle silently, which is the one case the customer most needs to hear about -
the biller was slow, and the payment they were told was "being processed" has now
gone through. Each payment that changes state to COMPLETED or UNKNOWN in this
pass publishes a ``notification.requested`` event, so the notification worker
sends the receipt, and the payment path and reconciliation cannot word the same
message two different ways.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping

import psycopg

from src.billers.interface import BillerInterface
from src.broker.base import Broker
from src.broker.events import (
    RECONCILIATION_QUEUE,
    RECONCILIATION_REQUESTED,
    notification_requested,
)
from src.core.polling import poll_due
from src.notifications.notices import customer_notices

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 100


class ReconciliationWorker:
    """Consumes ``reconciliation.requested`` and runs one pass per event."""

    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        billers: Mapping[str, BillerInterface],
        publisher,
        *,
        limit: int = DEFAULT_LIMIT,
    ) -> None:
        self._connect = connect
        self.billers = dict(billers)
        self.publisher = publisher
        self.limit = limit

    def handle(self, event) -> bool:
        """One pass. True acknowledges the request; False asks for it again."""
        if event.type != RECONCILIATION_REQUESTED:
            logger.warning("ignoring a %s event on the reconciliation queue", event.type)
            return True
        limit = event.payload.get("limit", self.limit)
        try:
            limit = max(1, int(limit))
        except (TypeError, ValueError):
            limit = self.limit

        conn = self._connect()
        try:
            summary = poll_due(
                conn, self.billers, limit=limit, on_settled=self._settled
            )
        except psycopg.Error:
            # A database that is briefly unreachable is not a reason to lose the
            # request: the event goes back on the queue and the pass runs again.
            logger.exception("reconciliation pass failed; the request goes back on the queue")
            return False
        finally:
            conn.close()
        logger.info("reconciliation: %s", summary.report())
        return True

    def run(self, broker: Broker, *, stop: threading.Event) -> None:
        """Consume until ``stop`` is set."""
        broker.consume(RECONCILIATION_QUEUE, self.handle, stop=stop)

    # --- what the pass says -------------------------------------------------

    def _settled(self, conn: psycopg.Connection, payment) -> None:
        """A payment changed state in this pass. Tell the customer if that matters.

        A pass that settles a payment into COMPLETED owes the receipt over both
        channels, so this publishes every message the module returns (FR-22).
        """
        for notice in customer_notices(conn, payment):
            self.publisher.publish(notification_requested(notice))


__all__ = ["ReconciliationWorker"]
